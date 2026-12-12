"use client";
import * as React from "react";
import { toast } from "sonner";
import { page, restoreBasePage, track } from "@/lib/analytics";
import { api, ApiError, classifyError } from "@/lib/api";
import { usePigeon } from "@/lib/store";
import type { Profile } from "@/lib/types";
import { osName } from "@/lib/utils";
import { EmptyState } from "../ui/bits";
import { Button } from "../ui/button";
import { useConfirm } from "../ui/confirm";
import { emptyProxy, parseProxyUrl, ProxyFields, proxyProblem, proxyUrl, type ProxyForm } from "./proxy-fields";
import { Modal } from "../ui/dialog";
import { Field, Input, Select, Textarea } from "../ui/field";

type ExtStatus = { installed: boolean; required?: boolean; version?: string | null; can_install: boolean };
/** Every account loads the Pigeon extension, and none can be created before it is installed: this checks, and offers to install it. */
function useExtension(open: boolean) {
  const [ext, setExt] = React.useState<ExtStatus | null>(null);
  const [busy, setBusy] = React.useState(false); const [err, setErr] = React.useState("");
  React.useEffect(() => { if (open) api<ExtStatus>("GET", "/extension").then(setExt).catch(() => setExt(null)); }, [open]);
  async function install() {
    track("extension_install_clicked");
    setBusy(true); setErr("");
    const t0 = performance.now();
    try {
      setExt(await api<ExtStatus>("POST", "/extension/install"));
      toast.success("Pigeon extension installed");
      track("toast_shown", { toast_type: "success", toast_id: "extension_installed" });
      track("extension_installed", { ok: true, duration_ms: Math.round(performance.now() - t0) });
    }
    catch (e: any) {
      const msg = e?.message || "Couldn't install the extension";
      const status = e instanceof ApiError ? e.status : 0;
      setErr(msg);
      track("extension_installed", { ok: false, duration_ms: Math.round(performance.now() - t0), error_kind: classifyError(msg, status) });
    }
    setBusy(false);
  }
  return { ext, busy, err, install };
}

function InstallExtension({ x, onClose }: { x: ReturnType<typeof useExtension>; onClose: () => void }) {
  React.useEffect(() => {
    track("extension_install_gate_shown", { can_install: !!x.ext?.can_install });
  }, [x.ext?.can_install]);
  return (
    <div className="space-y-4" id="ext_gate">
      <p className="text-sm">Every account runs the Pigeon extension, so install it before adding one. It's a one-time step.</p>
      {x.err && <p role="alert" className="rounded-md bg-bad-bg px-3 py-2 text-sm text-bad">{x.err}</p>}
      {!x.ext?.can_install && x.ext && <p className="text-sm text-mute">No extension build was found. Run <code>pigeon extension install</code> after building it in <code>loft/extension</code>.</p>}
      <div className="flex justify-end gap-2"><Button type="button" onClick={onClose}>Cancel</Button><Button id="ext_install" type="button" variant="primary" loading={x.busy} onClick={x.install}>Install the Pigeon extension</Button></div>
    </div>
  );
}

