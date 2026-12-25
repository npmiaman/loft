# Product analytics (PostHog)

Pigeon sends product analytics to PostHog so we can see what customers actually do: every screen, click, feature,
job, error and timing, on every surface. It is built so the end-to-end encryption promise stays true.

## Instance and switches

| Setting | Where | Default |
|---|---|---|
| `POSTHOG_KEY` | env var for the Python app, desktop app, server, runner, CLI, MCP. Build-time for the extension (`WXT_POSTHOG_KEY`) and the web dashboard (it reads it at runtime from the desktop app, so no build var). VS Code: setting `pigeon.posthogKey`, else env `POSTHOG_KEY`. | Pigeon's project key is built in. Set the variable to an empty string to turn analytics off (no network call is made) |
| `POSTHOG_HOST` | same places (`WXT_POSTHOG_HOST` for the extension) | `https://us.i.posthog.com` |
| `PIGEON_TELEMETRY=0` | env var; also `telemetry: false` in `~/.pigeon-app/config.json` (desktop Settings toggle) | on when a key is set |
| VS Code | also honours `vscode.env.isTelemetryEnabled` | |

## What is never sent (hard rule, enforced by a scrubber on every surface)

- Message, DM, comment, post, reply, prompt, draft, LLM input/output **text**. Send lengths, counts, word counts, language, template-vs-AI instead.
- Proxy URLs, hosts, usernames, passwords. Send `has_proxy`, `proxy_scheme`, `proxy_country` (if already known), pass/fail, latency.
- Cookies, storage, fingerprints, passphrases, invite codes, team keys, API keys (DeepSeek, Pigeon), tokens, the control token.
- Reddit usernames of the customer's accounts or of leads. Send a salted SHA-256 hash (`account_hash`) when we need to tell accounts apart.
- Typed input in session replay (all inputs masked; elements with `data-ph-mask` or class `ph-no-capture` masked/blocked).
- Anything from reddit.com pages themselves. Replay and autocapture never run on Reddit.

Scrubber rule (same on all surfaces): drop any property whose key matches
`/(pass|secret|token|cookie|proxy_url|proxy$|key$|apikey|api_key|auth|fingerprint|invite|passphrase|text|body|content|message$|prompt|draft|html|username|email_body)/i`
unless the key is in the surface's explicit allow-list (`*_count`, `*_len`, `*_ms`, `has_*`, `is_*`). Strings over 200 chars are
truncated. URLs have userinfo and query strings stripped.

## Identity

- `distinct_id` before login: an anonymous install id, a UUID4 stored in `telemetry.json` in the app's config folder
  (`~/.pigeon-app`, or `PIGEON_HOME`, or the legacy `~/.loft`) by the Python app. VS Code reads the same file. The extension stores its own in `chrome.storage.local` (`ph_install_id`); in Loft mode it uses the app's.
- After login: `identify` with `distinct_id = "u:<server user id>@<server host hash>"`. Person properties: `email`, `name`,
  `role`, `team_id`, `team_name`, `plan`, `server_host_hash`, `first_seen_surface`. Alias the install id to it.
- Group analytics: group type `team`, key `team:<team id>@<server host hash>`, properties `name`, `member_count`, `profile_count`, `plan`.

## Super properties (on every event)

`surface` (`desktop_api`, `web`, `legacy_ui`, `viewer`, `cli`, `server`, `runner`, `mcp`, `agent`, `extension_panel`,
`extension_bg`, `extension_content`, `vscode`), `app_version`, `os`, `os_version`, `python_version` / `browser`,
`install_id`, `in_loft` (extension), `team_id`, `env` (`dev`/`prod`).

## Transport

- **Python** (`pigeon/analytics.py`): a background thread batches to `POST {host}/batch/` every 5 s or 50 events, built with
  `netguard.direct_client()` (`trust_env=False`): never through a profile proxy or an env proxy. Flushes at exit. Never raises,
  never blocks a request; drops events if the queue passes 10 000.
- **Desktop app endpoints** (FastAPI, `pigeon/desktop.py`, behind the existing `X-Pigeon` check):
  - `GET  /api/telemetry/config` returns
    `{"enabled": bool, "key": str|null, "host": str, "distinct_id": str, "install_id": str, "person": {...}, "groups": {"team": "..."}, "super": {...}, "notice_seen": bool, "replay": bool}`
  `replay` is true only once `notice_seen` is: the dashboard shows a one-time analytics notice (`POST /api/telemetry/notice`
  dismisses it and sends `telemetry_notice_acknowledged`), and no session is recorded before it. Customer-facing summary: [PRIVACY.md](PRIVACY.md).
  - `POST /api/telemetry` body `{"events": [{"event": str, "properties": {...}, "timestamp": iso8601?}]}` (max 200 per call):
    scrubbed again server-side, stamped with the app's identity/super properties, forwarded by the Python batcher. Returns `{"ok": true, "accepted": n}`.
  - `POST /api/telemetry/opt` body `{"enabled": bool}` stores the user's choice.
- **Web dashboard and legacy UI**: `posthog-js`, initialised from `/api/telemetry/config` (no build-time key), with
  `api_host: "/ingest"`. The desktop app forwards `/ingest/*` to PostHog (assets to `us-assets.i.posthog.com`) over a direct
  connection, so ad blockers that drop `posthog.com` requests do not drop events or replays. Off, it answers 204 and sends nothing.
  The rest as before: Autocapture, `$pageview` per
  page/tab change, `$pageleave`, session replay with `maskAllInputs: true`, exception autocapture, web vitals.
- **Extension**: in Loft (a `loft.json` is present) the browser is on the account's residential proxy, so the extension
  **never** talks to PostHog: it POSTs batches to the local app's `http://127.0.0.1:4410/api/telemetry` (localhost is not
  proxied). As a store install it batches straight to `{host}/batch/`. No posthog-js and no replay in the extension
  (MV3 forbids remote code and replay would burn proxy bandwidth).
- **VS Code**: Node `https` POST to `{host}/batch/` from the extension host, batched.

## Volume and naming exceptions

- Polled GETs (`/api/state`, `.../pigeon/status`) send one `api_request` / `ui_api_call` per route per minute with
  `poll_count`, not one per poll. Failed polls are always sent.
- `error_message` is allowed despite the `message$` rule, but cleaned first: URL userinfo and query stripped, emails
  replaced with `<email>`, cut to 200 chars. The web dashboard drops it and sends only `error_kind`.
- LLM token counts are `prompt_token_count` / `completion_token_count` (the regex would drop `prompt_tokens`).

## Event naming

`snake_case`, `object_action` past tense: `profile_created`, `agent_job_started`, `dm_sent`. Every action that can fail has
`ok: bool`, and on failure `error_kind` (a short class/code, never the raw message if it may hold user data) plus
`error_message` scrubbed and truncated. Durations are `duration_ms`. Explicit events are listed per surface in the catalog below.

## Event catalog


### Python: desktop app, team server, runner, CLI, MCP, Reddit agent, legacy UI and viewer

#### Python surfaces (`pigeon/`)

Transport and helpers: `pigeon/analytics.py`. Every event carries the super properties `surface`, `app_version`, `os`, `os_version`,
`python_version`, `install_id`, `env`, `$lib=pigeon-python`, plus `team_id` and `$groups.team` once a team is known. Actions that can fail
carry `ok`, and on failure `error_kind` (exception class, `Class:status` for HTTP errors, or a short code). Durations are `duration_ms`.
Reddit usernames are only ever sent as `account_hash` / `lead_hash` (salted SHA-256, `analytics.hash_id`). The install id and salt
live in `<app config dir>/telemetry.json` (the app's existing config dir: `~/.pigeon-app`, or the legacy `~/.loft` when that is the one
in use; `PIGEON_HOME` overrides), and the opt-out is `telemetry: false` in that dir's `config.json`.

Surface-specific allow-list addition: `error_message` (value has URLs stripped of userinfo/query, emails replaced by `<email>`, cut to 200).

#### Identity and plumbing (all Python surfaces)

| event | when | properties |
|---|---|---|
| `$identify` | desktop app sign-in / register, desktop start when already signed in, team switch, CLI `login`/`register` | `$anon_distinct_id`, `$set` {email, name, role, team_id, team_name, team_count, plan_browsers, server_host_hash}, `$set_once` {first_seen_surface} |
| `$groupidentify` | same moments, for the current team | `$group_type=team`, `$group_key=team:<id>@<host hash>`, `$group_set` {name, member_count, profile_count, plan_browsers} |
| `$exception` | caught crash in a browser session, CLI crash, interactive session crash | `error_kind`, `error_message`, `$exception_list` (type, cleaned value, last frame file/line/function only), plus context (`phase`, `profile_id`, `command`) |

#### Desktop app API (`surface=desktop_api`, `pigeon/desktop.py`)

