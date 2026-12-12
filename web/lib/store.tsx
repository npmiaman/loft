"use client";
import * as React from "react";
import { toast } from "sonner";
import { initAnalytics, refreshAnalyticsIdentity, resetAnalytics, track } from "./analytics";
import { api, ApiError, classifyError } from "./api";
import type { PigeonState, Profile } from "./types";

type Ctx = {
  s: PigeonState;
  refresh: () => Promise<void>;
  /** Run an action, refresh the state, and show any error as a toast. Resolves true on success. */
  act: (fn: () => Promise<unknown>, ok?: string) => Promise<boolean>;
  canAdmin: boolean;
  profile: (id: number) => Profile | undefined;
  /** The app stopped answering after it had loaded (it crashed, or was closed). The UI shows a banner and disables actions. */
  offline: string | null;
  /** Run `cb` after every successful poll (pages that fetch their own data use it to stay fresh). Returns an unsubscribe. */
  onPoll: (cb: () => void) => () => void;
};
const PigeonCtx = React.createContext<Ctx | null>(null);
export const usePigeon = () => React.useContext(PigeonCtx)!;

/** Polls /api/state every 3 s (and not while the window is hidden). The UI only re-renders when something actually changed. */
export function PigeonProvider({ children }: { children: (s: PigeonState | null, error: string | null, refresh: () => Promise<void>) => React.ReactNode }) {
  const [s, setS] = React.useState<PigeonState | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const last = React.useRef("");
  const listeners = React.useRef(new Set<() => void>());
  const onPoll = React.useCallback((cb: () => void) => { listeners.current.add(cb); return () => { listeners.current.delete(cb); }; }, []);

  const refresh = React.useCallback(async () => {
    try {
      const n = await api<PigeonState>("GET", "/state");
      const j = JSON.stringify(n);
      if (j !== last.current) { last.current = j; setS(n); }
      setError(null);
      listeners.current.forEach((cb) => cb());
    } catch (e) { setError((e as Error).message); }
  }, []);

  React.useEffect(() => {
    void initAnalytics();
    refresh();
    const t = setInterval(() => { if (!document.hidden) refresh(); }, 3000);
    const vis = () => { if (!document.hidden) refresh(); };
    document.addEventListener("visibilitychange", vis);
    return () => { clearInterval(t); document.removeEventListener("visibilitychange", vis); };
  }, [refresh]);

  const authRef = React.useRef<{ signed_in?: boolean; user_id?: number; team?: number; role?: string }>({});
  React.useEffect(() => {
    if (!s) return;
    const prev = authRef.current;
    const cur = { signed_in: s.signed_in, user_id: s.me?.id, team: s.team, role: s.role };
    if (prev.signed_in === true && !cur.signed_in) {
      void resetAnalytics();
    } else if (cur.signed_in && (prev.signed_in !== true || prev.user_id !== cur.user_id || prev.team !== cur.team || prev.role !== cur.role)) {
      if (prev.team != null && cur.team != null && prev.team !== cur.team) {
        track("team_switched", { team_id: cur.team, role: cur.role });
      }
      void refreshAnalyticsIdentity();
    }
    authRef.current = cur;
  }, [s]);

  const offlineRef = React.useRef<string | null>(null);
  React.useEffect(() => {
    if (!s) return;
    if (!offlineRef.current && error) {
      track("app_connection_lost", { error_kind: classifyError(error, 0) });
    } else if (offlineRef.current && !error) {
      track("app_connection_restored");
    }
    offlineRef.current = error;
  }, [s, error]);

  const fetchStartRef = React.useRef<number | null>(null);
  React.useEffect(() => {
    const alive = !!s?.jobs?.fetch?.alive;
    if (alive && fetchStartRef.current === null) {
      fetchStartRef.current = Date.now();
    } else if (!alive && fetchStartRef.current !== null) {
      const duration_ms = Math.max(0, Date.now() - fetchStartRef.current);
      fetchStartRef.current = null;
      const errLine = s?.jobs?.fetch?.log.find((l) => /^error:/i.test(l));
      track("browser_install_finished", {
        ok: !errLine,
        duration_ms,
        error_kind: errLine ? "browser_install_error" : undefined,
      });
    }
  }, [s?.jobs?.fetch]);

  const act = React.useCallback(async (fn: () => Promise<unknown>, ok?: string) => {
    try {
      await fn();
      if (ok) {
        toast.success(ok);
        track("toast_shown", { toast_type: "success", toast_id: "action_ok" });
      }
      await refresh();
      return true;
    } catch (e) {
      const msg = (e as Error).message;
      const status = e instanceof ApiError ? e.status : 0;
      toast.error(msg);
      track("toast_shown", { toast_type: "error", toast_id: "action_error", error_kind: classifyError(msg, status) });
      await refresh();
      return false;
    }
  }, [refresh]);

  const value = React.useMemo<Ctx | null>(() => s && ({
    s, refresh, act, offline: error, onPoll,
    canAdmin: s.role === "owner" || s.role === "admin",
    profile: (id: number) => s.profiles?.find((p) => p.id === id),
  }), [s, refresh, act, error, onPoll]);

  return <PigeonCtx.Provider value={value as Ctx}>{children(s, error, refresh)}</PigeonCtx.Provider>;
}
