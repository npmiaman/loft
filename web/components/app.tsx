"use client";
import * as React from "react";
import { page, restoreBasePage, setBasePage, track, trackFirstAction } from "@/lib/analytics";
import { api, classifyError } from "@/lib/api";
import { PigeonProvider } from "@/lib/store";
import { AnalyticsNotice } from "./analytics-notice";
import { AccountsPage } from "./accounts/accounts-page";
import { Login } from "./login";
import { AuthPage } from "./ui/auth-page";
import { ActivityPage } from "./pages/activity";
import { OverviewPage } from "./pages/overview";
import { ReviewPage } from "./pages/review";
import { isTeamTab, TeamPage, type TeamTab } from "./pages/team-page";
import { SECTION_IDS, SettingsDialog, type SectionId } from "./pages/settings";
import { NavCtx, Shell, type Tab } from "./shell";
import { Button } from "./ui/button";
import { Field, Input } from "./ui/field";
import { Callout } from "./ui/bits";
import { ConfirmProvider } from "./ui/confirm";
import { usePigeon } from "@/lib/store";

function NoTeam() {
  const { act } = usePigeon(); const [name, setName] = React.useState(""); const [code, setCode] = React.useState("");
  React.useEffect(() => {
    setBasePage("/onboarding/no-team");
    track("onboarding_no_team_shown");
  }, []);
  const create = async () => {
    trackFirstAction("team_create_clicked");
    track("team_create_clicked", { source: "no_team" });
    const t0 = performance.now();
    const ok = await act(() => api("POST", "/teams", { name }));
    track("team_create_submitted", { source: "no_team", ok, team_name_len: name.trim().length, duration_ms: Math.round(performance.now() - t0) });
  };
  const join = async () => {
    trackFirstAction("team_join_clicked");
    track("team_join_clicked", { source: "no_team" });
    const t0 = performance.now();
    const ok = await act(() => api("POST", "/join", { code }));
    track("team_join_submitted", { source: "no_team", ok, invite_len: code.trim().length, duration_ms: Math.round(performance.now() - t0) });
  };
  return (
    <AuthPage>
      <div className="flex flex-col space-y-1"><h1 className="text-2xl font-bold tracking-tight">You're not in a team yet</h1><p className="text-base text-mute">Create one, or join with an invite code.</p></div>
      <Field label="Create a team"><div className="flex gap-2"><Input id="tn" value={name} onChange={(e) => setName(e.target.value)} placeholder="Team name" /><Button variant="primary" disabled={!name.trim()} onClick={create}>Create</Button></div></Field>
      <Field label="Or join with an invite code"><div className="flex gap-2"><Input value={code} onChange={(e) => setCode(e.target.value)} className="ph-no-capture" data-ph-mask /><Button disabled={!code.trim()} onClick={join}>Join</Button></div></Field>
    </AuthPage>
  );
}

/** Signed in, but this device can't decrypt the team's accounts: paste the full invite code (it carries the key), or sign in again. */
function NoKey() {
  const { act } = usePigeon(); const [code, setCode] = React.useState(""); const [busy, setBusy] = React.useState(false);
  React.useEffect(() => {
    setBasePage("/onboarding/no-key");
    track("onboarding_no_key_shown");
  }, []);
  const join = async () => {
    trackFirstAction("team_key_join");
    setBusy(true);
    const t0 = performance.now();
    const ok = await act(() => api("POST", "/join", { code: code.trim() }), "Key added. Your accounts are unlocked.");
    track("team_key_join_submitted", { ok, invite_len: code.trim().length, duration_ms: Math.round(performance.now() - t0) });
    setBusy(false);
  };
  return (
    <div className="max-w-xl space-y-4">
      <Callout tone="warn"><b>This device doesn't have the team's encryption key.</b> <span className="text-mute">Accounts are end-to-end encrypted, so they can't be opened here yet.</span></Callout>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); join(); }}>
        <Field label="Full invite code" hint={<>The whole code from your invite, including the part after the last dot. Ask an owner or admin for a new one if you don&apos;t have it.</>}>
          <div className="flex gap-2"><Input id="keycode" value={code} onChange={(e) => setCode(e.target.value)} placeholder="Paste the invite code" autoComplete="off" spellCheck={false} className="ph-no-capture" data-ph-mask />
            <Button type="submit" variant="primary" loading={busy} disabled={!code.trim()}>Join</Button></div>
        </Field>
      </form>
      <p className="text-sm text-mute">Or sign in again with your password on this device. <Button size="sm" variant="ghost" className="ml-1" onClick={() => { track("auth_relogin_clicked"); act(() => api("POST", "/logout")); }}>Sign in again</Button></p>
    </div>
  );
}