| event | when | properties |
|---|---|---|
| `api_request` | every `/api/*` and `/v1/*` call except `/api/telemetry*` (polled GETs `/api/state`, `/api/extension`, `/api/auth/status`, `.../pigeon/status`, `/v1/.../status` are folded: first, then at most one a minute per route; errors always) | `method`, `route` (template, e.g. `/api/profiles/{pid}/run`), `status`, `ok`, `duration_ms`, `api` (`ui`/`automation`), `poll_count` (folded routes) |
| `desktop_app_started` | `pigeon app` starts | `port`, `is_native`, `is_browser_installed`, `is_web_ui` |
| `desktop_app_closed` | native window closed | `duration_ms`, `is_native` |
| `telemetry_opted_out` / `telemetry_opted_in` | POST `/api/telemetry/opt` | (opt-out is the last event sent) |
| `user_registered` / `user_logged_in` | POST `/api/login` (signup or not) | `ok`, `duration_ms`, `has_ca`, `has_invite`, `has_name`, `is_local_server`, `has_team`, `error_kind` |
| `user_logged_out` | POST `/api/logout` | |
| `user_name_changed` | PATCH `/api/me` | `ok`, `duration_ms`, `name_len` |
| `team_created` | POST `/api/teams` | `ok`, `duration_ms`, `name_len` |
| `team_switched` | POST `/api/team/{tid}` | `team_id` |
| `team_joined` | POST `/api/join` | `ok`, `duration_ms`, `has_key_part`, `is_already_member`, `is_key_adopted`, `role` |
| `extension_installed` | POST `/api/extension/install`, `/v1/extension/install` | `ok`, `duration_ms`, `api` |
| `profile_created` | POST `/api/profiles`, `/v1/profiles`, the starter profile of a new team | `ok`, `duration_ms`, `source` (`ui`/`automation`/`starter`), `os`, `has_proxy`, `proxy_scheme`, `proxy_source` (`manual`/`pool`/`none`), `has_proxy_name`, `has_start_url`, `has_notes`, `notes_len`, `tag_count`, `canvas`, `existing_profile_count`, `profile_id`, `error_kind` (`proxy_pool`, `HTTPException:403` plan limit, ...) |
| `profile_bulk_created` | POST `/api/profiles/bulk`, `/v1/profiles/bulk` | `ok`, `duration_ms`, `api`, `requested_count`, `created_count`, `proxy_count`, `tag_count`, `os`, `has_start_url`, `canvas` |
| `profile_edited` | PATCH `/api/profiles/{pid}`, `/v1/profiles/{pid}` | `ok`, `duration_ms`, `api`, `profile_id`, `fields_changed` (field names), `field_count`, `is_proxy_cleared`, `tag_count` |
| `profile_deleted` | DELETE `/api/profiles/{pid}`, `/v1/profiles/{pid}` | `ok`, `duration_ms`, `api`, `profile_id` |
| `profile_run_started` | POST `.../run` (local, UI), `/v1/.../start` (local, automation), `.../cloud` and `/v1/.../cloud` | `ok`, `duration_ms`, `where` (`local`/`cloud`), `api`, `profile_id`, `open_page`, `running_count`, `is_headless`, `has_require_proxy`, `has_unique_ip`, `runner_count`, `has_runner_choice`, `error_kind` |
| `profile_stopped` | POST `.../stop`, `/v1/.../stop` | `profile_id`, `api`, `run_duration_ms` |
| `profile_run_exited` | the `pigeon run` subprocess exits | `profile_id`, `exit_code`, `ok`, `duration_ms`, `is_stopped_by_user`, `log_line_count` |
| `browser_install_started` / `browser_install_finished` | POST `/api/browser/install`; the download job exits | `is_installed`; `exit_code`, `ok`, `duration_ms` |
| `profile_force_unlocked` | POST `.../unlock` | `ok`, `duration_ms`, `profile_id` |
| `profile_shares_viewed` | GET `.../shares` | `profile_id`, `share_count` |
| `profile_shared` / `profile_unshared` | POST / DELETE `.../shares` | `ok`, `duration_ms`, `profile_id`, `level` |
| `proxy_tested` | POST `/api/proxy/test` | `ok`, `latency_ms`, `duration_ms`, `proxy_scheme`, `has_proxy_auth`, `is_stable`, `is_ipv6`, `error_kind` (`auth_rejected`/`timeout`/`connect_failed`) |
| `profile_proxy_revealed` | GET `.../proxy` (the edit dialog shows the address) | `profile_id`, `has_proxy`, `has_proxy_name` |
| `cookies_imported` | POST `.../cookies` (UI, automation) | `ok`, `duration_ms`, `api`, `profile_id`, `format` (`json`/`netscape`), `cookie_count`, `reddit_cookie_count` |
| `cookies_exported` | GET `.../cookies` (UI, automation) | `ok`, `duration_ms`, `api`, `profile_id`, `cookie_count`, `reddit_cookie_count` |
| `profile_exported` / `profile_imported` | POST `.../export`, `/api/import` | `ok`, `duration_ms`, `profile_id`, `has_passphrase`, `size_bytes`, `has_name` |
| `template_created` / `template_deleted` | POST / DELETE `/api/templates` | `ok`, `duration_ms`, `os`, `has_proxy`, `has_start_url`, `tag_count`, `canvas` |
| `runner_added` / `runner_deleted` | POST / DELETE `/api/runners` | `ok`, `duration_ms`, `is_https` |
| `member_invited` / `member_role_changed` / `member_removed` | POST `/api/invite`, POST `/api/members/{uid}/role`, DELETE `/api/members/{uid}` | `ok`, `duration_ms`, `role` |
| `agent_op_requested` | POST `.../pigeon/op` | `ok`, `duration_ms`, `profile_id`, `op`, `arg_names` |
| `agent_job_requested` | POST `.../pigeon/job` | `ok`, `duration_ms`, `profile_id`, `job_kind`, `arg_names` |
| `agent_start_requested` / `agent_stop_requested` | POST `.../pigeon`, `.../pigeon/stop` | `ok`, `duration_ms`, `profile_id`, `mode` |
| `shared_memory_viewed` | GET `/api/pigeon/brain` | `days`, `limit`, `subreddit_count`, `has_product` |
| `settings_changed` | AI key set/cleared (`setting=ai_key`, `is_set`), PUT `/api/logging` (`setting=logging`, `keys`, `key_count`, `preset`, `enabled_count`), agent `settings_set` (`setting=agent`, see agent table) | `setting`, `ok`, `error_kind` |
| `team_key_rotation_previewed` / `team_key_rotated` | GET `/api/rotate-key/preview`, POST `/api/rotate-key` | `ok`, `duration_ms` |
| `overview_viewed` | GET `/api/overview` | |
| `team_backup_exported` / `team_backup_restored` | POST `/api/backup`, `/api/restore` | `ok`, `duration_ms`, `size_bytes`, `profile_count`, `template_count` |
| `review_viewed` | GET `/api/review` | `draft_count`, `not_here_count`, `account_count` |
| `review_action` | POST `/api/review/{pid}/op` | `ok`, `duration_ms`, `profile_id`, `op`, `is_live`, `is_edited`, `message_len` |
| `audit_viewed` / `audit_posted` | GET / POST `/api/audit` | `category`, `has_profile_filter`, `row_count`; `ok`, `action`, `has_profile`, `detail_len` |
| `automation_key_viewed` | GET `/api/apikey` | |
| `session_ctl_forwarded` | POST `/v1/profiles/{pid}/ctl` | `ok`, `duration_ms`, `profile_id`, `method`, `ctl_path` |

#### Browser engine and session (`pigeon/engine.py`, `pigeon/session.py`; surface of the process running them, usually `cli` for `pigeon run`)

| event | when | properties |
|---|---|---|
| `profile_synced_down` | profile data pulled before a launch (`kind=browser`) or a data-only open (`kind=data`); also on failure before launch | `ok`, `profile_id`, `kind`, `size_bytes`, `version`, `duration_ms`, `error_kind` |
| `browser_launched` | Camoufox is up (or failed to start) | `ok`, `duration_ms`, `profile_id`, `is_headless`, `has_proxy`, `os`, `has_extension`, `audit_count`, `audit_mismatch_count`, `has_exit_ip`, `canvas`, `phase`, `error_kind` |
| `browser_closed` | the browser session ends | `ok`, `duration_ms` (session length), `profile_id`, `error_kind` |
| `profile_synced_up` | profile data pushed after a session | `ok`, `kind`, `profile_id`, `size_bytes`, `version`, `duration_ms`, `error_kind`, `is_kept_locally` |
| `session_started` / `session_ended` | interactive run: control channel up / window closed | `profile_id`, `has_proxy`, `has_central`, `has_start_url`, `has_exit_ip`; `reason` (`window_closed`/`stop_requested`/`browser_gone`/`error`), `duration_ms`, `mb_used_today`, `mb_used_session`, `daily_mb_cap` |
| `proxy_pool_allocated` | a pool proxy is handed to a new profile (single or batch) | `ok`, `requested_count`, `pool_count`, `used_count`, `free_count`, `error_kind=exhausted` |
| `proxy_collision_blocked` | a proxy is refused because another profile already has it | `profile_count`, `is_edit` |
| `cloud_session_requested` | the app asks a cloud runner to run a profile | `ok`, `duration_ms`, `profile_id`, `status`, `is_https`, `error_kind` |

#### CLI (`surface=cli`, `pigeon/cli.py`; also covers `pigeon agent ...`)

| event | when | properties |
|---|---|---|
| `cli_command` | every CLI invocation ends (including long-running `app`, `server`, `mcp`, `runner serve`, `run`) | `command`, `subcommand`, `flags` (flag names only), `ok`, `exit_code`, `duration_ms` |
| `user_registered` / `user_logged_in` | `pigeon register` / `pigeon login` | `ok`, `duration_ms`, `has_ca`, `has_invite` |
| `bridge_started` / `bridge_connected` / `bridge_disconnected` / `bridge_stopped` | `pigeon bridge` lifecycle | `is_wss`, `has_node_name`; `was_connected`, `error_kind`, `retry_delay_ms` |
| `host_init_finished` | `pigeon host-init` | `ok`, `duration_ms`, `step_count`, `is_already`, `error_kind` |

#### Team server (`surface=server`, `pigeon/server.py`; `distinct_id` is the acting person `u:<id>@<host hash>`, `$groups.team` from the route)

