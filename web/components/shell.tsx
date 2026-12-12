"use client";
import { ChevronsUpDown, History, Inbox, LayoutDashboard, LogOut, Menu as MenuIcon, Palette, Settings, Terminal, UserRound, Users, X } from "lucide-react";
import * as React from "react";
import { track, trackFirstAction } from "@/lib/analytics";
import { api } from "@/lib/api";
import { usePigeon } from "@/lib/store";
import { cn } from "@/lib/utils";
import { Avatar } from "./ui/bits";
import { IconButton } from "./ui/button";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "./ui/dropdown";
import { glow } from "./ui/glow";
import { TeamSwitcher } from "./team-switcher";
import { useReviewCount } from "./pages/review";

export type Tab = "accounts" | "review" | "overview" | "activity" | "team" | "settings";
/** Go to another page from anywhere (e.g. the Share dialog's "Invite someone"). */
export const NavCtx = React.createContext<(t: Tab, section?: string) => void>(() => {});
export const useNav = () => React.useContext(NavCtx);
const ICONS = { accounts: UserRound, review: Inbox, overview: LayoutDashboard, activity: History, team: Users, settings: Settings };
const LABEL: Record<Tab, string> = { accounts: "Accounts", review: "Review", overview: "Overview", activity: "Activity", team: "Team", settings: "Settings" };

const Brand = () => (
  <div className="flex items-center gap-2.5 px-2 text-lg font-semibold tracking-tight">
    <span className="grid size-[26px] place-items-center rounded-md bg-ink text-sm font-bold text-on-ink">P</span> Pigeon
  </div>
);

/** Sidebar on desktop; on phones a compact top bar whose menu holds the same things (pages, team, sign out). */
export function Shell({ tab, setTab, banner, children }: { tab: Tab; setTab: (t: Tab, sub?: string) => void; banner?: React.ReactNode; children: React.ReactNode }) {
  const { s, act, canAdmin } = usePigeon();
  const [open, setOpen] = React.useState(false);
  // Every page is one click from here. Overview and Activity are for owners and admins (the history is theirs to read).
  const tabs: Tab[] = ["accounts", "review", ...(canAdmin ? (["overview", "activity"] as Tab[]) : []), "team"];
  const reviewing = useReviewCount();
  const go = (t: Tab) => {
    trackFirstAction(`nav_${t}`);
    track("nav_clicked", { tab: t, source: open ? "mobile_menu" : "sidebar" });
    setTab(t);
    setOpen(false);
  };

  const nav = (
    <nav aria-label="Pages" className="flex flex-col gap-0.5">
      {tabs.map((t) => {
        const I = ICONS[t];
        return (
          <button key={t} onClick={() => go(t)} aria-current={tab === t ? "page" : undefined}
            className={cn("flex items-center gap-2.5 rounded-md px-2.5 py-2 text-left font-medium text-ink2 transition-colors hover:bg-hover", tab === t && "bg-line text-ink")}>
            <I className="size-4" aria-hidden /> {LABEL[t]}
            {t === "review" && !!reviewing && <span data-count className="ml-auto grid h-5 min-w-5 place-items-center rounded-full bg-ink px-1.5 text-xs font-medium tabular-nums text-on-ink">{reviewing}</span>}
          </button>
        );
      })}
    </nav>
  );
  const teamPick = s.me && s.me.teams.length > 0 && <TeamSwitcher />;
  const signOut = () => {
    track("account_menu_clicked", { item: "sign_out" });
    track("auth_signout_clicked");
    act(() => api("POST", "/logout"));
  };
  // The account button at the bottom of the sidebar opens a small menu: Settings, Sign out.
  const who = (
    <div className="border-t border-line pt-3">
      <Menu>
        <MenuTrigger asChild>
          <button type="button" aria-label="Account menu" className="flex w-full items-center gap-2.5 rounded-md px-2 py-1.5 text-left transition-colors hover:bg-hover data-[state=open]:bg-line">
            <Avatar name={s.me?.name || s.me?.email || "?"} size={28} />
            <span className="min-w-0 flex-1">
              <span className="block truncate text-sm font-medium">{s.me?.name || s.me?.email}</span>
              <span className="block truncate text-xs text-mute">{s.me?.email}</span>
            </span>
            <ChevronsUpDown className="size-4 shrink-0 text-mute" aria-hidden />
          </button>
        </MenuTrigger>
        <MenuContent side="top" align="start" className="w-56">
          <MenuItem onSelect={() => { track("account_menu_clicked", { item: "settings_profile" }); setTab("settings", "profile"); setOpen(false); }}><Settings className="size-4" aria-hidden /> Settings</MenuItem>
          <MenuItem onSelect={() => { track("account_menu_clicked", { item: "settings_appearance" }); setTab("settings", "appearance"); setOpen(false); }}><Palette className="size-4" aria-hidden /> Appearance</MenuItem>
          <MenuItem onSelect={() => { track("account_menu_clicked", { item: "settings_automation" }); setTab("settings", "automation"); setOpen(false); }}><Terminal className="size-4" aria-hidden /> Automation API</MenuItem>
          <MenuSeparator />
          <MenuItem onSelect={signOut}><LogOut className="size-4" aria-hidden /> Sign out</MenuItem>
        </MenuContent>
      </Menu>
    </div>
  );

  return (
    <div className="grid min-h-screen grid-cols-1 content-start md:grid-cols-[244px_1fr] md:content-stretch">
      {/* phones: one row, brand + current page + menu */}
      <header className="sticky top-0 z-30 border-b border-line bg-side md:hidden">
        <div className="flex h-14 items-center gap-2 px-2">
          <Brand />
          <span className="min-w-0 flex-1 truncate text-sm text-mute">{LABEL[tab]}</span>
          <IconButton icon={open ? X : MenuIcon} label={open ? "Close menu" : "Menu"} aria-expanded={open} aria-controls="mobile-menu" onClick={() => { track("mobile_menu_toggled", { open: !open }); setOpen(!open); }} />
        </div>
        {open && <div id="mobile-menu" className="space-y-3 border-t border-line px-4 pb-4 pt-3">{nav}{teamPick}{who}</div>}
      </header>
      <aside className="hidden flex-col gap-3.5 border-r border-line bg-gradient-to-t from-bg to-side p-4 md:sticky md:top-0 md:flex md:h-screen">
        <Brand />
        {teamPick}
        {nav}
        <span className="flex-1" />
        {who}
      </aside>
      <div className={cn("min-w-0", glow)}>
        {banner}
        <main className="mx-auto w-full max-w-[1160px] px-4 pb-20 pt-6 md:px-10 md:pt-8">{children}</main>
      </div>
    </div>
  );
}
