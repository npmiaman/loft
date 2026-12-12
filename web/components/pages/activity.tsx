"use client";
import * as React from "react";
import { Compass, Eye, Fingerprint, Globe, Heart, Search, ShieldAlert, ShieldCheck, Terminal, UserPlus, Users } from "lucide-react";
import { track } from "@/lib/analytics";
import { api } from "@/lib/api";
import { usePigeon } from "@/lib/store";
import type { PigeonState } from "@/lib/types";
import { Callout, EmptyState, PageHead, SkeletonRows } from "../ui/bits";
import { Button } from "../ui/button";
import { Input } from "../ui/field";
import { When } from "../ui/when";

export type AuditRow = {
  id?: number;
  at: number;
  email: string | null;
  action: string;
  detail: string;
  profile_id?: number | null;
};

const ROLE: Record<string, string> = { owner: "owner", admin: "admin", member: "member" };
const LEVEL: Record<string, string> = { run: "can open", edit: "can edit" };

export type ActivityCategory = "all" | "actions" | "infra" | "safety" | "team";

export function getCategory(action: string): ActivityCategory {
  if (action.startsWith("action.")) return "actions";
  if (action.startsWith("infra.")) return "infra";
  if (action.startsWith("safety.")) return "safety";
  return "team";
}

export function getActionIcon(action: string) {
  if (action.startsWith("action.browse")) return Compass;
  if (action.startsWith("action.read")) return Eye;
  if (action.startsWith("action.upvote")) return Heart;
  if (action.startsWith("action.join")) return UserPlus;
  if (action.startsWith("infra.proxy")) return Globe;
  if (action.startsWith("infra.fingerprint")) return Fingerprint;
  if (action.startsWith("infra.session")) return Terminal;
  if (action.startsWith("infra.error")) return ShieldAlert;
  if (action.startsWith("safety.")) return ShieldCheck;
  return Users;
}

// Colour tokens only, so light and dark mode both work.
const CATEGORIES: { id: ActivityCategory; label: string; icon: string; dot: string }[] = [
  { id: "all", label: "All", icon: "", dot: "" },
  { id: "actions", label: "Account activity", icon: "bg-ok-bg text-ok", dot: "bg-ok" },
  { id: "infra", label: "Browser and connection", icon: "bg-hover text-ink2", dot: "bg-line2" },
  { id: "safety", label: "Limits and safety", icon: "bg-warn-bg text-warn", dot: "bg-warn" },
  { id: "team", label: "Team changes", icon: "bg-hover text-mute", dot: "bg-mute" },
];
const CAT = Object.fromEntries(CATEGORIES.map((c) => [c.id, c])) as Record<ActivityCategory, (typeof CATEGORIES)[number]>;
type Counts = Record<ActivityCategory, number>;

