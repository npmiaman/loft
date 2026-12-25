"use client";
import * as React from "react";
import { acknowledgeAnalyticsNotice, needsAnalyticsNotice, setAnalyticsOpt } from "@/lib/analytics";
import { Button } from "./ui/button";

/** Shown once, on the first dashboard visit with analytics on. Session replay starts only after it is dismissed. */
export function AnalyticsNotice() {
  const [show, setShow] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  React.useEffect(() => {
    let live = true;
    needsAnalyticsNotice().then((x) => { if (live) setShow(x); });
    return () => { live = false; };
  }, []);
  if (!show) return null;
  const close = async (keep: boolean) => {
    setBusy(true);
    if (!keep) await setAnalyticsOpt(false);
    await acknowledgeAnalyticsNotice();
    setShow(false);
  };
  return (
    <div role="dialog" aria-label="Usage analytics" className="fixed bottom-4 right-4 z-50 w-[min(26rem,calc(100vw-2rem))] rounded-lg border border-line bg-card p-4 text-sm shadow-card">
      <p className="font-medium">Pigeon collects usage analytics</p>
      <p className="mt-1 text-mute">
        To improve Pigeon, we record how you use the app: screens, clicks, errors and session recordings with every typed field hidden.
        Your account email and name are linked to it. Messages, comments, proxies, cookies, keys and Reddit usernames are never sent.
        You can change this any time in Settings, under Privacy.
      </p>
      <div className="mt-3 flex justify-end gap-2">
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => close(false)}>Turn off</Button>
        <Button size="sm" variant="primary" disabled={busy} onClick={() => close(true)}>OK</Button>
      </div>
    </div>
  );
}
