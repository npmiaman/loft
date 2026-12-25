# Privacy: what Pigeon sends about how you use it

Pigeon records how the app is used, so we can see what works, what breaks and where people get stuck. This page says what is
sent, what never is, and how to turn it off. The full technical list of events is in [ANALYTICS.md](ANALYTICS.md).

## Where it goes

Usage data goes to [PostHog](https://posthog.com) (US cloud, `us.i.posthog.com`), which stores it for us. It is sent straight from
your computer, never through your account proxies. Your profiles, cookies, fingerprints and proxies stay end-to-end encrypted as
before: analytics doesn't change that.

## What is sent

- **What you do in the app:** screens and tabs you open, buttons you click, settings you change (the setting's name, and its value
  only when it is short, such as on/off or a number), and CLI commands and MCP tools you run (their names and the names of
  the options used, never the values).
- **What the app does:** jobs started and finished, how long they took, how many items they handled, and errors (their kind and a
  shortened, cleaned message).
- **Session recordings** of the dashboard, so we can see where people get stuck. Every typed field is hidden in them. Recording only
  starts after you have seen the notice the dashboard shows on first use. The browser extension and Reddit pages are never recorded.
- **Who you are, once you sign in:** your account email and name, your role, and your team's id and name. Before you sign in,
  events carry only a random id made for this install.
- **Your setup:** app version, operating system, and which part of Pigeon sent the event (desktop app, dashboard, extension, VS Code).

## What is never sent

- message, comment, DM, post or prompt text, and anything the AI writes
- proxy addresses or credentials, cookies, browser fingerprints, API keys, passwords and invite codes
- Reddit usernames (yours or anyone else's): where an event needs to tell accounts apart, it carries a salted one-way hash
- the content of Reddit pages

Every event is filtered on your computer before it leaves, and again in the desktop app, to drop anything that looks like the above.

## Turning it off

Any one of these stops it:

- **Dashboard:** Settings, under Privacy, turn off **Share usage analytics** (or choose **Turn off** on the first-run notice).
- **Environment variable:** `PIGEON_TELEMETRY=0`, for the desktop app, CLI, team server and runners.
- **VS Code:** turn off VS Code's own telemetry setting (`telemetry.telemetryLevel`).
- **Building it yourself:** set `POSTHOG_KEY` (or `WXT_POSTHOG_KEY` for the extension) to an empty string.

When it is off, nothing is sent and no connection to PostHog is made.

## Deleting your data

To have the usage data tied to your account deleted, email [support contact] with the email address you sign in with.