/** One audit entry as a sentence ("owner@x.io changed bea@x.io's role to admin"), with names instead of ids. */
export function describe(a: AuditRow, s: PigeonState): { who: string; what: string; category: ActivityCategory } {
  const who = a.email || "Someone";
  const user = (id: string) => s.members?.find((m) => String(m.id) === id)?.email ?? "a former member";
  const acct = a.profile_id ? s.profiles?.find((p) => p.id === a.profile_id)?.name ?? "a deleted account" : "an account";
  const d = a.detail || "";
  let m: RegExpMatchArray | null;
  const category = getCategory(a.action);
  const what = ((): string => {
    switch (a.action) {
      case "action.browse": return `browsed ${d ? (d.startsWith("r/") ? d : `r/${d}`) : "Reddit"}`;
      case "action.read": return `read ${d}`;
      case "action.upvote": return `upvoted ${d}`;
      case "action.join": return `joined ${d ? (d.startsWith("r/") ? d : `r/${d}`) : "a subreddit"}`;
      case "infra.proxy": return d && !/\d+\.\d+\.\d+\.\d+|:\/\//.test(d) ? `checked the proxy ${d}` : "checked the proxy";  // older entries held the address: never show it
      case "infra.fingerprint": return `checked the browser identity${d ? `: ${d}` : ""}`;
      case "infra.session": return `browser ${d || "opened or closed"}`;
      case "infra.error": return `hit an error${d ? `: ${d}` : ""}`;
      case "safety.governor": return `reached the daily message limit${d ? `: ${d}` : ""}`;
      case "safety.pause": return `waited between messages${d ? `: ${d}` : ""}`;
      case "safety.ratelimit": return `was slowed down by Reddit${d ? `: ${d}` : ""}`;
      case "safety.warmup": return `moved forward in warm-up${d ? `: ${d}` : ""}`;
      case "pigeon.logging_config": return "changed what goes in the activity history";
      case "member.role": return (m = d.match(/user (\d+) -> (\w+)/)) ? `changed ${user(m[1])}'s role to ${ROLE[m[2]] ?? m[2]}` : "changed someone's role";
      case "member.removed": return (m = d.match(/user (\d+)/)) ? `removed ${user(m[1])} from the team` : "removed someone from the team";
      case "member.joined": return `joined the team as ${d ? `${/^[aeiou]/.test(d) ? "an" : "a"} ${ROLE[d] ?? d}` : "a member"}`;
      case "invite.created": return `created an invite for a new ${ROLE[d] ?? "member"}`;
      case "profile.created": return `created the account ${d || acct}`;
      case "profile.edited": return `changed ${acct}'s ${d ? d.split(/,\s*/).map((f) => ({ notes: "notes", name: "name", tags: "tags", proxy: "proxy", proxy_name: "proxy name", canvas: "canvas", start_url: "start page" } as Record<string, string>)[f] ?? f.replace(/_/g, " ")).join(", ") : "settings"}`;
      case "profile.deleted": return `deleted the account ${d || acct}`;
      case "profile.started": return `opened ${acct}${d ? ` on ${d}` : ""}`;
      case "profile.stopped": return `closed ${acct}`;
      case "profile.force_unlocked": return `force-unlocked ${acct}`;
      case "profile.synced": return `saved ${acct}`;
      case "profile.shared": return (m = d.match(/user (\d+):(\w+)/)) ? `shared ${acct} with ${user(m[1])} (${LEVEL[m[2]] ?? m[2]})` : `shared ${acct}`;
      case "profile.unshared": return (m = d.match(/user (\d+)/)) ? `stopped sharing ${acct} with ${user(m[1])}` : `stopped sharing ${acct}`;
      case "runner.added": return `added the cloud runner ${d.split(" ")[0] || ""}`.trim();
      case "runner.removed": return `removed the cloud runner ${d}`.trim();
      case "template.created": return `created the template ${d}`.trim();
      case "template.deleted": return `deleted the template ${d}`.trim();
      case "team.created": return `created the team ${d}`.trim();
      case "team.key_rotation_started": return "started rotating the team key";
      case "team.key_rotation_aborted": return "stopped a team key rotation";
      case "team.key_rotated": return "rotated the team key";
      case "pigeon.config": return `published the team's agent setup${(m = d.match(/version (\d+)/)) ? ` (version ${m[1]})` : ""}`;
      default: return `${a.action.replace(/[._]/g, " ")}${d ? `: ${d}` : ""}`;
    }
  })();
  return { who, what, category };
}

