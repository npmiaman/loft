# Pigeon for VS Code

A chat panel that is Claude Code wired to Pigeon, with its own UI. Open it beside Claude Code and use both.

It runs your installed `claude` CLI (so it uses your existing Claude login) with the Pigeon MCP server attached (`pigeon mcp`, the one server for Loft's browsers, the agent and the campaign tools). Pigeon's tools render as cards instead of raw JSON.

## Who does what
- **Claude does the thinking**: it finds the people (reads communities and threads, judges fit), writes every DM, comment, post and reply, reads the replies and takes each conversation forward.
- **Pigeon is the hands**: it holds the Reddit accounts in Loft's browser profiles, sends within each account's limits and the team's shared limits, reads the inbox, and remembers who was already contacted. It needs no model key of its own for finding.
- Claude starts with `playbooks` for any multi-step job, checks the proxy (`proxy_check`) before working on a profile, and checks `shared_limits` before a batch.

## Install (dev)
`node scripts/install-local.mjs` copies this folder into VS Code in place. An open Pigeon panel notices new UI files within a few seconds and re-renders by itself (chats and a running Claude carry on); if the background code changed too, it asks once to reload the window.

```bash
ln -s "$PWD" ~/.vscode/extensions/pigeon.pigeon-vscode-0.7.3   # then: Developer: Reload Window
# or: open this folder in VS Code and press F5 (Extension Development Host)
```
Open with **Cmd+Alt+P** (editor, beside Claude Code) or the 🕊 activity-bar icon (sidebar). Both show the same session. The Loft app has to be running: `pigeon app --no-window`.

## Modes (Shift+Tab cycles)
| Mode | What Claude can do |
|---|---|
| **Sends** (default) | Everything, including sending DMs, posting comments and publishing posts, but only when you ask for that message or batch. Daily caps, active hours and the team's shared limits still apply. |
| **Drafts** | Reads and drafts. The send tools aren't registered at all: the server starts with `--no-send`, so it's enforced there, not just asked of Claude. |
| **Plan** | Lays out a plan and stops. Same `--no-send`. |

## The composer
- **`@`** opens a picker: the editor's selection and current file, then workspace folders and files (type to filter; ↑↓ and Enter or Tab to pick). Picking one attaches it as context above the box; a folder attaches with a listing of the files in it.
- **`@browser:`** at the start (or anywhere) of the message lets Claude browse the web for that message. It's plain text in the box: delete it to turn browsing off. The `+` menu and `/web` write it for you.
- `+` still uploads from the computer, and `/` lists commands.

## Cards
Every Pigeon tool has its own card. A card marked **LIVE** acts on Reddit (`send_lead`, `reply_dm`, `reply_engagement`, `post_comment`, `submit_post`, a direct DM/comment with `dry_run` off, or an agent job that sends). **dry run**, **fleet** and **network** badges mark previews, multi-profile calls and proxy checks. The catalog is `media/tools.js`; `tests/test_vscode_tools.py` fails if it and the server's tool list drift apart.

## The header chip
Read from the Loft app by the extension itself (not through Claude): **N browsers** running, **Loft app off** when it isn't answering on 127.0.0.1:4410, and a red **N no proxy** when a running profile has none (Reddit would see your own IP).

## Proxy and limits
- Proxy: if a profile isn't on one, Claude asks whether to continue without or add one; if you add one it opens Loft so you type the proxy in yourself (Claude never handles proxy credentials). Set `pigeon.requireProxy` to refuse unproxied profiles outright.
- Browsers: your plan's allowance caps how many run at once and how many profiles exist (default 2). `pigeon.maxBrowsers` overrides it for the MCP server.
- **Pigeon: Stop All Agents** asks every running profile to stop its agent (the browsers stay open). Stopping a chat only stops Claude; a running agent job carries on until it finishes.

## A hosted Pigeon (Loft on a server)
Set `pigeon.remoteUrl` to your server's MCP address (`https://mcp.example.com/mcp`, see `deploy/host/README.md`) and run **Pigeon: Set Remote Token**. The panel then connects to it over HTTPS instead of starting `pigeon mcp` here; the header chip says **hosted**. Drafts and Plan still work: the panel asks the server to make the session read-only and the server enforces it. Local-only things (the browsers chip, Stop All Agents) don't apply: ask Claude to stop an agent. Clear `pigeon.remoteUrl` to go back to a local Pigeon.

## Settings
`pigeon.mode`, `pigeon.remoteUrl`, `pigeon.command`, `pigeon.claudePath`, `pigeon.model`, `pigeon.permissionMode`, `pigeon.requireProxy`, `pigeon.maxBrowsers`, `pigeon.showThinking`, `pigeon.extraArgs`. (`pigeon.allowSend` is deprecated: use `pigeon.mode`.) `--allow-governor` is deliberately not exposed.

## Tests
`node --test test/tools.test.js test/fleet.test.js` (cards, LIVE rules, flags, prompt, the Loft watcher), and from the repo root `pytest tests/test_vscode_tools.py`.
