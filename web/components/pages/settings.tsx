"use client";
import * as D from "@radix-ui/react-dialog";
import { Laptop, LogOut, Moon, Palette, Pencil, Sun, Terminal, UserRound, X } from "lucide-react";
import * as React from "react";
import { toast } from "sonner";
import { getAnalyticsStatus, setAnalyticsOpt, track } from "@/lib/analytics";
import { api, ApiError, classifyError } from "@/lib/api";
import { usePigeon } from "@/lib/store";
import { getTheme, setTheme, type Theme } from "@/lib/theme";
import type { LoggingConfig, LoggingKey, LoggingPreset } from "@/lib/types";
import { Callout, SkeletonRows } from "../ui/bits";
import { Button, IconButton } from "../ui/button";
import { Switch } from "../ui/checkbox";
import { Input, Select } from "../ui/field";
import { SettingsGroup, SettingsNav, SettingsNavItem, SettingsNavSeparator, SettingsPane, SettingsPanel, SettingsRow, SettingsSegmented, SettingsSwitch } from "../ui/settings-panel";
import { Automation, InPane, Invites, Members } from "./team";

export type SectionId = "profile" | "appearance" | "automation";
type Def = { id: SectionId; label: string; group: string; icon: typeof UserRound; description: string; admin?: boolean };

/** Personal and this-computer settings. Everything about the team (members, runners, the activity log) is on the Team page. */
const SECTIONS: Def[] = [
  { id: "profile", label: "Personal", group: "you", icon: UserRound, description: "Who you're signed in as, on this computer." },
  { id: "appearance", label: "Appearance", group: "you", icon: Palette, description: "Saved on this computer." },
  { id: "automation", label: "Automation API", group: "computer", icon: Terminal, description: "Scripts on this computer can manage accounts through a local API." },
];
export const SECTION_IDS = SECTIONS.map((x) => x.id);

const Value = ({ children }: { children: React.ReactNode }) => <span className="max-w-[min(22rem,60vw)] truncate text-sm text-mute">{children}</span>;

/** Your display name, edited in place: Enter saves, Escape cancels. */
function NameRow() {
  const { s, refresh } = usePigeon();
  const [editing, setEditing] = React.useState(false);
  const [val, setVal] = React.useState(""); const [err, setErr] = React.useState(""); const [busy, setBusy] = React.useState(false);
  const start = () => { track("profile_name_edit_started"); setVal(s.me?.name ?? ""); setErr(""); setEditing(true); };
  const cancel = () => { track("profile_name_edit_cancelled"); setEditing(false); };
  const save = async () => {
    const name = val.trim();
    if (!name) return setErr("Enter a name.");
    setBusy(true);
    try {
      await api("PATCH", "/me", { name });
      await refresh();
      toast.success("Name saved");
      track("toast_shown", { toast_type: "success", toast_id: "profile_name_saved" });
      track("profile_name_saved", { ok: true, name_len: name.length });
      setEditing(false);
    }
    catch (e) {
      const msg = (e as Error).message;
      const status = e instanceof ApiError ? e.status : 0;
      track("profile_name_saved", { ok: false, error_kind: classifyError(msg, status) });
      setErr(msg);
    } finally { setBusy(false); }
  };
  if (!editing) {
    return (
      <SettingsRow label="Name" description="Your team sees it next to your email.">
        <Value>{s.me?.name || "Not set"}</Value>
        <IconButton icon={Pencil} label="Edit name" onClick={start} />
      </SettingsRow>
    );
  }
  return (
    <SettingsRow stacked label="Name" description="Your team sees it next to your email.">
      <form className="flex w-full flex-wrap items-start gap-2" onSubmit={(e) => { e.preventDefault(); void save(); }}>
        <div className="min-w-56 flex-1">
          <Input id="settings_name" autoFocus maxLength={80} autoComplete="name" value={val} aria-label="Name" aria-invalid={!!err}
            onChange={(e) => { setVal(e.target.value); setErr(""); }} onKeyDown={(e) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); cancel(); } }} />
          {err && <p className="mt-1.5 text-xs text-bad">{err}</p>}
        </div>
        <Button type="submit" variant="primary" loading={busy}>Save</Button>
        <Button type="button" onClick={cancel}>Cancel</Button>
      </form>
    </SettingsRow>
  );
}