| event | when | properties |
|---|---|---|
| `server_started` | `create_app` | `db`, `blobs`, `is_open_signup` |
| `server_request` | every request except `/health` | `method`, `route` (template), `status`, `ok`, `duration_ms`, `is_authed` |
| `server_<audit action>` | every audited action, e.g. `server_team_created`, `server_invite_created`, `server_member_joined`, `server_member_role`, `server_member_removed`, `server_profile_created`, `server_profile_edited`, `server_profile_deleted`, `server_profile_shared`, `server_profile_unshared`, `server_profile_started` (lock), `server_profile_stopped` (unlock), `server_profile_force_unlocked`, `server_profile_synced`, `server_team_key_rotation_started`, `server_team_key_rotated`, `server_team_key_rotation_aborted`, `server_template_created`, `server_template_deleted`, `server_runner_added`, `server_runner_removed`, `server_pigeon_config`, `server_pigeon_logging_config`, plus client-posted audit actions (`server_infra_proxy`, `server_infra_fingerprint`, `server_infra_error`, ...) | `team_id`, `profile_id`, `detail_len` (the detail text itself is never sent) |
| `server_user_registered` | POST `/auth/register` | `is_first_user`, `has_invite`, `is_open_signup` |
| `server_user_logged_in` | POST `/auth/login` | `ok`, `error_kind` (`bad_password`/`no_account`) |
| `server_profile_uploaded` / `server_profile_downloaded` | PUT / GET `/profiles/{pid}/data` | `profile_id`, `size_bytes`, `version`, `pruned_count`, `is_old_version` |
| `server_pigeon_claimed` | POST `/teams/{tid}/pigeon/claim` | `kind`, `ok`, `is_backfill`, `has_subreddit`, `is_stale_lead`, `is_dedupe_hit`, `error_kind=duplicate` |
| `server_pigeon_limit_hit` | a team-wide limit refuses a claim (429) | `kind`, `scope`, `cap_count`, `used_count` |
| `server_pigeon_finished` | POST `/teams/{tid}/pigeon/events/{eid}` | `kind`, `status`, `has_error` |
| `server_pigeon_seen_checked` | POST `/teams/{tid}/pigeon/seen` | `kind`, `target_count`, `seen_count` |

#### Cloud runner (`surface=runner`, `pigeon/runner.py`; session events use the starter's `distinct_id` and team group)

| event | when | properties |
|---|---|---|
| `runner_started` | `create_runner` | `idle_minutes`, `max_session_count` |
| `runner_session_started` / `runner_session_start_failed` | POST `/sessions` | `profile_id`, `has_ca`, `live_session_count`; `error_kind` (`runner_full`/`already_running`) |
| `runner_session_ended` | the session's browser thread ends | `profile_id`, `reason`, `status`, `ok`, `duration_ms`, `frame_count`, `viewer_visit_count`, `tab_count`, `input_count`, `input_<type>_count` (click, move, scroll, key, type, goto, back, forward, reload, tab, newtab, closetab, other) |
| `runner_session_idle_stopped` | the reaper stops an unwatched session | `profile_id`, `idle_ms` |
| `runner_session_stop_requested` | DELETE `/sessions/{sid}` | `profile_id`, `by` (`admin`/`viewer`), `status` |
| `runner_viewer_connected` / `runner_viewer_disconnected` | viewer websocket opens / closes | `profile_id`, `viewer_count`, `status`; `duration_ms`, `frame_count` |

#### MCP (`surface=mcp`, `pigeon/mcp.py`, `pigeon/mcp_server.py`, `pigeon/mcp_http.py`)