/** Shown when the app stops answering after it had loaded. Everything stays visible, but actions are disabled until it's back. */
function ConnectionLost() {
  const { offline, refresh } = usePigeon(); const [busy, setBusy] = React.useState(false);
  if (!offline) return null;
  return (
    <div role="alert" className="sticky top-14 z-20 flex flex-wrap items-center gap-3 border-b border-transparent bg-bad-bg px-4 py-2.5 text-sm text-bad md:top-0 md:px-10">
      <span className="min-w-0 flex-1"><b>Lost connection to the Pigeon app.</b> Retrying every few seconds. Actions are paused until it&apos;s back.</span>
      <Button size="sm" loading={busy} onClick={async () => { track("app_retry_clicked"); setBusy(true); await refresh(); setBusy(false); }}>Retry</Button>
    </div>
  );
}

function Signed() {
  const { s, offline } = usePigeon();
  const [tab, setTabState] = React.useState<Tab>("accounts");
  const [teamTab, setTeamTab] = React.useState<TeamTab>("members");
  const [settings, setSettings] = React.useState<SectionId | null>(null); // Settings is a floating window over the current page
  const openSettings = (sub?: string) => {
    const sec = (SECTION_IDS.includes(sub as SectionId) ? sub : "profile") as SectionId;
    setSettings((prev) => {
      if (prev === null) track("settings_dialog_opened", { section: sec });
      return sec;
    });
    window.history.replaceState(null, "", `#settings/${sec}`);
  };
  const openTeam = (sub?: string) => {
    const t: TeamTab = isTeamTab(sub) ? sub : "members";
    setTeamTab(t); setTabState("team");
    window.history.replaceState(null, "", `#team/${t}`);
  };
  React.useEffect(() => {
    const [h, sub] = window.location.hash.slice(1).split("/");
    if (h === "team") { openTeam(sub); return; }
    // the sections that moved from Settings to the Team page keep working as links
    if (h === "settings" && isTeamTab(sub)) { openTeam(sub); return; }
    if (h === "settings") { openSettings(sub); return; }
    if (["accounts", "review", "overview", "activity"].includes(h)) setTabState(h as Tab);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const setTab = (t: Tab, sub?: string) => {
    trackFirstAction(`nav_${t}`);
    track("nav_tab_changed", { tab: t, sub });
    if (t === "settings") return isTeamTab(sub) ? openTeam(sub) : openSettings(sub);
    if (t === "team") return openTeam(sub);
    setTabState(t);
    window.history.replaceState(null, "", "#" + t);
  };
  const closeSettings = () => {
    track("settings_dialog_closed", { section: settings });
    setSettings(null);
    window.history.replaceState(null, "", "#" + (tab === "team" ? `team/${teamTab}` : tab));
    restoreBasePage();
  };
  const noTeam = !s.me?.teams.length;
  React.useEffect(() => {
    if (noTeam || !s.has_key) return;
    const base = tab === "team" ? `/dashboard/team/${teamTab}` : `/dashboard/${tab}`;
    setBasePage(base, { tab, team_tab: tab === "team" ? teamTab : undefined });
  }, [noTeam, s.has_key, tab, teamTab]);
  React.useEffect(() => {
    if (settings) page(`/dashboard/settings/${settings}`, { section: settings });
  }, [settings]);
  if (noTeam) return <NoTeam />;
  return (
    <NavCtx.Provider value={setTab}><Shell tab={tab} setTab={setTab} banner={<ConnectionLost />}><fieldset disabled={!!offline} className="contents">
      {!s.has_key ? <NoKey /> : tab === "accounts" ? <AccountsPage /> : tab === "review" ? <ReviewPage />
        : tab === "activity" ? <ActivityPage /> : tab === "team" ? <TeamPage tab={teamTab} onTab={openTeam} /> : <OverviewPage />}
    </fieldset></Shell>
    <AnalyticsNotice />
    <SettingsDialog section={settings} onSection={(x) => { track("settings_section_changed", { section: x }); setSettings(x); window.history.replaceState(null, "", `#settings/${x}`); }} onClose={closeSettings} /></NavCtx.Provider>
  );
}

export function App() {
  const errLogged = React.useRef(false);
  return (
    <PigeonProvider>
      {(s, error, refresh) => {
        if (!s && error && !errLogged.current) {
          errLogged.current = true;
          track("app_connect_failed", { error_kind: classifyError(error, 0) });
        } else if (s) {
          errLogged.current = false;
        }
        return <ConfirmProvider>{!s
          ? <div className="grid h-screen place-items-center">{error
              ? <p className="max-w-sm text-center text-bad">Can't reach the Pigeon app: {error}</p>
              : <i className="size-5 animate-spin rounded-full border-2 border-line2 border-t-ink" aria-label="Loading" />}</div>
          : !s.signed_in
            ? <Login server={s.server} onDone={refresh} />
            : <Signed />}</ConfirmProvider>;
      }}
    </PigeonProvider>
  );
}