const tagList = (v: string) => v.split(",").map((s) => s.trim()).filter(Boolean);
export function AddAccount({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { s, act } = usePigeon();
  const [name, setName] = React.useState("");
  const [px, setPx] = React.useState<ProxyForm>(emptyProxy());
  const [busy, setBusy] = React.useState(false); const [err, setErr] = React.useState("");
  const x = useExtension(open);
  React.useEffect(() => {
    if (!open) return;
    page("/dashboard/accounts/add");
    return () => restoreBasePage();
  }, [open]);
  async function go() {
    const problem = proxyProblem(px);
    if (problem) {
      track("account_create_validation_failed", { reason: "invalid_proxy" });
      return setErr(problem);
    }
    setBusy(true);
    const t0 = performance.now();
    const hasProxy = !!px.host.trim();
    const ok = await act(() => api("POST", "/profiles", { name: name.trim(), os: s.host_os, canvas: "real", proxy: proxyUrl(px), proxy_name: px.name.trim(), start_url: "https://www.reddit.com/login" }), `Added ${name.trim()}`);
    track("account_create_submitted", { ok, has_proxy: hasProxy, proxy_scheme: hasProxy ? px.type : null, duration_ms: Math.round(performance.now() - t0) });
    setBusy(false); if (ok) { setName(""); setPx(emptyProxy()); setErr(""); onClose(); }
  }
  const cancel = () => { track("account_create_cancelled"); onClose(); };
  return (
    <Modal open={open} onOpenChange={(o) => !o && cancel()} title="Add an account" description="Each account gets its own browser identity that stays the same for its whole life.">
      {x.ext?.installed === false && x.ext.required !== false ? <InstallExtension x={x} onClose={cancel} /> :
      <form noValidate onSubmit={(e) => { e.preventDefault(); go(); }} className="space-y-4">
        <Field label="Name"><Input id="n_name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Reddit 1" autoFocus /></Field>
        <div className="rounded-lg border border-line p-3">
          <div className="mb-2 text-sm font-medium">Proxy <span className="font-normal text-mute">· strongly recommended, one per account</span></div>
          <ProxyFields value={px} onChange={(f) => { setPx(f); setErr(""); }} />
        </div>
        {err && <p role="alert" className="rounded-md bg-bad-bg px-3 py-2 text-sm text-bad">{err}</p>}
        <div className="flex justify-end gap-2 pt-1">
          <Button type="button" onClick={cancel}>Cancel</Button>
          <Button id="n_go" type="submit" variant="primary" loading={busy} disabled={!name.trim()}>{busy ? "Generating identity…" : "Create"}</Button>
        </div>
      </form>}
    </Modal>
  );
}

export function AddMany({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { s, act } = usePigeon();
  const [f, setF] = React.useState({ count: "10", name: "Reddit {n}", proxies: "", tags: "reddit", url: "" });
  const [busy, setBusy] = React.useState(false);
  const x = useExtension(open);
  const lines = f.proxies.split("\n").filter((l) => l.trim()).length;
  React.useEffect(() => {
    if (!open) return;
    page("/dashboard/accounts/add-many");
    return () => restoreBasePage();
  }, [open]);
  async function go() {
    setBusy(true);
    const t0 = performance.now();
    const ok = await act(() => api("POST", "/profiles/bulk", { count: +f.count, name: f.name, proxies: f.proxies.split("\n"), tags: tagList(f.tags), start_url: f.url.trim() }), `Added ${f.count} accounts`);
    track("account_bulk_create_submitted", { ok, account_count: +f.count || 0, proxy_count: lines, tag_count: tagList(f.tags).length, has_start_url: !!f.url.trim(), duration_ms: Math.round(performance.now() - t0) });
    setBusy(false); if (ok) onClose();
  }
  const cancel = () => { track("account_bulk_create_cancelled"); onClose(); };
  return (
    <Modal open={open} onOpenChange={(o) => !o && cancel()} title="Add many accounts" description={`Each one gets its own identity. ${osName(s.host_os)} fingerprints use this computer's real canvas.`}>
      {x.ext?.installed === false && x.ext.required !== false ? <InstallExtension x={x} onClose={cancel} /> :
      <form onSubmit={(e) => { e.preventDefault(); go(); }} className="space-y-4">
        <div className="grid grid-cols-2 gap-3">
          <Field label="How many"><Input type="number" min={1} max={500} value={f.count} onChange={(e) => setF({ ...f, count: e.target.value })} /></Field>
          <Field label="Name pattern ({n} = number)"><Input value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} /></Field>
        </div>
        <Field label="Proxies, one per line" hint={`${lines} ${lines === 1 ? "proxy" : "proxies"}. They are handed out in order, so each account gets a different one.`}>
          <Textarea mono value={f.proxies} onChange={(e) => setF({ ...f, proxies: e.target.value })} placeholder={"http://user:pass@host:port\nhttp://user:pass@host:port"} className="ph-no-capture" data-ph-mask />
        </Field>
        <div className="grid grid-cols-2 gap-3">
          <Field label="Tags"><Input value={f.tags} onChange={(e) => setF({ ...f, tags: e.target.value })} /></Field>
          <Field label="Start page" hint="Reddit only."><Input value={f.url} onChange={(e) => setF({ ...f, url: e.target.value })} placeholder="https://www.reddit.com/login" /></Field>
        </div>
        <div className="flex justify-end gap-2"><Button type="button" onClick={cancel}>Cancel</Button><Button type="submit" variant="primary" loading={busy}>Create {f.count}</Button></div>
      </form>}
    </Modal>
  );
}

export function EditAccount({ p, onClose }: { p: Profile | null; onClose: () => void }) {
  const { act } = usePigeon(); const confirm = useConfirm();
  const [name, setName] = React.useState("");
  const [px, setPx] = React.useState<ProxyForm>(emptyProxy());
  // The proxy (with its password) is fetched separately. Until it has loaded the fields and Save stay disabled, and the proxy is
  // only sent when the person changed it: an empty or failed load must never be saved as "no proxy".
  const [proxy, setProxy] = React.useState<{ state: "loading" | "ok" | "error"; orig: string; origName: string }>({ state: "loading", orig: "", origName: "" });
  const [busy, setBusy] = React.useState(false); const [err, setErr] = React.useState("");
  React.useEffect(() => {
    if (!p) return;
    page("/dashboard/accounts/edit", { profile_id: p.id });
    let live = true;
    setName(p.name); setPx(emptyProxy()); setErr("");
    setProxy({ state: "loading", orig: "", origName: "" });
    api<{ proxy: string; name?: string }>("GET", `/profiles/${p.id}/proxy`)
      .then((r) => {
        if (!live) return;
        const f = { ...emptyProxy(), ...(parseProxyUrl(r.proxy || "") ?? {}), name: r.name || "" };
        setPx(f); setProxy({ state: "ok", orig: proxyUrl(f), origName: f.name });
      })
      .catch(() => live && setProxy({ state: "error", orig: "", origName: "" }));
    return () => { live = false; restoreBasePage(); };
  }, [p]);
  if (!p) return null;
  const save = async () => {
    const body: Record<string, unknown> = { name: name.trim() };
    if (proxy.state === "ok") {
      const problem = proxyProblem(px);
      if (problem) return setErr(problem);
      if (proxyUrl(px) !== proxy.orig) body.proxy = proxyUrl(px);
      if (px.name.trim() !== proxy.origName || body.proxy !== undefined) { if (proxyUrl(px)) body.proxy_name = px.name.trim(); }
    }
    setBusy(true);
    const t0 = performance.now();
    const ok = await act(() => api("PATCH", `/profiles/${p.id}`, body), "Saved");
    track("account_edit_submitted", { profile_id: p.id, ok, has_proxy: !!px.host.trim(), proxy_changed: body.proxy !== undefined, duration_ms: Math.round(performance.now() - t0) });
    setBusy(false); if (ok) onClose();
  };
  const del = async () => {
    track("account_delete_clicked", { profile_id: p.id, source: "edit_dialog" });
    if (await confirm({ title: `Delete ${p.name}?`, body: "Its browser, cookies and agent data are deleted for the whole team. This can't be undone.", action: "Delete account", danger: true })) {
      const ok = await act(() => api("DELETE", `/profiles/${p.id}`), `Deleted ${p.name}`);
      track("account_deleted", { profile_id: p.id, ok, source: "edit_dialog" });
      if (ok) onClose();
    }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={`Edit ${p.name}`} description="This account keeps its own browser identity for its whole life.">
      <form noValidate onSubmit={(e) => { e.preventDefault(); save(); }} className="space-y-4">
        <Field label="Name"><Input id="e_name" value={name} onChange={(e) => setName(e.target.value)} /></Field>
        <div className="rounded-lg border border-line p-3">
          <div className="mb-2 text-sm font-medium">Proxy <span className="font-normal text-mute">{proxy.state === "loading" ? "· loading the saved proxy…" : proxy.state === "error" ? "· couldn't load it, so it will be left as it is" : "· leave the host empty to use your own IP"}</span></div>
          <ProxyFields value={px} onChange={(f) => { setPx(f); setErr(""); }} disabled={proxy.state !== "ok"} />
        </div>
        {err && <p role="alert" className="rounded-md bg-bad-bg px-3 py-2 text-sm text-bad">{err}</p>}
        <div className="flex items-center gap-2 pt-1">
          <Button type="button" variant="danger" onClick={del}>Delete</Button>
          <span className="flex-1" />
          <Button type="button" onClick={onClose}>Cancel</Button><Button type="submit" variant="primary" loading={busy} disabled={proxy.state === "loading"}>Save</Button>
        </div>
      </form>
    </Modal>
  );
}

export function ShareAccount({ p, onClose, onInvite }: { p: Profile | null; onClose: () => void; onInvite?: () => void }) {
  const { s, canAdmin } = usePigeon();
  const [shares, setShares] = React.useState<{ user_id: number; level: string }[]>([]);
  React.useEffect(() => {
    if (!p) return;
    page("/dashboard/accounts/share", { profile_id: p.id });
    api("GET", `/profiles/${p.id}/shares`).then(setShares).catch((e) => toast.error(e.message));
    return () => restoreBasePage();
  }, [p]);
  const others = (s.members || []).filter((m) => m.role === "member");
  React.useEffect(() => {
    if (p && !others.length) track("empty_state_shown", { surface: "share_account", reason: "no_members" });
  }, [p, others.length]);
  if (!p) return null;
  const set = async (uid: number, level: string) => {
    try {
      level ? await api("POST", `/profiles/${p.id}/shares`, { user_id: uid, level }) : await api("DELETE", `/profiles/${p.id}/shares/${uid}`);
      setShares(await api("GET", `/profiles/${p.id}/shares`));
      track("account_share_changed", { profile_id: p.id, target_user_id: uid, access_level: level || "none", ok: true });
    } catch (e) {
      const msg = (e as Error).message;
      const status = e instanceof ApiError ? e.status : 0;
      track("account_share_changed", { profile_id: p.id, target_user_id: uid, access_level: level || "none", ok: false, error_kind: classifyError(msg, status) });
      toast.error(msg);
    }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={`Share ${p.name}`} description="Owners and admins see every account. Members see only the accounts they made or that are shared with them. “Can open” lets them use it; “Can edit” also lets them change its settings and sharing.">
      <div className="divide-y divide-line rounded-lg border border-line">
        {others.map((m) => {
          const cur = shares.find((x) => x.user_id === m.id)?.level || "";
          return (
            <div key={m.id} className="flex items-center justify-between gap-3 px-3 py-2.5">
              <span className="truncate text-sm">{m.email}</span>
              <Select aria-label={`Access for ${m.email}`} value={cur} onChange={(e) => set(m.id, e.target.value)} className="w-36"><option value="">No access</option><option value="run">Can open</option><option value="edit">Can edit</option></Select>
            </div>
          );
        })}
        {!others.length && <EmptyState compact title="No one to share with yet" body={<>Only members need sharing: owners and admins already see every account. {canAdmin ? <button type="button" className="font-medium text-ink underline underline-offset-4" onClick={() => { track("account_share_invite_clicked", { profile_id: p.id }); onClose(); onInvite?.(); }}>Invite someone</button> : "Ask an owner or admin to invite people."}</>} />}
      </div>
      <div className="mt-4 flex justify-end"><Button variant="primary" onClick={onClose}>Done</Button></div>
    </Modal>
  );
}
