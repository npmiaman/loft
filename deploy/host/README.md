# Hosting Pigeon on a server (a Hostinger VPS)

Loft's browsers, the Pigeon agent and the MCP server run on one machine in the cloud. Claude (Claude Code, the VS Code panel) connects to it over HTTPS with a secret token. Your laptop can be off.

```text
Claude Code / VS Code panel ──HTTPS + token──▶ Caddy :443 ──▶ pigeon mcp --http :4430 ┐
                                                  (only /mcp and /health)             │ all on the server's loopback
you ──ssh -L──▶ Loft :4410 (add proxies, accounts)    screen :6080 (sign in to Reddit)│
                                       Camoufox browsers ── each through ITS OWN proxy ──▶ Reddit
```

Why everything is on one machine: Loft's control plane is loopback-only by design (nothing proxies it, nothing remote can reach it). The only thing that crosses the internet is Claude's connection to the MCP, and that is not the accounts' proxy.

## What you need
- **A VPS, not shared hosting.** Shared/web hosting can't run Docker or a browser (as far as I know; I haven't checked Hostinger's current plans). A KVM VPS with Ubuntu works; Hostinger has Ubuntu templates with Docker preinstalled, otherwise install Docker.
- **RAM:** each running browser is a full Firefox. Plan for about 1 GB per browser plus 1 GB for the rest (my estimate; I haven't measured Camoufox on a VPS: watch `docker stats`). Two browsers: start at 4 GB.
- **A domain** (or subdomain) whose DNS A record points at the VPS: in hPanel, Domains → DNS zone → add `A  mcp  <VPS IP>`.
- **One residential proxy per Reddit account.** A VPS has a datacenter IP, which Reddit distrusts. The server therefore starts with `--require-proxy`: a profile without a proxy won't run. (`PIGEON_MCP_ALLOW_DIRECT_IP=1` turns that off; don't.)

## Set it up
```bash
git clone https://github.com/npmiaman/loft.git && cd loft
cp deploy/host/.env.example deploy/host/.env
nano deploy/host/.env        # domain, token (openssl rand -base64 32), owner email + password, VNC password
docker compose -f deploy/host/docker-compose.yml --env-file deploy/host/.env up -d --build
docker compose -f deploy/host/docker-compose.yml logs -f pigeon     # wait for "up: https://<domain>/mcp"
```
After the first successful start you can delete `PIGEON_OWNER_PASSWORD` from `.env` (it's only used to create or sign in the owner; `docker inspect` can show it).

The first build is long (it builds the dashboard and the Pigeon extension, and downloads the browser, ~1.3 GB). First start creates the owner account, installs the extension and makes your team with one starter account (`pigeon host-init`, safe to repeat).

In hPanel's firewall, allow only **22, 80 and 443**. Everything else (Loft, the team server, the screen) listens on loopback.

## Connect Claude
**Claude Code:**
```bash
claude mcp add --transport http pigeon https://mcp.example.com/mcp --header "Authorization: Bearer <your token>"
```
**The VS Code panel:** set `pigeon.remoteUrl` to `https://mcp.example.com/mcp`, then run **Pigeon: Set Remote Token** (kept in VS Code's secret storage). Drafts and Plan modes still work: the panel asks the server to make that session read-only, and the server enforces it. The server's own `PIGEON_MCP_NO_SEND=1` makes every session read-only.

Not supported: adding it as a custom connector on claude.ai in the browser. That needs OAuth, which this doesn't implement.

## Sign in to Reddit, add proxies (over SSH, nothing public)
```bash
ssh -L 4410:127.0.0.1:4410 -L 6080:127.0.0.1:6080 <you>@<server>
```
- **http://127.0.0.1:4410** is Loft: add accounts and their proxies (Edit → Proxy → Test). Asking Claude to add a proxy tells you to do exactly this.
- **http://127.0.0.1:6080/vnc.html** is the server's screen (VNC password from `.env`). Ask Claude to start the profile, then sign in to Reddit in the window that appears. Google/Apple sign-in is blocked: Loft only opens Reddit.

## Option B: Run Camoufox on the user's machine (`pigeon bridge`)
If you prefer Camoufox browsers to run locally on a user's machine (using their display/RAM) while keeping the hosted MCP endpoint:
1. Run Loft locally on the user's machine (`pigeon app --no-window` or the desktop app on `:4410`).
2. Connect the user's machine outbound to the hosted server with your bearer token:
   ```bash
   PIGEON_MCP_TOKEN=<your token> pigeon bridge https://mcp.example.com --unique-ip
   ```
   While connected over `/ws/node`, the hosted MCP routes browser automation through that local node, enforcing unique residential proxies/exit IPs per active Camoufox instance (`{pid}` in sticky gateway usernames creates a distinct sticky IP per profile). Set `PIGEON_MCP_RELAY=only` on the server to disallow fallback to server browsers when no user node is connected.

## Running it
- **Update:** `git pull && docker compose -f deploy/host/docker-compose.yml --env-file deploy/host/.env up -d --build`
- **Rotate the token:** change `PIGEON_MCP_TOKEN` in `.env`, run `up -d` again, then `Set Remote Token` / `claude mcp add` with the new one.
- **Back up** the `pigeon-data` volume: it holds your accounts, profiles and the team's encryption keys.
- **Stop:** `docker compose ... down` (it gives open browsers up to 90 s to sync).

## Safety notes
- The token is the key to your accounts: long, random, only in `.env` and your clients. It's checked in constant time and never logged; a wrong one gets a bare 401. Requests must use the configured domain as their Host.
- Only `/mcp`, `/health`, `/node`, and `/ws/node` are reachable publicly (Caddy serves nothing else). `/health` answers `{"ok": true}` and nothing more; `/node` and `/ws/node` require the same constant-time Bearer token and allowed Host.
- Limits still apply: each account's daily cap and active hours, the team's shared DM/comment/post pool, and the browser allowance.

## What was tested, and what wasn't
- **Built and run** (arm64, in a 4 GB Docker VM on a Mac): the image builds; the container starts; first boot creates the owner, installs the extension and makes the team; the MCP answers over HTTP (bad or missing token 401, wrong Host 421, `/health` open, 52 tools); Loft's UI, noVNC and the VNC screen are up; **Camoufox launches on the virtual screen and the agent attaches**; a job on a profile with no proxy is refused; a read-only session can't send; `docker stop` exits cleanly in about a second. One running browser took the container from about 0.3 GB to 1.45 GB.
- The Caddyfile passes `caddy validate`.
- **Not tested:** x86 (Hostinger's VPS plans are x86; only the ARM build was run), a real VPS and its firewall, Caddy getting a real certificate, signing in to Reddit through noVNC, a profile on a real proxy, the compose file itself (no compose plugin here), and restarting with data kept in the named volume. Tell me what the first boot log says if anything fails.
