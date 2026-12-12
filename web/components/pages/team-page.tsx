"use client";
import * as React from "react";
import { track } from "@/lib/analytics";
import { cn } from "@/lib/utils";
import { PageHead } from "../ui/bits";
import { ActivityLogPane, MembersPane } from "./settings";
import { InPane, Runners } from "./team";

export const TEAM_TABS = [
  { id: "members", label: "Members", hint: "Who's in this team, what they can do, and invite codes.", body: () => <MembersPane /> },
  { id: "runners", label: "Cloud runners", hint: "Servers that run accounts for you, viewable from any browser or phone.", body: () => <Runners /> },
  { id: "logging", label: "Activity log", hint: "Choose what the team's accounts record in the activity history.", body: () => <ActivityLogPane /> },
] as const;
export type TeamTab = (typeof TEAM_TABS)[number]["id"];
export const isTeamTab = (x: string | undefined): x is TeamTab => TEAM_TABS.some((t) => t.id === x);

/** Everything about the team on one page: any of it is one click from the sidebar's Team, then a tab. */
export function TeamPage({ tab, onTab }: { tab: TeamTab; onTab: (t: TeamTab) => void }) {
  const cur = TEAM_TABS.find((t) => t.id === tab) ?? TEAM_TABS[0];
  return (
    <>
      <PageHead title="Team" sub={cur.hint} />
      <div role="tablist" aria-label="Team" className="mb-5 flex gap-1 overflow-x-auto border-b border-line">
        {TEAM_TABS.map((t) => (
          <button key={t.id} type="button" role="tab" id={`team_tab_${t.id}`} aria-selected={t.id === cur.id} onClick={() => { track("team_tab_clicked", { tab: t.id }); onTab(t.id); }}
            className={cn("-mb-px whitespace-nowrap border-b-2 px-3 py-2 text-sm font-medium transition-colors",
              t.id === cur.id ? "border-ink text-ink" : "border-transparent text-mute hover:text-ink")}>{t.label}</button>
        ))}
      </div>
      <div role="tabpanel" aria-labelledby={`team_tab_${cur.id}`} data-team-section={cur.id}>
        <InPane.Provider value={true}>{cur.body()}</InPane.Provider>
      </div>
    </>
  );
}