function Profile() {
  const { s, act } = usePigeon();
  const team = s.me?.teams.find((t) => t.id === s.team);
  const [telemetryOn, setTelemetryOn] = React.useState<boolean>(false);
  const [telemetryHasKey, setTelemetryHasKey] = React.useState<boolean | null>(null);
  const [telemetryBusy, setTelemetryBusy] = React.useState(false);

  React.useEffect(() => {
    let live = true;
    getAnalyticsStatus().then((st) => {
      if (!live) return;
      setTelemetryOn(st.enabled);
      setTelemetryHasKey(st.has_key);
    });
    return () => { live = false; };
  }, []);

  const toggleTelemetry = async (next: boolean) => {
    setTelemetryBusy(true);
    if (!next) track("setting_changed", { setting: "share_usage_analytics", value: false });
    const res = await setAnalyticsOpt(next);
    setTelemetryBusy(false);
    if (!res.ok) {
      toast.error("Couldn't save analytics preference.");
      return;
    }
    setTelemetryOn(next ? res.enabled || next : false);
    setTelemetryHasKey(res.has_key);
    if (next) track("setting_changed", { setting: "share_usage_analytics", value: true });
    toast.success(next ? "Usage analytics turned on" : "Usage analytics turned off");
  };

  return (
    <>
      <SettingsGroup title="Account">
        <NameRow />
        <SettingsRow label="Email"><Value>{s.me?.email}</Value></SettingsRow>
        <SettingsRow label="Team"><Value>{team?.name ?? "None"}</Value></SettingsRow>
        <SettingsRow label="This computer"><Value>{s.device}</Value></SettingsRow>
      </SettingsGroup>
      <SettingsGroup title="Privacy">
        <SettingsRow
          label="Share usage analytics"
          description="Screens, clicks, errors and session recordings (typed fields hidden), linked to your account. Messages, proxies, cookies, keys and Reddit usernames are never sent."
          note={telemetryHasKey === false ? "Analytics key is not configured in this environment." : undefined}
        >
          <SettingsSwitch aria-label="Share usage analytics" checked={telemetryOn} disabled={telemetryHasKey === null || telemetryBusy} onCheckedChange={toggleTelemetry} />
        </SettingsRow>
      </SettingsGroup>
      <SettingsGroup title="Session">
        <SettingsRow label="Sign out" description="Signs Pigeon out on this computer. Open browsers stay open.">
          <Button size="sm" onClick={() => { track("auth_signout_clicked"); act(() => api("POST", "/logout")); }}><LogOut aria-hidden /> Sign out</Button>
        </SettingsRow>
      </SettingsGroup>
    </>
  );
}

function Appearance() {
  const [t, setT] = React.useState<Theme>("system");
  React.useEffect(() => setT(getTheme()), []);
  return (
    <SettingsGroup>
      <SettingsRow label="Theme" description="System follows this computer's light or dark setting.">
        <SettingsSegmented value={t} onValueChange={(v) => { track("setting_changed", { setting: "theme", value: v }); setTheme(v as Theme); setT(v as Theme); }} options={[
          { value: "system", label: "System", icon: <Laptop /> },
          { value: "light", label: "Light", icon: <Sun /> },
          { value: "dark", label: "Dark", icon: <Moon /> },
        ]} />
      </SettingsRow>
    </SettingsGroup>
  );
}

type LoggingOptions = {
  config: LoggingConfig;
  presets: { id: LoggingPreset; label: string; values: LoggingConfig }[];
  groups: { title: string; options: { key: LoggingKey; label: string; description: string }[] }[];
};