/** The team's history, newest first. Filters ask the server (so counts and lists cover the whole history, not one page). */
export function ActivityList() {
  const { s } = usePigeon();
  const [category, setCategory] = React.useState<ActivityCategory>("all");
  const [rows, setRows] = React.useState<AuditRow[] | null>(null);
  const [counts, setCounts] = React.useState<Counts | null>(null);
  const [err, setErr] = React.useState("");
  const [search, setSearch] = React.useState("");
  const [tick, setTick] = React.useState(0);

  React.useEffect(() => {
    api<Counts>("GET", "/audit/counts").then((c) => setCounts(c && typeof c.all === "number" ? c : null)).catch(() => setCounts(null));
  }, [tick]);
  React.useEffect(() => {
    let live = true;
    setRows(null); setErr("");
    api<AuditRow[]>("GET", category === "all" ? "/audit" : `/audit?category=${category}`)
      .then((r) => { if (live) setRows(r); }).catch((e) => { if (live) setErr((e as Error).message); });
    return () => { live = false; };
  }, [category, tick]);

  const q = search.trim().toLowerCase();
  const shown = (rows ?? []).filter((a) => !q || [a.action, a.detail, a.email ?? "", describe(a, s).what].some((t) => t.toLowerCase().includes(q)));

  const emptyReason = counts?.all === 0 ? "no_activity" : rows && shown.length === 0 ? (q ? "no_search_match" : "no_category_match") : null;
  const prevEmpty = React.useRef<string | null>(null);
  React.useEffect(() => {
    if (emptyReason && prevEmpty.current !== emptyReason) {
      track("empty_state_shown", { surface: "activity", reason: emptyReason, category });
    }
    prevEmpty.current = emptyReason;
  }, [emptyReason, category]);

  React.useEffect(() => {
    if (!search) return;
    const t = setTimeout(() => {
      track("activity_search_changed", { query_len: search.length, result_count: shown.length, category });
    }, 400);
    return () => clearTimeout(t);
  }, [search, shown.length, category]);

  if (err) return <Callout tone="bad" action={<Button size="sm" onClick={() => { track("activity_retry_clicked", { category }); setTick(tick + 1); }}>Try again</Button>}>Couldn&apos;t load the activity. {err}</Callout>;
  if (counts?.all === 0) return <EmptyState compact title="Nothing has happened yet" />;

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-2 pt-1 pb-2 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Show">
          {CATEGORIES.map((c) => {
            const active = category === c.id;
            return (
              <button key={c.id} type="button" aria-pressed={active} onClick={() => { track("activity_category_changed", { category: c.id }); setCategory(c.id); }}
                className={`inline-flex h-7 items-center gap-1.5 rounded-full border px-2.5 text-xs font-medium transition-colors ${
                  active ? "border-ink bg-ink text-on-ink" : "border-line bg-card text-mute hover:bg-hover hover:text-ink"}`}>
                {c.label}
                {typeof counts?.[c.id] === "number" && <span className={`tabular-nums ${active ? "text-on-ink/70" : "text-mute"}`}>{counts![c.id].toLocaleString()}</span>}
              </button>
            );
          })}
        </div>
        <div className="relative w-full sm:max-w-xs">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-mute" aria-hidden />
          <Input density="sm" type="search" aria-label="Search activity" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search activity" className="pl-8" />
        </div>
      </div>

      {!rows ? <SkeletonRows n={6} /> : shown.length === 0 ? (
        <EmptyState compact title={q ? "Nothing matches that search" : category === "all" ? "Nothing has happened yet" : "Nothing of this kind yet"} body={q ? "Search looks through the latest 200 entries in this view." : undefined} />
      ) : (
        <ol className="divide-y divide-line">
          {shown.map((a, i) => {
            const x = describe(a, s);
            const Icon = getActionIcon(a.action);
            const meta = CAT[x.category];
            return (
              <li key={a.id ?? i} className="flex items-start gap-3 py-3 text-sm">
                <div className={`mt-0.5 grid size-6 shrink-0 place-items-center rounded-md ${meta.icon}`} title={meta.label}>
                  <Icon className="size-3.5" aria-hidden />
                </div>
                <div className="min-w-0 flex-1">
                  <div><b className="font-medium">{x.who}</b> {x.what}</div>
                  <div className="mt-0.5 flex items-center gap-2 text-xs text-mute">
                    <span className={`inline-block size-1.5 rounded-full ${meta.dot}`} aria-hidden />
                    <span>{meta.label}</span>
                    <span aria-hidden>&middot;</span>
                    <When t={a.at} />
                  </div>
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}

/** Activity as its own page (sidebar). Owners and admins only, like the log itself. */
export function ActivityPage() {
  const { canAdmin } = usePigeon();
  return (
    <>
      <PageHead title="Activity" sub="Everything that changed in this team, newest first." />
      {canAdmin ? <ActivityList /> : <EmptyState title="Only owners and admins can see the activity" />}
    </>
  );
}
