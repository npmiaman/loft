"use client";
import * as M from "@radix-ui/react-dropdown-menu";
import { Check, ChevronsUpDown, LogIn, Plus } from "lucide-react";
import * as React from "react";
import { toast } from "sonner";
import { page, restoreBasePage, track, trackFirstAction } from "@/lib/analytics";
import { api, ApiError, classifyError } from "@/lib/api";
import { usePigeon } from "@/lib/store";
import { Button, buttonStyles } from "./ui/button";
import { cn } from "@/lib/utils";
import { Modal } from "./ui/dialog";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "./ui/dropdown";
import { Field, Input } from "./ui/field";

const ROLE: Record<string, string> = { owner: "Owner", admin: "Admin", member: "Member" };

/** The sidebar's team switcher: your teams, then join another team with an invite code, or create one. */
export function TeamSwitcher() {
  const { s, act, refresh } = usePigeon();
  const [dialog, setDialog] = React.useState<"join" | "create" | null>(null);
  const teams = s.me?.teams ?? [];
  const cur = teams.find((t) => t.id === s.team) ?? teams[0];
  if (!cur) return null;
  const openDialog = (d: "join" | "create") => {
    trackFirstAction(`team_${d}_dialog`);
    track("team_dialog_opened", { dialog: d });
    setDialog(d);
    page(`/dashboard/team/${d}`, { dialog: d });
  };
  const closeDialog = () => {
    if (dialog) track("team_dialog_closed", { dialog });
    setDialog(null);
    restoreBasePage();
  };
  return (
    <>
      <Menu>
        <MenuTrigger asChild>
          <button type="button" aria-label="Switch team"
            className={cn(buttonStyles({ variant: "secondary" }), "w-full justify-start px-3 text-left font-normal data-[state=open]:bg-hover")}>
            <span className="min-w-0 flex-1 truncate"><span className="font-medium">{cur.name}</span> <span className="text-mute">· {ROLE[cur.role] ?? cur.role}</span></span>
            <ChevronsUpDown className="size-4 shrink-0 text-mute" aria-hidden />
          </button>
        </MenuTrigger>
        <MenuContent align="start" className="w-[var(--radix-dropdown-menu-trigger-width)] min-w-60">
          <div className="px-2.5 pb-1 pt-1.5 text-xs font-medium text-mute">Teams</div>
          <M.RadioGroup value={String(cur.id)} onValueChange={(v) => { trackFirstAction("team_switch"); track("team_switch_clicked", { target_team_id: Number(v) }); act(() => api("POST", "/team/" + v)); }}>
            {teams.map((t) => (
              <M.RadioItem key={t.id} value={String(t.id)}
                className="flex cursor-pointer select-none items-center gap-2 rounded-md px-2.5 py-2 text-sm outline-none data-[highlighted]:bg-hover">
                <span className="min-w-0 flex-1 truncate">{t.name} <span className="text-mute">· {ROLE[t.role] ?? t.role}</span></span>
                <M.ItemIndicator><Check className="size-4" aria-hidden /></M.ItemIndicator>
              </M.RadioItem>
            ))}
          </M.RadioGroup>
          <MenuSeparator />
          <MenuItem onSelect={() => openDialog("join")}><LogIn className="size-4 text-mute" aria-hidden /> Join a team with an invite code</MenuItem>
          <MenuItem onSelect={() => openDialog("create")}><Plus className="size-4 text-mute" aria-hidden /> Create a team</MenuItem>
        </MenuContent>
      </Menu>
      <JoinTeam open={dialog === "join"} onClose={closeDialog} onDone={refresh} />
      <CreateTeam open={dialog === "create"} onClose={closeDialog} onDone={refresh} />
    </>
  );
}

function useSubmit(event: string, onClose: () => void, onDone: () => void) {
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");
  const run = async (fn: () => Promise<unknown>, ok: string, extra?: Record<string, unknown>) => {
    setBusy(true); setErr("");
    const t0 = performance.now();
    try {
      await fn();
      toast.success(ok);
      track("toast_shown", { toast_type: "success", toast_id: event });
      track(event, { source: "switcher", ok: true, duration_ms: Math.round(performance.now() - t0), ...extra });
      onClose();
      onDone();
    } catch (e) {
      const msg = (e as Error).message;
      const status = e instanceof ApiError ? e.status : 0;
      track(event, { source: "switcher", ok: false, duration_ms: Math.round(performance.now() - t0), error_kind: classifyError(msg, status), ...extra });
      setErr(msg);
    } finally { setBusy(false); }
  };
  return { busy, err, setErr, run };
}

function JoinTeam({ open, onClose, onDone }: { open: boolean; onClose: () => void; onDone: () => void }) {
  const [code, setCode] = React.useState("");
  const { busy, err, setErr, run } = useSubmit("team_join_submitted", onClose, onDone);
  React.useEffect(() => { if (open) { setCode(""); setErr(""); } }, [open, setErr]);
  return (
    <Modal open={open} onOpenChange={(o) => !o && onClose()} title="Join a team" description="Paste the invite code someone on that team sent you. You'll switch to that team once you've joined.">
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); run(() => api("POST", "/join", { code: code.trim() }), "Joined the team", { invite_len: code.trim().length }); }}>
        <Field label="Invite code" hint="The whole code, including the part after the last dot.">
          <Input id="join_code" value={code} onChange={(e) => setCode(e.target.value)} placeholder="Paste the invite code" autoComplete="off" spellCheck={false} autoFocus className="ph-no-capture" data-ph-mask />
        </Field>
        {err && <p className="text-sm text-bad" role="alert">{err}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="ghost" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" loading={busy} disabled={!code.trim()}>Join team</Button>
        </div>
      </form>
    </Modal>
  );
}

function CreateTeam({ open, onClose, onDone }: { open: boolean; onClose: () => void; onDone: () => void }) {
  const [name, setName] = React.useState("");
  const { busy, err, setErr, run } = useSubmit("team_create_submitted", onClose, onDone);
  React.useEffect(() => { if (open) { setName(""); setErr(""); } }, [open, setErr]);
  return (
    <Modal open={open} onOpenChange={(o) => !o && onClose()} title="Create a team" description="A separate workspace with its own accounts and members. You'll be its owner.">
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); run(() => api("POST", "/teams", { name: name.trim() }), "Team created", { team_name_len: name.trim().length }); }}>
        <Field label="Team name">
          <Input id="new_team" value={name} maxLength={60} onChange={(e) => setName(e.target.value)} placeholder="Acme agency" autoFocus />
        </Field>
        {err && <p className="text-sm text-bad" role="alert">{err}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="ghost" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" loading={busy} disabled={!name.trim()}>Create team</Button>
        </div>
      </form>
    </Modal>
  );
}

