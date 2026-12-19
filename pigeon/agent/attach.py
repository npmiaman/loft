"""Attach the Pigeon agent to a live Pigeon browser session, with all of its functionality.

The session's own thread owns the browser (Playwright's sync API is bound to it), so everything that touches Pigeon's
state or the browser runs there. The control server's HTTP thread only hands work over and waits for the answer:

  * state/LLM operations (leads, templates, settings, ...) go through `call()` and are serviced by `service()`, which the
    session loop and the agent's own polling both call, so they are answered promptly even mid-session and can never race
    the agent's edits;
  * browser operations (run, setup, send, comment, scan, replies) are queued as one job at a time and run by `pump()`.

Jobs work in a tab of their own, except page scan, which reads the Reddit tab you are looking at."""
from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from typing import Callable

from ..control import SessionControl
from . import governor, ops
from .agent import Agent
from .bridge import Bridge, Stop
from .central import CentralBrain
from .llm import Llm
from .runner import make_llm, state_path
from .state import State

MODES = ("find", "dm", "full")
NEEDS_LLM = {"setup", "discover"}


class PigeonHost:
    def __init__(self, pid: int, home: Path, central: CentralBrain | None = None,
                 llm_factory: Callable[[State], Llm | None] = make_llm):
        self.pid, self.home, self.central, self.llm_factory = pid, home, central, llm_factory
        self.st = State(state_path(pid, home))
        self.jobs: queue.Queue = queue.Queue()
        self.calls: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.state = "idle"  # idle | running | stopping
        self.job: str | None = None
        self.mode: str | None = None
        self.since: float | None = None
        self.last: dict | None = None
        self.bridge: Bridge | None = None
        self.close_requested = False  # today's campaign work is done: the session closes this browser
        self.should_stop: Callable[[], bool] = lambda: False  # Ctrl+C / `pigeon stop` on the session: ends a running job too

    def tick_for(self, bridge: Bridge) -> Callable[[], None]:
        """Called by the bridge on every step: answer control requests, and wind a job down if the session was told to stop."""
        def tick() -> None:
            self.service()
            if self.should_stop():
                bridge.stop_flag = True
        return tick

    def mount(self, ctl: SessionControl) -> None:
        ctl.route("GET", "/pigeon/status", self.h_status)
        ctl.route("POST", "/pigeon/op", self.h_op)
        ctl.route("POST", "/pigeon/job", self.h_job)
        ctl.route("POST", "/pigeon/start", lambda b: self.h_job({"kind": "run", "args": {"mode": b.get("mode", "find"),
                                                                                         "minutes": b.get("minutes"), "pace": b.get("pace")}}))
        ctl.route("POST", "/pigeon/stop", self.h_stop)
        ctl.route("POST", "/pigeon/open", self.h_open)

    def h_open(self, body) -> tuple[int, dict]:
        """Open a page in this browser's one tab (never a new tab or window), in front: a Reddit page, or an extension's own page (the
        Pigeon panel). Nothing else, the same rule as the Reddit-only guard."""
        from ..reddit_only import is_reddit_url
        url = str((body or {}).get("url") or "")
        if not (is_reddit_url(url) or url.startswith("moz-extension://")):
            return 400, {"detail": "Only Reddit pages and the browser's own extension pages can be opened."}
        ctx = getattr(self, "_context", None)
        if ctx is None:
            return 409, {"detail": "The browser isn't ready yet; try again in a moment."}

        def go():
            pages = [p for p in ctx.pages if not p.is_closed()]
            page = pages[0] if pages else ctx.new_page()
            page.goto(url, wait_until="commit")  # extension pages never report a load to Playwright: waiting for one timed out (and a retry opened another tab)
            page.bring_to_front()
            return {"ok": True, "url": page.url}
        return 200, self.call(go, 60)

    # ---- hand-over to the session thread -------------------------------------------------------
    def call(self, fn: Callable, timeout: float = 120.0):
        """HTTP thread: run `fn` on the session thread and return its result (or raise its exception)."""
        done, box = threading.Event(), {}
        self.calls.put((fn, done, box))
        if not done.wait(timeout):
            raise TimeoutError("the browser session is busy; try again in a moment")
        if "e" in box:
            raise box["e"]
        return box["v"]

    def service(self) -> None:
        """Session thread: answer pending calls. Cheap when there are none."""
        while True:
            try:
                fn, done, box = self.calls.get_nowait()
            except queue.Empty:
                return
            try:
                box["v"] = fn()
            except BaseException as e:
                box["e"] = e
            done.set()

    # ---- HTTP thread ---------------------------------------------------------------------------
    def _status(self) -> dict:
        st = self.st
        leads: dict[str, int] = {}
        for l in st.leads.values():
            leads[l["status"]] = leads.get(l["status"], 0) + 1
        return dict(state=self.state, job=self.job, mode=self.mode, since=self.since, last=self.last,
                    error=(self.last or {}).get("error"), stats=dict(st.stats), daily=dict(st.get_daily()),
                    product=(st.product or {}).get("name"), leads=leads, central=bool(self.central),
                    log=[dict(e) for e in st.logs[-8:]], cap=governor.effective_cap(st.settings),
                    network=dict(getattr(self, "network", None) or {}))

    def h_status(self, _b) -> tuple[int, dict]:
        return 200, self.call(self._status, 10)

    def h_op(self, body) -> tuple[int, dict]:
        name, args = body.get("op", ""), body.get("args") or {}

        def go():
            out = ops.run_state_op(ops.Ctx(self.st, self.llm_factory(self.st), self.central), name, args)
            self.st.save()
            return out
        try:
            return 200, self.call(go)
        except KeyError:
            return 404, {"detail": f"unknown operation {name!r}"}
        except TimeoutError as e:
            return 504, {"detail": str(e)}
        except Exception as e:
            self.st.log("warn", f"{name}: {e}")
            return 400, {"detail": str(e)}

    def h_job(self, body) -> tuple[int, dict]:
        kind, args = body.get("kind", ""), dict(body.get("args") or {})
        if kind not in ops.BROWSER_OPS:
            return 400, {"detail": f"unknown job {kind!r}; choices: {', '.join(ops.BROWSER_OPS)}"}
        if args.get("url") and kind == "scan":
            from ..reddit_only import is_reddit_url
            if not is_reddit_url(args["url"]):
                return 400, {"detail": "Loft only opens Reddit: scan needs a reddit.com URL."}  # `setup` takes the product's site, which is read over HTTP, not browsed
        if kind == "run" and args.get("mode", "find") not in MODES:
            return 400, {"detail": f"mode must be one of {', '.join(MODES)}"}
        finder_is_claude = self.st.settings.get("writer") == "claude"  # Claude finds and grades: nothing here needs our model
        needs_llm = kind in NEEDS_LLM or (kind == "run" and args.get("mode", "find") != "dm" and not finder_is_claude) \
            or (kind == "scan" and not args.get("no_score") and not finder_is_claude)
        with self.lock:
            if self.state != "idle":
                return 409, {"detail": f"The agent is already {self.state} ({self.job}) in this session"}
            if needs_llm and not self.llm_factory(self.st):
                return 400, {"detail": "No DeepSeek key: `pigeon agent config --deepseek-key KEY` or set DEEPSEEK_API_KEY."}
            if kind == "run" and args.get("mode", "find") != "dm" and not self.st.product:
                return 400, {"detail": f"Set up the product first: `pigeon agent setup {self.pid} URL`."}
            self.state, self.job, self.mode = "running", kind, args.get("mode") if kind == "run" else None
            self.since, self.last = time.time(), None
            self.jobs.put((kind, args))
        return 200, {"ok": True, "job": kind, "mode": self.mode}

    def h_stop(self, _b) -> tuple[int, dict]:
        with self.lock:
            if self.state == "idle":
                return 200, {"ok": True, "state": "idle"}
            self.state = "stopping"
            if self.bridge:
                self.bridge.stop_flag = True
            else:  # queued but not started: drop it
                try:
                    self.jobs.get_nowait()
                    self.state, self.job = "idle", None
                except queue.Empty:
                    pass
        return 200, {"ok": True, "state": self.state}

    # ---- session thread ------------------------------------------------------------------------
    @staticmethod
    def _reddit_tab(context):
        tabs = [p for p in context.pages if "reddit.com" in p.url]
        for p in tabs:
            try:
                if p.evaluate("() => document.visibilityState") == "visible":
                    return p
            except Exception:
                pass
        if tabs:
            return tabs[-1]
        raise RuntimeError("No Reddit tab is open in this session. Open one, or pass a URL to scan.")

    @staticmethod
    def work_page(context):
        """The browser's one tab, on Reddit. Opened only if the browser somehow has none."""
        pages = [p for p in context.pages if not p.is_closed()]
        tab = next((p for p in pages if "reddit.com" in p.url), None) or (pages[0] if pages else context.new_page())
        if "reddit.com" not in tab.url:
            tab.goto("https://www.reddit.com/", wait_until="domcontentloaded", timeout=45_000)
        return tab

    def pump(self, context) -> None:
        """Called every few hundred ms by the session loop."""
        self._context = context
        self.service()
        try:
            kind, args = self.jobs.get_nowait()
        except queue.Empty:
            return
        page, own = None, False
        try:
            # One window, one tab (founder): every job works in the tab that is already open, where the person and their Pigeon panel
            # are, and never opens a page of its own. A tab that isn't on Reddit is brought there first.
            page = self.work_page(context)
            bridge = Bridge(page, args["pace"] if args.get("pace") is not None else self.st.settings["pace"])
            bridge.on_tick = self.tick_for(bridge)
            with self.lock:
                if self.state == "stopping":
                    raise Stop()
                self.bridge = bridge
            agent = Agent(bridge, self.st, self.llm_factory(self.st), self.central, diag_dir=self.home / str(self.pid) / "diagnostics")
            out = ops.run_browser_op(agent, kind, args)
            self.last = dict(kind=kind, ok=True, out=out.get("out", ""), at=time.time(), stopped=bool(getattr(agent, "stopped", False)),
                             **({"facts": out["facts"]} if kind == "sub_facts" and "facts" in out else {}),
                             **({"results": out["results"]} if kind == "calendar" else {}))  # research comes back whole
            if getattr(agent, "day_done", False):
                self.close_requested = True  # the session loop closes the browser (and syncs the profile)
        except Stop:
            self.last = dict(kind=kind, ok=False, error="stopped", at=time.time(), stopped=True)
        except Exception as e:
            self.last = dict(kind=kind, ok=False, error=str(e), at=time.time())
            self.st.log("error", f"Agent {kind}: {e}")
        finally:
            if page is not None and own:
                try:
                    page.close()
                except Exception:
                    pass
            self.st.save()
            with self.lock:
                self.bridge, self.state, self.job = None, "idle", None
            self.service()

    def shutdown(self) -> None:
        if self.bridge:
            self.bridge.stop_flag = True
        self.service()
        self.st.save()