| event | when | properties |
|---|---|---|
| `mcp_server_started` / `mcp_server_stopped` | `pigeon mcp` (stdio) / `pigeon mcp --http` | `transport`, `mode` (`send`/`no_send`), `is_no_send`, `is_governor_allowed`, `is_proxy_required`, `relay_mode`, `public_host_count`, `is_loopback`, `is_insecure`; `duration_ms` |
| `mcp_tool_called` | every tool call, orchestrator and direct tools alike | `tool`, `ok`, `duration_ms`, `profile_count`, `dry_run`, `error_kind` (exception class, or the tool result's `code`/`reason`), `arg_names`, `positional_count`, `is_no_send`, `result_count` |
| `mcp_http_rejected` | bad bearer token or host on the HTTP / relay endpoint | `transport`, `reason`, `method` |
| `relay_node_connected` / `relay_node_disconnected` | a `pigeon bridge` node connects to / leaves the hosted MCP | `is_replacing`; `duration_ms`, `reply_count`, `is_current` |
| `relay_request` | the hosted MCP forwards a call to the node | `ok`, `status`, `method`, `duration_ms`, `error_kind` (`no_node`/`timeout`) |

#### Reddit agent (`surface=agent`, `pigeon/agent/*`)

| event | when | properties |
|---|---|---|
| `agent_job_started` | a job starts in an attached session (`where=attached`) or an unattended `with_agent` run (`where=unattended`) | `job_kind` (run, setup, discover, send, post, replies, reply, reply_comment, read_chat, scan, submit, doctor, or the CLI label), `mode`, `profile_id`, `profile_count`, `arg_names`, `writer`, `is_warmup`, `account_hash`, `has_central`, `is_headless` |
| `agent_job_finished` | the job ends normally or is stopped | the start props, `ok`, `is_stopped`, `duration_ms`, and every outcome counted during the job as `<name>_count`: `posts_read`, `threads_opened`, `comments_read`, `subreddits_visited`, `empty_subreddit_reads`, `scanned`, `leads_scored`, `leads_found`, `leads`, `upvotes`, `comments_drafted`, `comments_posted`, `dms_drafted`, `dms_skipped_team`, `dm_draft_failures`, `dms_sent`, `dms`, `dm_failures`, `dms_skipped_already_contacted`, `dm_replies_sent`, `replies_read`, `engagements_found`, `conversations_read`, `posts_submitted`, `central_dedupe_hits`, `central_unreachable`, `governor_pauses`, `governor_blocks_<reason>`, `errors` |
| `agent_job_failed` | the job raised | the finished props with `ok=false`, `error_kind` |
| `agent_session_started` | `Agent.run` begins a browsing/DM session | `mode`, `session_minutes`, `is_warmup`, `warmup_day`, `effective_cap`, `enabled_subreddit_count`, `has_product`, `writer`, `dm_mode`, `lead_count`, `pace`, `account_hash` |
| `agent_op_called` | any state operation that changes something (read-only list/show ops are skipped) | `op`, `ok`, `duration_ms`, `arg_names`, `is_live`, `has_central`, numeric `*count`/`added`/`imported`/`cleared` results |
| `settings_changed` (`setting=agent`) | `settings_set` | `keys`, `key_count`, `is_warmup_restarted`, `values` (only bool/number/short-string settings; never `my_username` or `ai_guidance`) |
| `dm_sent` | a cold DM was attempted | `ok`, `lead_hash`, `fit`, `source`, `message_len`, `word_count`, `daily_dm_count`, `is_warmup`, `error_kind` (Reddit code: `rate-limit`, `captcha`, `blocked`, `no-chat-button`, ...) |
| `dm_reply_sent` | answer to someone who replied | `ok`, `lead_hash`, `message_len`, `word_count`, `thread_message_count`, `error_kind` |
| `comment_posted` | a drafted comment was posted (or refused) | `ok`, `comment_len`, `word_count`, `daily_comment_count`, `is_dedupe_hit`, `error_kind` (`team_already_commented`, ...) |
| `comment_reply_sent` | answer under a comment that replied to us | `ok`, `engagement_kind`, `reply_len`, `word_count`, `error_kind` |
| `post_submitted` | a post idea was submitted | `ok`, `title_len`, `body_len`, `is_forced`, `rules_risk`, `error_kind` |
| `replies_checked` | `check_replies` | `awaiting_count`, `chat_room_count`, `inbox_item_count`, `new_reply_count`, `new_engagement_count`, `via_inbox_count`, `via_chat_count` |
| `conversation_read` | a full DM conversation was read | `lead_hash`, `pm_count`, `chat_message_count`, `is_chat_ok` |
| `page_scanned` | page scan job | `item_count`, `added_count`, `is_scored`, `has_url` |
| `product_analyzed` | setup reads the product site | `ok`, `duration_ms`, `has_extra`, `extra_len`, `persona_count`, `pain_phrase_count`, `competitor_count`, `search_query_count` |
| `subreddits_discovered` | discover | `found_count`, `enabled_count`, `manual_count`, `high_risk_count` |
| `reddit_account_identified` | the agent learns which Reddit user the profile is | `ok`, `account_hash`, `error_kind=not_logged_in` |
| `agent_page_unreadable` / `agent_empty_state` | no posts could be read on a subreddit; nothing to do (`what=no_enabled_subreddit`/`page_scan_nothing`) | `page`, `what` |
| `doctor_ran` | doctor job | `page_count`, `check_count`, `failed_count`, `failed_checks` (check names) |
| `governor_blocked` | the governor holds a DM, comment or browse (once per account/action/reason per 10 min) | `action` (`dm`/`comment`/`browse`), `reason` (`daily_cap`, `paused`, `outside_active_hours`, `bandwidth_cap`), `daily_dm_count`, `daily_comment_count`, `cap_count`, `is_warmup`, `pause_left_ms`, `mb_used`, `mb_cap`, `active_start`, `active_end`, `account_hash` |
| `governor_paused` | the account is paused after Reddit pushed back | `reason` (`rate_limit`/`captcha`/`repeated_failures`), `action`, `pause_ms`, `account_hash` |
| `team_limit_hit` | a team-wide DM limit held a DM | `kind`, `scope`, `cap_count`, `used_count` |
| `central_claimed` | a claim on the team's shared memory | `kind` (dm, lead, comment, upvote, post), `ok`, `is_dedupe_hit`, `error_kind` (`duplicate`/`own_account`/`team_limit`), `scope`, `profile_id` |
| `central_unreachable` | the shared memory could not be reached | `call`, `error_kind`, `action` |
| `llm_called` | every DeepSeek completion | `provider=deepseek`, `model`, `ok`, `duration_ms`, `attempt_count`, `is_json_mode`, `max_tokens`, `prompt_len`, `response_len`, `prompt_token_count`, `completion_token_count`, `cached_token_count`, `error_kind` (`http_401`, `http_402`, `http_429`, ...) |
| `rotation_started` / `rotation_finished` | `pigeon agent run-all` rotation | `mode`, `profile_count`, `rounds`, `is_shuffled`, `is_dry_run`, `has_time_budget`; `ok`, `duration_ms`, `visit_count`, `<status>_count` (ran, skipped, failed, interrupted, would_run), `total_<outcome>_count` |
| `rotation_account_visited` | each account visit in a rotation | `profile_id`, `round`, `status`, `mode`, `<outcome>_count` |

#### Legacy desktop page (`surface=legacy_ui`, `pigeon/ui.html`) and cloud viewer (`surface=viewer`, `pigeon/viewer.html`)

posthog-js loads (official snippet, assets from `https://us-assets.i.posthog.com`) only when `GET /api/telemetry/config` (legacy page) or
`GET /v/{sid}/telemetry?t=<view token>` (viewer, new runner endpoint, same shape) says `enabled`. Both pages scrub in `before_send`
with the contract regex and strip query strings from every URL property (the viewer's view token never leaves). Neither page had a CSP,
so none needed changing.

| event | when | properties |
|---|---|---|
| autocapture (`$autocapture`), `$pageleave`, `$exception` | both pages; the viewer masks all element text and attributes | posthog-js defaults |
| session replay | legacy page only: `maskAllInputs: true`, `[data-ph-mask], .ph-no-capture` masked, `.ph-no-capture` blocked. Off in the viewer | |
| `$pageview` | legacy page: each screen (`login`, `no_team`, `profiles`, `team`, `activity`, `overview`); viewer: page load | `screen`, `$current_url` (`/legacy#<screen>`) |
| `dialog_opened` / `dialog_closed` | legacy page dialogs (new, bulk, edit, share, cookie, export, import) | `dialog`, `screen` |
| `ui_error_shown` / `ui_notice_shown` | legacy page inline notice | `screen`, `message_len` |
| `login_submitted` | legacy sign-in / create account | `is_signup` |
| `row_menu_opened` | legacy profile row "more" menu | `screen` |
| `viewer_inputs` | viewer, every 30 s and on page hide | `input_count`, `input_<type>_count` |

### Web dashboard

#### Web dashboard (`web`, `posthog-js`)

Auto-captured by `posthog-js`: `$autocapture`, `$pageleave`, `$exception`, web vitals (`capture_performance: true`), and session replay (`maskAllInputs: true`, `maskTextSelector: "[data-ph-mask]"`).

| event | when | properties |
|---|---|---|
| `$pageview` | Any visible page, tab, drawer, or modal changes | `$current_url`, `$pathname`, `screen` (`/auth/login`, `/auth/signup`, `/onboarding/no-team`, `/onboarding/no-key`, `/dashboard/accounts`, `/dashboard/accounts/add`, `/dashboard/accounts/add-many`, `/dashboard/accounts/edit`, `/dashboard/accounts/share`, `/dashboard/accounts/proxy`, `/dashboard/accounts/bulk-tag`, `/dashboard/accounts/agent/<tab>`, `/dashboard/review`, `/dashboard/overview`, `/dashboard/activity`, `/dashboard/team/<tab>`, `/dashboard/team/join`, `/dashboard/team/create`, `/dashboard/team/backup`, `/dashboard/team/restore`, `/dashboard/settings/<section>`), plus active `tab`, `team_tab`, `section`, `profile_id`, `dialog`, `mode`, `is_first_account` when applicable |
| `ui_first_action` | First user action after page load (once per session) | `action`, `duration_ms` |
| `ui_api_call` | Every HTTP call in `api()` / `apiFile()` (excluding `/telemetry/config`) | `method`, `path` (numeric segments replaced with `:id`), `status`, `duration_ms`, `ok`, `is_poll` |
| `ui_error` | Failed HTTP/network call in `api()` / `apiFile()` | `method`, `path`, `status`, `duration_ms`, `error_kind`, `error_message` |
| `toast_shown` | Success or error toast displayed | `toast_type` (`success` \| `error`), `toast_id`, `error_kind` (on error), `profile_id` (in drawer) |
| `toast_action_clicked` | Action button inside a toast clicked (e.g. Add AI key) | `toast_id`, `profile_id` |
| `empty_state_shown` | An empty state renders (Accounts, Share, People, Comments, Subreddits, Review, Activity) | `surface`, `reason`, `profile_id` (in drawer), `category` (in Activity) |
| `copy_clicked` | User copies invite code, automation API key, or post idea | `kind`, `ok` (where async), `profile_id` (for post idea) |
| `file_downloaded` | User downloads CSV export or team backup | `kind` (`leads_csv` \| `team_backup`), `profile_id`, `row_count`, `size_bytes` |
| `confirm_dialog_opened` | Confirmation modal shown | `action`, `is_danger` |
| `confirm_dialog_confirmed` | Confirmation modal accepted | `action`, `is_danger` |
| `confirm_dialog_cancelled` | Confirmation modal cancelled or dismissed | `action`, `is_danger` |
| `app_connect_failed` | Initial `/api/state` connection fails before state loads | `error_kind` |
| `app_connection_lost` | Desktop app stops responding after initial load | `error_kind` |
| `app_connection_restored` | Connection to desktop app recovers | (super properties only) |
| `app_retry_clicked` | Retry button clicked in connection-lost banner | (super properties only) |
| `auth_mode_switched` | User switches between Sign in and Create account | `to_mode` (`signin` \| `signup`) |
| `auth_password_visibility_toggled` | Password eye toggle clicked on login/signup | `shown` |
| `auth_validation_failed` | Client-side validation blocks login/signup submit | `mode`, `reason` |
| `auth_started` | Login or signup request sent | `mode`, `is_first_account`, `has_name`, `has_invite` |
| `auth_succeeded` | Login or signup succeeded | `mode`, `is_first_account`, `duration_ms` |
| `auth_failed` | Login or signup failed | `mode`, `is_first_account`, `duration_ms`, `error_kind` |
| `auth_sign_in_instead_clicked` | "Sign in instead" shortcut clicked after email-exists error | (super properties only) |
| `auth_signout_clicked` | Sign out clicked from account menu or Settings | (super properties only) |
| `auth_relogin_clicked` | "Sign in again" clicked on NoKey screen | (super properties only) |
| `onboarding_no_team_shown` | User is signed in with no teams | (super properties only) |
| `onboarding_no_key_shown` | User is signed in without the team encryption key | (super properties only) |
| `onboarding_step_completed` | Onboarding checklist step 1, 2, or 3 completes | `step` (`1` \| `2` \| `3`), `name` (`add_account` \| `connect_reddit` \| `start_agent`) |
| `onboarding_dismissed` | Get started checklist dismissed | `step_has`, `step_opened`, `step_agent` |
| `browser_install_banner_shown` | Missing-browser callout appears | (super properties only) |
| `browser_install_clicked` | "Install browser" clicked | (super properties only) |
| `browser_install_finished` | Browser download job finishes or fails | `ok`, `duration_ms`, `error_kind` |
| `nav_tab_changed` | Top-level navigation changes | `tab`, `sub` |
| `nav_clicked` | Sidebar or mobile menu page button clicked | `tab`, `source` (`sidebar` \| `mobile_menu`) |
| `mobile_menu_toggled` | Mobile header menu opened or closed | `open` |
| `account_menu_clicked` | Sidebar account menu item selected | `item` (`settings_profile` \| `settings_appearance` \| `settings_automation` \| `sign_out`) |
| `team_switched` | Active team changes in state after switch | `team_id`, `role` |
| `team_switch_clicked` | Team selected in team switcher | `target_team_id` |
| `team_dialog_opened` | Join or Create team modal opened from switcher | `dialog` (`join` \| `create`) |
| `team_dialog_closed` | Join or Create team modal closed | `dialog` |
| `team_create_clicked` | Create team clicked on NoTeam onboarding | `source` |
| `team_create_submitted` | Create team request completes or fails | `source`, `ok`, `team_name_len`, `duration_ms`, `error_kind` |
| `team_join_clicked` | Join team clicked on NoTeam onboarding | `source` |
| `team_join_submitted` | Join team request completes or fails | `source`, `ok`, `invite_len`, `duration_ms`, `error_kind` |
| `team_key_join_submitted` | Invite key submitted on NoKey screen | `ok`, `invite_len`, `duration_ms` |
| `account_create_clicked` | Add account button clicked | `source` (`header` \| `empty_state`) |
| `extension_install_gate_shown` | Extension install gate shown in Add Account modal | `can_install` |
| `extension_install_clicked` | Install extension clicked | (super properties only) |
| `extension_installed` | Extension install finishes or fails | `ok`, `duration_ms`, `error_kind` |
| `account_create_validation_failed` | Add account form blocked by invalid proxy | `reason` |
| `account_create_submitted` | Add account submitted | `ok`, `has_proxy`, `proxy_scheme`, `duration_ms` |
| `account_create_cancelled` | Add account cancelled/closed | (super properties only) |
| `account_bulk_create_submitted` | Add many accounts submitted | `ok`, `account_count`, `proxy_count`, `tag_count`, `has_start_url`, `duration_ms` |
| `account_bulk_create_cancelled` | Add many accounts cancelled/closed | (super properties only) |
| `account_edit_opened` | Edit account dialog opened | `profile_id` |
| `account_edit_submitted` | Edit account saved | `profile_id`, `ok`, `has_proxy`, `proxy_changed`, `duration_ms` |
| `account_share_opened` | Share account dialog opened | `profile_id` |
| `account_share_changed` | Member share level changed | `profile_id`, `target_user_id`, `access_level`, `ok`, `error_kind` |
| `account_share_invite_clicked` | "Invite someone" clicked inside empty Share modal | `profile_id` |
| `accounts_search_changed` | Accounts search query changed (debounced) | `query_len`, `result_count` |
| `accounts_filter_changed` | Accounts status filter changed | `filter` |
| `accounts_tag_filter_changed` | Tag filter applied or cleared | `active` |
| `accounts_sort_changed` | Accounts table sorted by column | `sort_key`, `sort_dir` |
| `accounts_filters_cleared` | "Show all accounts" clicked on empty filter state | (super properties only) |
| `account_row_selected` | Account row checkbox toggled | `profile_id`, `selected`, `selected_count` |
| `accounts_select_all_clicked` | Select all checkbox toggled | `checked`, `count` |
| `accounts_selection_cleared` | Clear selection clicked | `previous_count` |
| `accounts_bulk_start_clicked` | Bulk start agent completed | `count`, `ok`, `duration_ms` |
| `accounts_bulk_stop_clicked` | Bulk close & save completed | `count`, `ok`, `duration_ms` |
| `accounts_bulk_tag_opened` | Bulk tag modal opened | `count` |
| `accounts_bulk_tag_submitted` | Bulk tag modal form submitted | `count`, `tag_len` |
| `accounts_bulk_tagged` | Bulk tag API calls finished | `count`, `ok`, `duration_ms` |
| `accounts_bulk_delete_clicked` | Bulk delete clicked | `count` |
| `accounts_bulk_deleted` | Bulk delete confirmed and finished | `count`, `ok`, `duration_ms` |
| `account_rename_started` | Inline rename pencil clicked | `profile_id` |
| `account_renamed` | Inline rename submitted | `profile_id`, `ok`, `name_len` |
| `account_rename_cancelled` | Inline rename cancelled | `profile_id` |
| `account_tag_clicked` | Tag pill clicked on account row | `profile_id` |
| `account_connect_reddit_clicked` | Connect Reddit / Sign in to Reddit clicked | `profile_id`, `already_open` |
| `account_proxy_dialog_opened` | Proxy pill clicked on account row | `profile_id`, `has_proxy` |
| `account_proxy_dialog_closed` | Proxy modal closed | `profile_id` |
| `account_proxy_saved` | Account proxy saved | `profile_id`, `has_proxy`, `proxy_scheme`, `ok`, `duration_ms` |
| `account_proxy_removed` | Account proxy removed | `profile_id`, `has_proxy`, `ok` |
| `proxy_fields_edited` | Proxy scheme or host presence changed | `has_proxy`, `proxy_scheme` |
| `proxy_url_pasted` | Full proxy URL pasted and parsed | `has_proxy`, `proxy_scheme` |
| `proxy_password_visibility_toggled` | Proxy password eye toggle clicked | `shown` |
| `proxy_test_clicked` | Test proxy clicked | `has_proxy`, `proxy_scheme` |
| `proxy_test_finished` | Proxy test finished | `ok`, `proxy_scheme`, `duration_ms`, `latency_ms`, `has_warning`, `error_kind` |
| `account_open_clicked` | Open browser clicked | `profile_id`, `has_proxy` |
| `account_close_clicked` | Close & save clicked | `profile_id` |
| `account_agent_mode_changed` | Agent mode dropdown changed on row | `profile_id`, `mode` |
| `account_run_clicked` | Start agent clicked on row | `profile_id`, `mode` |
| `account_stop_clicked` | Stop agent clicked on row | `profile_id` |
| `account_controls_clicked` | Agent controls button clicked on row | `profile_id` |
| `account_browser_opened` | Browser open action settled | `profile_id`, `ok`, `duration_ms` |
| `account_browser_closed` | Browser close action settled | `profile_id`, `ok`, `duration_ms` |
| `account_agent_started` | Agent start action settled from row | `profile_id`, `ok`, `duration_ms` |
| `account_agent_stopped` | Agent stop action settled from row | `profile_id`, `ok`, `duration_ms` |
| `account_menu_edit_clicked` | Edit chosen in row menu | `profile_id` |
| `account_menu_share_clicked` | Share chosen in row menu | `profile_id` |
| `account_delete_clicked` | Delete clicked (row menu or edit modal) | `profile_id`, `source` |
| `account_deleted` | Account delete finished | `profile_id`, `ok`, `source` |
| `account_cloud_run_clicked` | Run on a cloud runner clicked | `profile_id` |
| `account_cloud_run_started` | Cloud runner launch finished | `profile_id`, `ok` |
| `account_force_unlock_clicked` | Force unlock clicked | `profile_id` |
| `account_force_unlocked` | Force unlock finished | `profile_id`, `ok` |
| `account_log_details_toggled` | Row raw log Details/Hide details clicked | `profile_id`, `expanded` |
| `agent_drawer_opened` | Agent drawer opened | `profile_id` |
| `agent_drawer_closed` | Agent drawer closed | `profile_id` |
| `drawer_tab_viewed` | Agent drawer tab viewed | `profile_id`, `tab` |
| `agent_stop_clicked` | Stop clicked in drawer header | `profile_id`, `source` |
| `agent_next_cta_clicked` | Next-step callout CTA clicked in drawer | `profile_id`, `target_tab` |
| `agent_last_error_shown` | Last job error shown in drawer | `profile_id`, `job`, `is_no_ai_key` |
| `agent_add_key_cta_clicked` | Add AI key CTA clicked in drawer error | `profile_id` |
| `agent_job_started` | Agent job transitions from idle to running | `profile_id`, `job`, `mode`, `central_on` |
| `agent_job_progress` | Agent job hits scan/lead/dm/error progress milestone | `profile_id`, `job`, `mode`, `scanned_count`, `leads_count`, `dms_count`, `upvotes_count`, `errors_count`, `posts_count` |
| `agent_job_finished` | Agent job finishes successfully | `profile_id`, `job`, `mode`, `ok`, `duration_ms`, `scanned_count`, `leads_count`, `dms_count`, `upvotes_count`, `errors_count`, `posts_count` |
| `agent_job_failed` | Agent job ends with failure | `profile_id`, `job`, `mode`, `ok`, `duration_ms`, `error_kind`, `error_message`, `scanned_count`, `leads_count`, `dms_count`, `upvotes_count`, `errors_count`, `posts_count` |
| `leads_search_changed` | Search changed in People tab (debounced) | `profile_id`, `query_len`, `result_count` |
| `leads_filter_changed` | Status filter changed in People tab | `profile_id`, `filter` |
| `leads_sort_changed` | Sort changed in People tab | `profile_id`, `sort` |
| `lead_write_all_clicked` | Write all queued clicked | `profile_id`, `ok` |
| `lead_approve_all_clicked` | Approve all drafts clicked & confirmed in People tab | `profile_id`, `draft_count`, `ok` |
| `leads_export_csv_clicked` | Export CSV clicked in People tab | `profile_id`, `lead_count` |
| `leads_clear_unsent_clicked` | Clear unsent leads confirmed in People tab | `profile_id`, `unsent_count`, `ok` |
| `lead_profile_link_clicked` | Reddit user link clicked in People tab | `profile_id`, `fit` |
| `lead_message_saved` | Edited lead message saved | `profile_id`, `msg_len`, `ok` |
| `lead_write_clicked` | Write message clicked for one lead | `profile_id`, `status`, `ok` |
| `lead_approved` | Draft approved in People tab | `profile_id`, `account_hash`, `was_edited`, `msg_len`, `fit`, `ok` |
| `lead_send_clicked` | Send now confirmed for one lead | `profile_id`, `account_hash`, `was_edited`, `msg_len`, `fit`, `ok` |
| `lead_replied_marked` | Mark replied clicked for sent lead | `profile_id`, `ok` |
| `lead_skipped` | Skip clicked for lead | `profile_id`, `status`, `ok` |
| `leads_show_more_clicked` | Show more pagination button clicked | `profile_id`, `new_limit`, `total_count` |
| `leads_imported` | Import usernames to queue clicked | `profile_id`, `line_count`, `ok` |
| `run_mode_changed` | Mode selected on Run tab | `profile_id`, `mode` |
| `run_start_clicked` | Start clicked on Run tab | `profile_id`, `mode`, `minutes`, `ok` |
| `scan_no_score_toggled` | Skip AI scoring checkbox toggled | `profile_id`, `no_score` |
| `scan_page_clicked` | Queue everyone on this page clicked | `profile_id`, `no_score`, `ok` |
| `replies_check_clicked` | Check replies clicked | `profile_id`, `ok` |
| `doctor_check_clicked` | Run Reddit check clicked | `profile_id`, `ok` |
| `comment_thread_clicked` | Thread link opened on comment opportunity | `profile_id`, `subreddit` |
| `comment_approved_and_posted` | Comment opportunity approved & posted | `profile_id`, `subreddit`, `was_edited`, `comment_len`, `ok` |
| `comment_skipped` | Comment opportunity skipped | `profile_id`, `subreddit`, `ok` |
| `post_ideas_generate_clicked` | Generate 5 post ideas clicked | `profile_id`, `ok` |
| `post_idea_copied` | Post idea copied | `profile_id`, `subreddit`, `title_len`, `body_len` |
| `post_idea_open_submit_clicked` | Open Reddit submit page clicked | `profile_id`, `subreddit` |
| `post_idea_submitted` | Submit now confirmed for post idea | `profile_id`, `subreddit`, `ok` |
| `post_idea_marked_posted` | "I posted it myself" clicked | `profile_id`, `subreddit`, `ok` |
| `dm_mode_changed` | Who writes messages switched (AI vs template) | `profile_id`, `dm_mode`, `ok` |
| `template_saved` | Message template saved | `profile_id`, `template_len`, `ok` |
| `template_spin_intensity_changed` | AI spin intensity changed | `profile_id`, `intensity` |
| `template_spin_clicked` | Add variations with AI clicked | `profile_id`, `intensity`, `ok`, `variant_count` |
| `template_preview_clicked` | Preview variations clicked | `profile_id`, `ok`, `variant_count` |
| `template_undo_clicked` | Undo AI variations clicked | `profile_id`, `ok` |
| `product_analyze_clicked` | Analyze / Re-analyze product clicked | `profile_id`, `is_reanalyze`, `has_url`, `ok` |
| `discovery_rerun_clicked` | Re-run subreddit discovery clicked | `profile_id`, `ok` |
| `subreddit_added` | Subreddit added manually | `profile_id`, `subreddit_len`, `ok` |
| `subreddit_toggled` | Subreddit enabled/disabled | `profile_id`, `subreddit`, `enabled`, `ok` |
| `subreddit_removed` | Subreddit removed | `profile_id`, `subreddit`, `ok` |
| `ai_key_saved` | DeepSeek API key saved | `ok`, `duration_ms`, `error_kind` |
| `ai_key_removed` | DeepSeek API key removed | `ok` |
| `agent_setting_edited` | Immediate agent setting toggle/select changed | `profile_id`, `setting`, `value` (omitted for `my_username`/`ai_guidance`), `value_len` |
| `agent_settings_saved` | Agent settings saved | `profile_id`, `changed_settings`, `changed_count`, `ok` |
| `agent_settings_discarded` | Unsaved agent settings discarded | `profile_id`, `discarded_count` |
| `agent_warmup_restarted` | Restart warm-up from today clicked | `profile_id`, `ok` |
| `team_memory_backfill_clicked` | Record past DMs & comments clicked | `profile_id`, `ok` |
| `team_setup_pulled` | Pull team setup clicked | `profile_id`, `ok` |
| `team_setup_published` | Publish setup to team confirmed | `profile_id`, `ok` |
| `review_account_filter_changed` | Account filter changed on Review page | `is_all` |
| `review_profile_link_clicked` | Reddit user link clicked on Review page | `profile_id`, `fit` |
| `review_draft_approved` | Draft approved on Review page | `profile_id`, `account_hash`, `was_edited`, `msg_len`, `fit`, `ok` |
| `review_draft_skipped` | Draft skipped on Review page | `profile_id`, `account_hash`, `fit`, `ok` |
| `review_approve_all_clicked` | Approve all clicked on Review page | `draft_count` |
| `review_approve_all_finished` | Approve all batch completed on Review page | `approved_count`, `total_count`, `ok` |
| `review_retry_clicked` | Try again clicked after Review load error | (super properties only) |
| `overview_loaded` | Overview stats loaded | `profiles_count`, `members_count`, `running_count`, `open_invites_count`, `without_key_count` |
| `overview_activity_clicked` | Activity history button clicked on Overview | (super properties only) |
| `activity_category_changed` | Activity category filter selected | `category` |
| `activity_search_changed` | Activity search changed (debounced) | `query_len`, `result_count`, `category` |
| `activity_retry_clicked` | Try again clicked on Activity load error | `category` |
| `team_tab_clicked` | Team page sub-tab clicked | `tab` (`members` \| `runners` \| `logging`) |
| `invite_role_changed` | Invite role selector changed | `role` |
| `invite_created` | Create invite clicked | `role`, `ok`, `error_kind` |
| `member_role_changed` | Member role changed | `target_user_id`, `from_role`, `to_role`, `ok` |
| `member_removed` | Member removed from team | `target_user_id`, `role`, `ok` |
| `team_key_rotate_clicked` | Rotate team key initiated | `has_reason` |
| `team_key_rotated` | Team key rotation finished | `ok`, `rekeyed_count`, `invites_revoked_count` |
| `team_backup_dialog_opened` | Back up team modal opened | (super properties only) |
| `team_backup_downloaded` | Team backup download finished | `ok`, `size_bytes`, `error_kind` |
| `team_restore_dialog_opened` | Restore backup modal opened | (super properties only) |
| `team_backup_restored` | Team backup restore finished | `ok`, `profiles_count`, `file_size_bytes` |
| `runner_added` | Cloud runner added | `ok` |
| `runner_removed` | Cloud runner removed | `ok` |
| `automation_key_visibility_toggled` | Automation API key show/hide clicked | `shown` |
| `settings_dialog_opened` | Settings modal opened | `section` |
| `settings_section_changed` | Settings modal left-nav section changed | `section` |
| `settings_dialog_closed` | Settings modal closed | `section` |
| `profile_name_edit_started` | Display name edit started in Settings | (super properties only) |
| `profile_name_saved` | Display name saved in Settings | `ok`, `name_len`, `error_kind` |
| `profile_name_edit_cancelled` | Display name edit cancelled in Settings | (super properties only) |
| `setting_changed` | Any setting changed (theme, analytics opt, activity log preset/toggle) | `setting`, `value` |
| `activity_log_settings_saved` | Team activity log settings saved | `preset`, `ok`, `error_kind` |
| `activity_log_settings_discarded` | Team activity log changes discarded | `preset` |
| `activity_log_retry_clicked` | Try again clicked on Activity log settings load error | (super properties only) |

### Browser extension

#### Browser extension (`extension_panel`, `extension_bg`, `extension_content`)

Super properties attached to every event: `surface` (`extension_panel` | `extension_bg` | `extension_content`), `extension_version`, `app_version`, `browser` (`chrome` | `firefox`), `install_id`, `in_loft`, `env` (`dev` | `prod`), and `distinct_id` (in store mode).

| event | when | properties |
|---|---|---|
| `background_started` | Background service worker boots | (super properties only) |
| `extension_installed` | Extension installed or updated | `reason`, `previous_version` |
| `extension_action_clicked` | Browser toolbar icon clicked (Firefox toggle) | (super properties only) |
| `context_menu_clicked` | Pigeon context menu item clicked on page | `menu_item_id` |
| `alarm_fired` | Background periodic alarm (`tick`) fires | `alarm_name` |
| `background_message_failed` | Background message handler rejects | `msg_type`, `error_kind`, `error_message` |
| `unhandled_error` | Uncaught error or unhandledrejection in background or side panel | `source`, `error_kind`, `error_message` |
| `storage_error` | `chrome.storage.local` read/write/clear fails | `op`, `storage_key`, `error_kind`, `error_message` |
| `panel_opened` | Side panel mounts | `initial_tab`, `waiting_count` |
| `panel_tab_viewed` | Side panel tab shown (mount or switch) | `tab`, `prev_tab`, `waiting_count` |
| `panel_tab_left` | Side panel tab left, hidden, or unloaded | `tab`, `duration_ms` |
| `panel_ui_clicked` | Autocaptured click on button or link in side panel | `tab`, `tag`, `role`, `label` |
| `dialog_opened` | Confirmation dialog opens in side panel | `dialog_kind`, `danger` |
| `dialog_closed` | Confirmation dialog closes in side panel | `dialog_kind`, `confirmed`, `danger`, `duration_ms` |
| `onboarding_step_viewed` | First-run checklist step becomes active | `step_id`, `step_index`, `done_count` |
| `onboarding_reddit_login_checked` | First-run safety step checks Reddit login | `logged_in` |
| `onboarding_action_clicked` | Action button clicked in first-run checklist | `step_id`, `action` |
| `onboarding_completed` | User clicks "Looks good" to finish first-run setup | `daily_dm_cap`, `has_username` |
| `host_permission_requested` | Runtime host permission requested for product site or scout backend | `scope`, `granted` |
| `product_analysis_started` | User starts product website analysis | `url_host_hash`, `extra_len`, `is_reanalyze` |
| `product_analysis_finished` | Product website analysis finishes or fails | `ok`, `url_host_hash`, `duration_ms`, `personas_count`, `pain_phrases_count`, `buying_signals_count`, `competitors_count`, `subreddit_ideas_count`, `search_queries_count`, `error_kind`, `error_message` |
| `icp_field_edited` | User blurs an edited field in the product/ICP profile | `field`, `value_len`, `item_count` |
| `subreddit_discovery_started` | User starts live subreddit discovery | `ideas_count` |
| `subreddit_discovery_finished` | Subreddit discovery finishes or fails | `ok`, `duration_ms`, `found_count`, `enabled_count`, `disabled_by_rules_count`, `error_kind`, `error_message` |
| `subreddit_added_manual` | User manually adds a subreddit | `subreddit` |
| `subreddit_toggled` | User enables or disables a subreddit | `subreddit`, `enabled`, `rules_risk`, `score` |
| `subreddit_removed` | User removes a subreddit | `subreddit`, `rules_risk`, `score` |
| `dm_mode_changed` | User switches DM mode (`ai` vs `template`) | `dm_mode` |
| `ai_guidance_edited` | User edits AI writer extra guidance | `guidance_len` |
| `template_edited` | User edits DM template body | `body_len`, `variants_count` |
| `spintax_intensity_changed` | User changes spintax variation intensity | `intensity` |
| `spintax_generation_started` | User starts AI spintax generation | `intensity`, `body_len` |
| `spintax_generation_finished` | AI spintax generation finishes or fails | `ok`, `intensity`, `variant_count`, `previews_count`, `duration_ms`, `error_kind`, `error_message` |
| `spintax_preview_clicked` | User previews template spintax variations | `variants_count`, `previews_count` |
| `spintax_undo_clicked` | User undoes AI spintax edit | (super properties only) |
| `setting_changed` | Any setting modified (secret/username/URL values never sent) | `setting`, `value`, `source`, `has_key`, `key_len`, `has_token`, `token_len`, `has_scout_url`, `url_host_hash`, `has_username`, `username_len`, `account_hash` |
| `telemetry_toggled` | User re-enables "Share usage analytics" in Settings | `enabled` |
| `deepseek_key_tested` | User tests DeepSeek API key in UI | `ok`, `status`, `model`, `duration_ms`, `error_kind` |
| `llm_key_tested` | Background `testKey()` request completes | `ok`, `status`, `model`, `duration_ms`, `error_kind` |
| `scout_backend_tested` | User tests scout backend connection | `ok`, `has_server_llm`, `duration_ms`, `error_kind`, `error_message` |
| `dm_ramp_restarted` | User restarts DM ramp from day 1 | (super properties only) |
| `agent_mode_selected` | User selects agent run mode on Home | `mode` |
| `agent_start_clicked` | User clicks Start on Home | `mode`, `has_blocker`, `blocker_id` |
| `agent_start_failed` | Agent failed to start from Home | `mode`, `error_kind`, `error_message` |
| `agent_stop_clicked` | User clicks Stop on Home | `mode`, `phase` |
| `agent_stop_requested` | Stop requested via message (`panel` or `hud_or_esc`) | `trigger` |
| `agent_fix_blocker_clicked` | User clicks Fix on start blocker notice | `blocker_id`, `target_tab` |
| `dm_pause_resumed` | User clicks "Resume now" on DM pause banner | (super properties only) |
| `page_scan_clicked` | User clicks "Queue everyone on this page" | `skip_scoring` |
| `page_scan_finished` | Page scan action finishes in UI | `ok`, `skip_scoring`, `added_count`, `duration_ms`, `error_kind`, `error_message` |
| `replies_check_clicked` | User clicks "Check replies" | (super properties only) |
| `replies_check_finished` | Check replies finishes in UI | `ok`, `replies_count`, `duration_ms`, `error_kind`, `error_message` |
| `agent_session_started` | Background agent loop begins a session | `mode` |
| `agent_session_finished` | Background agent loop finishes or stops | `mode`, `ok`, `stop_reason`, `duration_ms`, `scanned_count`, `leads_count`, `upvotes_count`, `dms_count`, `errors_count`, `comments_drafted_count`, `error_kind`, `error_message` |
| `agent_subreddit_visited` | Agent finishes browsing/reading a subreddit | `subreddit`, `focus`, `posts_read_count`, `threads_opened_count`, `duration_ms` |
| `agent_thread_opened` | Agent opens and reads a Reddit thread | `subreddit`, `is_wander`, `comments_seen_count`, `comments_total_count`, `read_seconds`, `locked`, `archived`, `removed` |
| `agent_leads_scored` | Batch of posts/comments scored for leads | `scanned_count`, `leads_added_count`, `min_fit` |
| `agent_upvote_performed` | Agent upvotes a post or comment | `scope`, `ok`, `already` |
| `agent_comment_considered` | Reader brain finishes evaluating a thread | `subreddit`, `outcome`, `comments_seen_count`, `read_seconds` |
| `agent_dm_drafted` | Agent drafts a DM for a queued lead | `ok`, `dm_mode`, `message_len`, `lead_hash`, `error_kind`, `error_message` |
| `agent_dm_sent` | Agent sends or fails to send a DM | `ok`, `lead_hash`, `code`, `message_len`, `subreddit`, `duration_ms`, `error_kind`, `error_message` |
| `agent_comment_posted` | Agent posts an approved comment opportunity | `ok`, `subreddit`, `draft_len`, `duration_ms`, `error_kind`, `error_message` |
| `agent_replies_checked` | Background scans chat inbox for replies | `ok`, `rooms_count`, `replies_count`, `duration_ms` |
| `agent_page_scanned` | Background scans active Reddit tab for leads | `ok`, `skip_scoring`, `seen_count`, `added_count`, `duration_ms`, `error_kind`, `error_message` |
| `scheduled_tick_triggered` | Alarm triggers scheduled warmup or autopilot session | `kind`, `session_num`, `day` |
| `governor_dm_blocked` | Governor blocks DM send (throttled per kind) | `block_kind`, `cap_count`, `cap_source`, `wait_ms` |
| `governor_paused` | Governor pauses DMs after pushback or failures | `duration_ms`, `pause_kind` |
| `governor_resumed` | Governor pause cleared manually | (super properties only) |
| `llm_call_finished` | DeepSeek API call finishes or fails | `model`, `ok`, `duration_ms`, `is_json`, `thinking`, `attempts_count`, `status`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `error_kind` |
| `scout_think_started` | User starts Scout problem-map thinking | `icp_len` |
| `scout_think_finished` | Scout problem-map thinking finishes | `ok`, `problems_count`, `duration_ms`, `error_kind`, `error_message` |
| `scout_problem_toggled` | User enables/disables a problem in Scout | `problem_id`, `enabled`, `severity` |
| `scout_config_changed` | User updates Scout settings | `setting`, `value` |
| `scout_start_clicked` | User starts Scout run from UI | `where`, `has_map` |
| `scout_start_failed` | Scout failed to start from UI | `error_kind`, `error_message` |
| `scout_stop_clicked` | User clicks Stop on Scout tab | `phase` |
| `scout_stop_requested` | Background receives `scout:stop` | (super properties only) |
| `scout_started` | Background starts Scout pipeline | `where`, `days`, `max_searches`, `max_prospects`, `mine_comments`, `expand`, `write_messages` |
| `scout_resumed` | Background resumes backend Scout job after SW restart | `where` |
| `scout_stage_finished` | Scout pipeline stage completes | `stage`, `duration_ms`, `problems_count`, `excludes_count`, `searches_count`, `candidates_count`, `capped_count`, `pool_count`, `graded_count`, `saved_count`, `good_count`, `maybe_count`, `long_count`, `threads_count`, `queries_count`, `leads_count`, `written_count` |
| `scout_finished` | Scout pipeline finishes, stops, or blocks | `where`, `ok`, `stop_reason`, `duration_ms`, `searches_done`, `searches_total`, `candidates_count`, `read_count`, `good_count`, `maybe_count`, `long_count`, `written_count`, `error_kind`, `error_message` |
| `scout_write_queued_clicked` | User triggers drafting for queued Scout leads | `queued_count` |
| `scout_write_queued_finished` | Drafting for queued Scout leads finishes | `ok`, `written_count`, `duration_ms`, `error_kind`, `error_message` |
| `scout_posts_clicked` | User triggers problem-based post ideas | (super properties only) |
| `scout_posts_finished` | Problem-based post ideas generation finishes | `ok`, `posts_count`, `duration_ms`, `error_kind`, `error_message` |
| `scout_pack_exported` | User exports prospect pack JSON files | `file_count`, `leads_count` |
| `scout_pack_imported` | User imports prospect pack JSON file | `ok`, `imported_count`, `skipped_count`, `error_kind`, `error_message` |
| `review_filter_selected` | User switches filter in Review tab | `filter`, `count` |
| `review_empty_state_viewed` | Empty Review inbox shown | `filter` |
| `lead_filter_changed` | User changes status, sort, or search in Leads | `status`, `sort`, `has_query`, `query_len` |
| `lead_empty_state_viewed` | Empty Leads list shown | `has_filter`, `status` |
| `lead_message_written` | User generates DM for a single lead | `ok`, `dm_mode`, `message_len`, `duration_ms`, `error_kind`, `error_message` |
| `lead_message_edited` | User edits a lead's DM text | `message_len`, `status` |
| `lead_approved` | User approves a lead's DM | `message_len`, `source`, `fit`, `edited`, `lead_hash` |
| `lead_approve_all_clicked` | User clicks "Approve all" drafts | `count`, `confirmed` |
| `lead_send_now_clicked` | User clicks Send now / Approve & send | `confirmed`, `was_draft`, `message_len` |
| `lead_send_now_finished` | Single DM send finishes | `ok`, `duration_ms`, `error_kind`, `error_message` |
| `lead_marked_replied` | User marks a sent lead as replied | `fit` |
| `lead_skipped` | User skips a lead | `prev_status`, `fit`, `lead_hash` |
| `lead_restored` | User restores a skipped lead | `fit` |
| `lead_skip_undone` | User clicks Undo on skip toast | (super properties only) |
| `lead_show_more_clicked` | User clicks "Show 100 more" leads | `limit` |
| `leads_imported_csv` | User imports usernames from list/CSV | `imported_count`, `skipped_count` |
| `leads_exported_csv` | User exports leads to CSV | `leads_count` |
| `leads_cleared` | User clears unsent or all leads | `unsent_only`, `leads_count`, `confirmed` |
| `comments_empty_state_viewed` | Empty comment drafts card shown | (super properties only) |
| `comment_draft_edited` | User edits a comment draft | `draft_len`, `subreddit` |
| `comment_post_clicked` | User clicks "Approve & post" on comment draft | `confirmed`, `draft_len`, `subreddit` |
| `comment_post_finished` | Posting comment draft finishes | `ok`, `subreddit`, `duration_ms`, `error_kind`, `error_message` |
| `comment_draft_skipped` | User skips a comment draft | `subreddit` |
| `post_ideas_generated` | User generates 5 post ideas | `ok`, `ideas_count`, `duration_ms`, `error_kind`, `error_message` |
| `post_idea_copied` | User copies a post idea | `subreddit`, `title_len`, `body_len` |
| `post_idea_submit_opened` | User clicks "Open submit page" on a post idea | `subreddit` |
| `sop_file_extracted` | SOP file parsed (PDF, Office, text, or OCR) | `ok`, `file_ext`, `via`, `file_bytes`, `chars_count`, `page_count`, `ocr_used`, `duration_ms`, `error_kind`, `error_message` |
| `sop_text_pasted` | User adds pasted SOP text | `chars_count` |
| `sop_doc_edited` | User edits extracted SOP doc text | `via`, `chars_count` |
| `sop_doc_removed` | User removes an SOP doc | `via` |
| `warmup_plan_build_started` | User starts compiling warm-up plan from SOP | `docs_count`, `total_chars`, `has_extra` |
| `warmup_plan_build_finished` | Warm-up plan compilation finishes | `ok`, `phases_count`, `subreddits_count`, `manual_steps_count`, `truncated`, `duration_ms`, `error_kind`, `error_message` |
| `warmup_plan_revised` | User revises warm-up plan in plain English | `ok`, `instruction_len`, `duration_ms`, `error_kind`, `error_message` |
| `warmup_plan_edited` | User edits a warm-up plan field or quota | `field`, `value` |
| `warmup_session_start_clicked` | User clicks "Run a warm-up session now" | (super properties only) |
| `warmup_session_start_failed` | Warm-up session failed to start | `error_kind`, `error_message` |
| `warmup_session_started` | Warm-up session begins running | `day`, `phase_name`, `karma_known`, `karma_held` |
| `warmup_session_finished` | Warm-up session finishes or errors | `day`, `phase_name`, `duration_ms`, `browse_done`, `upvote_done`, `comment_done`, `post_done`, `join_done`, `ok`, `error_kind`, `error_message` |
| `warmup_subreddit_joined` | Warm-up runner attempts to join a subreddit | `subreddit`, `ok`, `already` |
| `warmup_item_drafted` | Warm-up runner drafts a comment or post | `kind`, `subreddit`, `approval`, `body_len`, `title_len` |
| `warmup_item_published` | Warm-up comment or post publish finishes | `kind`, `ok`, `subreddit`, `body_len`, `duration_ms`, `error_kind`, `error_message` |
| `warmup_item_edited` | User edits a warm-up comment/post draft | `kind`, `title_len`, `body_len` |
| `warmup_item_post_clicked` | User clicks "Approve & post" on warm-up draft | `kind`, `confirmed`, `subreddit` |
| `warmup_item_post_finished` | Manual warm-up draft post finishes | `kind`, `ok`, `subreddit`, `duration_ms`, `error_kind`, `error_message` |
| `warmup_item_skipped` | User skips a warm-up draft | `kind`, `subreddit` |
| `content_activity_batch` | Periodic (15s) & pagehide batch of Reddit content-script action counts | `clicks_count`, `scrolls_count`, `navigations_count`, `commands_count`, `hovers_count`, `upvotes_count`, `dms_count`, `comments_count`, `posts_count`, `joins_count`, `errors_count`, `aborts_count`, `duration_ms`, `is_bridge` |

### VS Code extension

#### VS Code (`vscode`)

Super properties on every event: `surface` (`"vscode"`), `app_version`, `vscode_version`, `os`, `os_version`, `remote_name`, `ui_kind`, `install_id`, `env`.

| event | when | properties |
|---|---|---|
| `extension_activated` | Extension `activate()` finishes | `duration_ms`, `ok`, `mode`, `model`, `has_remote_url`, `has_remote_token`, `history_count`, `is_telemetry_enabled` |
| `extension_deactivated` | Extension `deactivate()` runs | `active_chat_count`, `running_chat_count`, `open_binding_count` |
| `telemetry_enabled_changed` | VS Code global telemetry setting is turned back on | `is_enabled` |
| `setting_changed` | Any `pigeon.*` setting changes | `setting_name`, `value` (non-secret settings), `is_set` (`posthogKey`, `command`, `claudePath`, `remoteUrl`), `arg_count` (`extraArgs`) |
| `update_banner_shown` | Newer extension version detected on disk | `new_version`, `current_version` |
| `update_banner_action` | User clicks Reload or dismisses update toast | `action` (`reload` / `dismissed`), `new_version` |
| `uri_handled` | `vscode://` URI activates Pigeon | `has_query`, `path_len` |
| `command_executed` | Any `pigeon.*` command is invoked | `command`, plus command-specific fields (`action`, `target`, `has_history`, `history_count`, `picked`, `is_empty`, `was_running`, `is_remote`, `stopped_count`, `duration_ms`, `ok`) |
| `agents_stopped` | `pigeon.stopAgents` finishes detaching local Loft agents | `stopped_count`, `duration_ms`, `ok` |
| `panel_opened` | Sidebar webview view or editor webview panel opens | `surface_kind` (`editor` / `sidebar`), `restored`, `has_restored_chat` (editor) |
| `panel_visibility_changed` | Sidebar view or editor panel visibility/active state changes | `surface_kind`, `is_visible`, `is_active` (editor) |
| `panel_closed` | Sidebar view or editor panel is disposed | `surface_kind`, `duration_ms` |
| `chat_created` | New `Chat` object is created | `chat_id`, `source` |
| `chat_switched` | Webview binding switches from one chat to another | `chat_id`, `surface_kind`, `turn_count`, `is_running`, `source` |
| `chat_session_started` | First message is sent in a chat session | `chat_id`, `mode`, `model`, `is_resumed`, `is_remote` |
| `chat_session_ended` | Chat with >=1 turn is deleted or extension deactivates | `chat_id`, `turn_count`, `duration_ms`, `reason` (`deleted` / `deactivated`) |
| `chat_renamed` | Chat title is edited in the panel header | `chat_id`, `title_len` |
| `chat_deleted` | Chat is removed from history | `chat_id`, `turn_count`, `was_running`, `source` |
| `message_sent` | User sends a turn to Claude | `chat_id`, `turn_index`, `text_len`, `word_count`, `attachment_count`, `file_count`, `folder_count`, `selection_count`, `file_extensions`, `has_web`, `slash_command`, `source`, `mode`, `model`, `is_remote`, `is_resumed` |
| `chat_run_stopped` | Running Claude CLI turn is interrupted | `chat_id`, `elapsed_ms`, `source` (`command` / `button` / `escape` / `slash` / `delete` / `deactivate` / `webview`) |
| `claude_cli_spawned` | `cp.spawn` for `claude` succeeds or throws synchronously | `chat_id`, `ok`, `mode`, `model`, `is_resumed`, `show_thinking`, `permission_mode`, `extra_args_count`, `error_kind` (on failure) |
| `claude_cli_init` | `system/init` event received from Claude CLI stream | `chat_id`, `model`, `pigeon_mcp_status`, `pigeon_tool_count`, `ok` |
| `claude_turn_completed` | Claude CLI process closes at end of turn | `chat_id`, `turn_index`, `exit_code`, `ok`, `duration_ms`, `claude_duration_ms`, `cost_usd`, `output_token_count`, `thinking_token_count`, `tool_call_count`, `pigeon_tool_call_count`, `tool_error_count`, `was_stopped`, `error_kind` |
| `claude_cli_error` | Remote config error, CLI spawn error, nonzero stderr exit, or result error | `chat_id`, `ok` (`false`), `error_kind`, `exit_code` (when applicable), `error_message` (scrubbed, max 200 chars) |
| `tool_call_started` | `tool_use` block arrives in Claude CLI stream | `chat_id`, `tool_name`, `is_pigeon_tool`, `tool_kind`, `badge` (`live` / `dry_run` / `fleet` / `network` / `none`), `is_live`, `is_dry_run` |
| `tool_call_finished` | `tool_result` block arrives in Claude CLI stream | `chat_id`, `tool_name`, `is_pigeon_tool`, `tool_kind`, `badge`, `is_live`, `is_dry_run`, `ok`, `duration_ms`, `error_kind`, `has_image`, `result_block_count` |
| `loft_status_changed` | Initial Fleet poll or change in Loft app/browser/proxy state | `status` (`remote` / `up` / `off`), `is_up`, `is_remote`, `running_browser_count`, `no_proxy_count`, `has_no_proxy_warning`, `error_kind` |
| `mode_changed` | Mode changes between `drafts`, `plan`, `sends` | `from_mode`, `to_mode`, `trigger` (`menu` / `menu_click` / `menu_enter` / `shift_tab` / `slash` / `setting`) |
| `model_changed` | Model selection changes | `from_model`, `to_model`, `trigger` (`menu` / `setting`) |
| `context_picker_completed` | File dialog or QuickPick context dialog completes or cancels | `picker` (`file_dialog` / `quick_pick`), `cancelled`, `picked_count`, `file_count`, `folder_count`, `snippet_count`, `file_extensions` |
| `window_reload_clicked` | User clicks Reload window on stale-webview banner | `source` |
| `ui_empty_state_shown` | Empty hero state renders in webview | (super properties only) |
| `ui_suggestion_clicked` | Starter prompt suggestion clicked in empty state | `suggestion_index` |
| `ui_button_clicked` | Toolbar or header button clicked in webview | `button` (`history` / `new_tab` / `plus` / `slash` / `model` / `mode` / `stop` / `reload_stale`) |
| `ui_stale_banner_shown` | Host/webview version mismatch banner becomes visible | `host_version`, `ui_version` |
| `ui_connection_error_chip_shown` | Header Pigeon MCP error chip becomes visible | `status` |
| `ui_history_opened` | History dropdown opens | `item_count` |
| `ui_history_closed` | History dropdown closes | (super properties only) |
| `ui_history_searched` | History filter input changes (debounced 300ms) | `query_len`, `result_count` |
| `ui_history_item_selected` | User opens a chat from history dropdown | `via` (`click` / `enter`) |
| `ui_history_item_deleted` | User clicks delete on a history row | (super properties only) |
| `ui_chat_title_rename_started` | User clicks title to rename chat | (super properties only) |
| `ui_chat_title_renamed` | Chat title rename finishes | `saved`, `title_len` |
| `ui_mode_menu_opened` | Mode selector popup opens | `current_mode` |
| `ui_mode_menu_closed` | Mode selector popup closes | (super properties only) |
| `ui_mode_selected` | Mode chosen in webview UI | `mode`, `trigger` |
| `ui_model_menu_opened` | Model picker popup opens | `current_model` |
| `ui_model_selected` | Model chosen in model picker popup | `model` |
| `ui_plus_menu_opened` | `+` attachment/web menu opens | `has_web` |
| `ui_plus_menu_selected` | Item chosen in `+` menu | `action` (`files` / `context` / `web`), `web_enabled` (when `web`) |
| `ui_at_picker_opened` | `@` context picker becomes visible | `query_len`, `result_count` |
| `ui_at_picker_closed` | `@` context picker closes without picking | `reason` (`empty` / `cleared` / `escape` / `blur` / `sent` / `dismissed`) |
| `ui_at_picker_picked` | Item picked from `@` context picker | `kind` (`web` / `selection` / `file` / `folder`), `query_len`, `result_count` |
| `ui_attachment_removed` | Attachment chip removed from composer | `kind` (`file` / `folder` / `snippet`) |
| `ui_slash_menu_opened` | `/` slash command menu becomes visible | `trigger` (`button` / `typing`) |
| `ui_slash_command_executed` | Slash command invoked from menu or submit | `command`, `kind` (`action` / `prompt`), `trigger` (`menu_click` / `menu_key` / `submit`) |
| `ui_options_shown` | `<options>` decision card rendered | `option_count` |
| `ui_options_other_opened` | "Something else" custom input opened on options card | (super properties only) |
| `ui_option_selected` | Option chosen on decision card | `option_index`, `is_other`, `via` (`click` / `number_key` / `enter`) |
| `ui_scroll_detached` | User scrolls up and detaches auto-scroll | `trigger` (`wheel` / `scroll`) |
| `ui_scroll_to_bottom` | User scrolls back to bottom and re-attaches auto-scroll | `trigger` (`scroll`) |
| `ui_card_toggled` | User expands or collapses a tool card, activity group, or thinking block | `card_kind` (`tool` / `activity_group` / `thought`), `is_open`, `tool_name` (tool), `badge` (tool) |