/** What the team's accounts write to the activity history. The options, wording and presets all come from the server. */
export function ActivityLogPane() {
  const { canAdmin } = usePigeon();
  const [opts, setOpts] = React.useState<LoggingOptions | null>(null);
  const [cfg, setCfg] = React.useState<LoggingConfig | null>(null);
  const [loadErr, setLoadErr] = React.useState("");
  const [saving, setSaving] = React.useState(false);

  const load = React.useCallback(() => {
    setLoadErr("");
    api<LoggingOptions>("GET", "/logging").then((r) => { setOpts(r); setCfg(r.config); }).catch((e) => setLoadErr((e as Error).message));
  }, []);
  React.useEffect(load, [load]);

  if (loadErr) return <Callout tone="bad" action={<Button size="sm" onClick={() => { track("activity_log_retry_clicked"); load(); }}>Try again</Button>}>Couldn&apos;t load the activity log settings. {loadErr}</Callout>;
  if (!opts || !cfg) return <SkeletonRows n={4} />;

  const saved = opts.config;
  const dirty = (Object.keys(cfg) as (keyof LoggingConfig)[]).some((k) => cfg[k] !== saved[k]);
  // A preset is "picked" when every option matches it; anything else is a custom mix.
  const matching = opts.presets.find((p) => opts.groups.every((g) => g.options.every((o) => p.values[o.key] === cfg[o.key])));
  const preset = matching?.id ?? "custom";

  const save = async () => {
    setSaving(true);
    try {
      const r = await api<{ config: LoggingConfig }>("PUT", "/logging", { config: { ...cfg, preset } });
      setOpts({ ...opts, config: r.config }); setCfg(r.config);
      toast.success("Activity log settings saved for the team");
      track("toast_shown", { toast_type: "success", toast_id: "activity_log_saved" });
      track("activity_log_settings_saved", { preset, ok: true });
    } catch (e) {
      const msg = (e as Error).message;
      const status = e instanceof ApiError ? e.status : 0;
      toast.error(`Couldn't save: ${msg}`);
      track("activity_log_settings_saved", { preset, ok: false, error_kind: classifyError(msg, status) });
    } finally { setSaving(false); }
  };

  return (
    <>
      <SettingsGroup title="What goes in the activity history" description="Applies to every account on this team. Daily limits, Reddit rate limits, warm-up and errors are always recorded.">
        <SettingsRow stacked label="Preset" description="Start from a preset, then turn single items on or off below.">
          <div className="flex flex-wrap items-center gap-2">
            <Select id="log_preset" density="sm" className="w-auto min-w-56" disabled={!canAdmin || saving} value={preset}
              onChange={(e) => { const p = opts.presets.find((x) => x.id === e.target.value); if (p) { track("setting_changed", { setting: "activity_log_preset", value: p.id }); setCfg({ ...p.values }); } }}>
              {opts.presets.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
              {preset === "custom" && <option value="custom">Custom</option>}
            </Select>
            {canAdmin && <Button size="sm" variant="primary" loading={saving} disabled={!dirty} onClick={save}>Save</Button>}
            {canAdmin && dirty && !saving && <Button size="sm" variant="ghost" onClick={() => { track("activity_log_settings_discarded", { preset }); setCfg(saved); }}>Discard</Button>}
          </div>
        </SettingsRow>
      </SettingsGroup>
      {opts.groups.map((g) => (
        <SettingsGroup key={g.title} title={g.title}>
          {g.options.map((o) => (
            <SettingsRow key={o.key} label={o.label} description={o.description}>
              <Switch aria-label={o.label} disabled={!canAdmin || saving} checked={cfg[o.key]} onChange={() => { track("setting_changed", { setting: o.key, value: !cfg[o.key] }); setCfg({ ...cfg, [o.key]: !cfg[o.key] }); }} />
            </SettingsRow>
          ))}
        </SettingsGroup>
      ))}
    </>
  );
}

export function MembersPane() {
  const { canAdmin } = usePigeon();
  return <>{canAdmin ? <Invites /> : <Callout>Only owners and admins can invite people or change roles.</Callout>}<Members /></>;
}

/** Settings in a floating window: sections on the left (a scrolling row on narrow screens), one pane at a time. */
export function SettingsDialog({ section, onSection, onClose }: { section: SectionId | null; onSection: (s: SectionId) => void; onClose: () => void }) {
  const { canAdmin } = usePigeon();
  const shown = SECTIONS.filter((x) => !x.admin || canAdmin);
  const cur = shown.some((x) => x.id === section) ? (section as SectionId) : "profile";
  const body: Record<SectionId, React.ReactNode> = {
    profile: <Profile />, appearance: <Appearance />, automation: <Automation />,
  };
  return (
    <D.Root open={section !== null} onOpenChange={(o) => !o && onClose()}>
      <D.Portal>
        <D.Overlay className="fixed inset-0 z-40 animate-fade bg-overlay" />
        <D.Content aria-describedby={undefined}
          onEscapeKeyDown={(e) => { if ((document.activeElement as HTMLElement | null)?.id === "settings_name") e.preventDefault(); }} // Escape there cancels the edit, not the window
          onInteractOutside={(e) => { if ((e.target as Element | null)?.closest?.("[data-sonner-toaster]")) e.preventDefault(); }}
          className="fixed left-1/2 top-1/2 z-50 flex h-[min(680px,92vh)] w-[min(980px,96vw)] -translate-x-1/2 -translate-y-1/2 animate-pop overflow-hidden rounded-xl border border-line bg-card shadow-pop focus:outline-none">
          <D.Title className="sr-only">Settings</D.Title>
          <D.Close className="absolute right-3 top-3 z-10 grid size-8 place-items-center rounded-md text-mute hover:bg-hover hover:text-ink" aria-label="Close settings"><X className="size-4" aria-hidden /></D.Close>
          <SettingsPanel value={cur} onValueChange={(v) => onSection(v as SectionId)} className="w-full">
            <SettingsNav title="Settings">
              {shown.map((x, i) => (
                <React.Fragment key={x.id}>
                  {i > 0 && shown[i - 1]!.group !== x.group && <SettingsNavSeparator />}
                  <SettingsNavItem value={x.id} icon={<x.icon />}>{x.label}</SettingsNavItem>
                </React.Fragment>
              ))}
            </SettingsNav>
            {shown.map((x) => (
              <SettingsPane key={x.id} value={x.id} title={x.label} description={x.description} data-settings-section={x.id}>
                <InPane.Provider value={true}>{body[x.id]}</InPane.Provider>
              </SettingsPane>
            ))}
          </SettingsPanel>
        </D.Content>
      </D.Portal>
    </D.Root>
  );
}
