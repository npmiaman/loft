"""Playbooks: every kind of job Claude can be asked to do with Loft and Pigeon, written as the exact tool calls that do it.

Claude reads them through two MCP tools (`playbooks()` lists them, `playbook(name)` returns one) and follows the one that matches
the request. They are plain data so `tests/test_playbooks.py` can check every step against the live tool schemas, the agent's real
operation names and the real settings: a playbook that names a tool or argument that no longer exists fails the build.

WHO DOES WHAT: our side only FINDS (browses Reddit, reads, grades fit, queues leads and threads) and does the mechanical typing and
clicking. Claude WRITES every DM, comment, post and reply, and reads what people write back.

Conventions: `<id>` is a profile name or id from `profiles` (e.g. "Leap1" or 5), `<user>` a Reddit username, `<opp>` a comment id, `<idea>` a post idea id.
A step with `"human": true` is something only the person can do. Claude stops and asks, it never works around it."""
from __future__ import annotations

from typing import Any


def S(tool: str, why: str, **args: Any) -> dict:
    return {"tool": tool, "args": args, "why": why}


def AO(op: str, why: str, **args: Any) -> dict:  # agent_op shorthand
    return S("agent_op", why, id="<id>", op=op, **({"args": args} if args else {}))


def AJ(kind: str, why: str, **args: Any) -> dict:  # agent_job shorthand
    return S("agent_job", why, id="<id>", kind=kind, **({"args": args} if args else {}))


CONVERSATION_GUIDE = [
    "Before writing a word, read the WHOLE conversation top to bottom, then say to yourself: (1) where it stands (curious / asking a question / "
    "raising an objection / interested / not interested / went quiet), (2) what they asked that we haven't answered, (3) what we already said or promised, "
    "(4) what the single next step is.",
    "Answer their actual question first, in their terms. Don't repeat what we already said. Don't introduce new claims we haven't made before.",
    "Move it forward by ONE step: a useful answer, one clear question back, or (only if they asked or clearly want it) the link or a call. Never several at once.",
    "Match their length and tone. Short question, short answer. No pressure, no urgency tricks, no 'just following up' filler.",
    "If they're not interested, thank them in one line and stop; mark them skipped. Silence after our reply is normal: don't chase more than once.",
    "Public replies are read by everyone in the thread: keep them useful to a stranger, and never put private details in them.",
    "Going from a public exchange to a DM is fine when it helps them, and the DM should say why you're writing (what they said, where), not read like a cold pitch.",
]

WAIT = S("agent_wait", "Block until the job finishes (repeat while state is still 'running'). The result is in `last`; an error is in `error`.", id="<id>", seconds=60)
HUMAN = lambda why: {"tool": None, "human": True, "why": why, "args": {}}

PLAYBOOKS: dict[str, dict] = {
    "onboard_account": {
        "title": "Add a new Reddit account and get it ready to work",
        "when": "The user wants another account, or a fresh start on a new one.",
        "steps": [
            S("extension_status", "Profiles can't be created until the Pigeon extension is installed."),
            S("extension_install", "Only if `installed` was false. Safe to repeat."),
            S("profile_create", "One profile per account, each with its OWN proxy (accounts sharing an IP get linked).", name="Reddit 3", proxy="http://user:pass@host:port", proxy_name="resi-3", tags=["reddit"]),
            S("proxy_set", "If it was created without one: the person can paste the account's proxy right here. Tested before it's saved; never repeat the password.", id="<id>", proxy="http://user:pass@host:port", proxy_name="resi-3"),
            S("profile_start", "Opens it in Camoufox with the agent attached. Headed is safer on real Reddit.", id="<id>", headless=False),
            S("agent_status", "Poll until it answers (the browser takes a few seconds). A 'not running' error just means keep waiting.", id="<id>"),
            HUMAN("Sign in to Reddit in the browser window with the account's username and password. Never ask for or type the password yourself. "
                  "Google/Apple sign-in is blocked, since Loft only opens Reddit."),
            AJ("doctor", "Checks Reddit's page markup still matches the agent's selectors. Do this on every new account before sending anything."),
            WAIT,
            AO("status", "Confirms the account, the cap and the active hours."),
        ],
        "stop_if": ["doctor reports failed checks: tell the user which, and don't run the agent until fixed.",
                    "profile_create says 412: run extension_install, then retry once."],
        "done_when": "doctor passes and the user has signed in.",
    },
    "set_up_product": {
        "title": "Teach an account what we sell and who to look for",
        "when": "First run on an account, or the product/ICP changed.",
        "steps": [
            AO("product_set", "Write the product yourself. If the user gave a website, read it with your own web tool first; otherwise ask for two sentences on what it does and who it is for. Fields: name, summary, offer, icp; list fields (personas, painPhrases, buyingSignals, competitors, subredditIdeas, searchQueries) take a list or 'a|b|c'. Use only what the site or user said.", fields={"name": "Acme", "summary": "one sentence", "offer": "what they get", "icp": "Seed-stage SaaS founders doing their own outreach", "painPhrases": ["can't find customers", "no one replies to my emails"]}),
            S("playbook", "Pick the subreddits yourself: follow research_a_community on candidates (rules on promotion and DMs matter most).", name="research_a_community"),
            AO("subs_edit", "Enable the ones that fit; leave out any that ban promotion or DMs.", add=["r/saas", "r/startups"], disable=["r/example"]),
            AO("product_show", "Read it back and check it matches what the user sells."),
            AO("team_publish", "Share this setup so every other account adopts it (owners/admins only). Other accounts then run team_pull."),
        ],
        "stop_if": ["You can't tell what the product does: ask the user. Never invent features, pricing or customers."],
        "done_when": "product_show matches what the user sells and at least a few subreddits are enabled.",
    },
    "warm_up_account": {
        "title": "Bring a young account up gently before it sends any DMs",
        "when": "The account is new, or has been idle for weeks.",
        "steps": [
            AO("status", "Shows the warm-up ramp: today's DM cap grows day by day (5, 8, 12, 18, ...). Leave warm-up ON."),
            AJ("run", "'find' browses, reads a couple of posts and upvotes like a person; it queues and contacts nobody (finding is yours). Run it daily for the first week.", mode="find", minutes=20),
            WAIT,
            S("opportunities", "Comment drafts on posts worth answering. Helpful public comments build karma before DMs.", id="<id>"),
            S("opportunity_edit", "Make each comment genuinely useful. No pitch, no link.", id="<id>", opp_id="<opp>", draft="..."),
            S("post_comment", "At most a couple a day. Only for comments you would be glad to have under your name.", id="<id>", opp_id="<opp>"),
        ],
        "stop_if": ["Reddit shows a rate-limit or 'you're doing that too much' banner: stop for the day (agent_stop).",
                    "Do not raise the daily cap or turn off warm-up: those are refused unless the server has --allow-governor."],
        "done_when": "About a week of daily runs with no errors, then move to find_leads and send_dms.",
    },
    "find_leads": {
        "title": "Find people who have the problem we solve (you do the finding)",
        "when": "The user wants more leads, or a specific thread, subreddit or list looked at.",
        "steps": [
            AO("product_show", "What we sell and for whom: who has this problem, in what words. Read it before searching."),
            S("shared_limits", "How much outreach is left today. Don't over-find: queue about what can be sent."),
            S("browse_reddit_feed", "Candidate posts in a subreddit where the problem shows up. Read-only.", subreddit="saas", sort="new", max_posts=10),
            S("read_reddit_thread", "READ the thread before anyone goes on the list: what they wrote, what was already answered, who is asking vs. who is selling.", url="https://www.reddit.com/r/saas/comments/abc123/", dwell_seconds=12),
            AJ("scan", "OR, for threads you already picked: queue the people on a Reddit page into the account without scoring (you grade them next).", url="https://www.reddit.com/r/saas/comments/abc123/", no_score=True),
            S("leads_add", "Queue each person you judged a real fit, with the evidence: their own words (snippet), why they fit (reason), your grade (fit 0-100), and the concrete things they wrote (specifics). Skips anyone already known, contacted, on the team's list or one of our accounts.", id="<id>", leads=[{"username": "someuser", "post_url": "https://www.reddit.com/r/saas/comments/abc123/", "post_title": "...", "subreddit": "saas", "snippet": "what they actually wrote", "reason": "why they match", "fit": 80, "specifics": ["a concrete detail"]}]),
            S("leads", "Review the queue: for anything the scan queued, read snippet and reason yourself and lead_skip the ones that aren't real fits.", id="<id>", status="queued"),
            AO("leads_import", "OR: queue a plain list of usernames you already have, one per line.", text="someuser\notheruser"),
        ],
        "stop_if": ["You can't point to something THEY wrote that shows the problem: don't queue them.",
                    "Don't queue more people than shared_limits says can be sent today plus a small buffer.",
                    "Someone selling a competing product, a moderator, a bot, or an obvious throwaway: skip."],
        "done_when": "There are queued leads, each with evidence. Continue with write_dms.",
    },
    "research_a_community": {
        "title": "Read a subreddit or thread yourself before deciding anything",
        "when": "The user asks 'what is r/x like', 'is this thread worth it', or you need context before finding or writing.",
        "steps": [
            S("browse_reddit_feed", "Candidate posts in a subreddit, read-only (opens the standalone profile).", subreddit="saas", sort="new", max_posts=10),
            S("read_reddit_thread", "One thread's text and top comments, with a natural reading pause.", url="https://www.reddit.com/r/saas/comments/abc123/", dwell_seconds=12),
            AO("opps_list", "Comment targets already queued for threads like this."),
        ],
        "stop_if": ["Only reddit.com URLs work. Anything else is refused."],
        "done_when": "You can say what the community wants, what the rules allow, and whether the product fits.",
    },
    "write_dms": {
        "title": "Write the DMs yourself, one per lead, then approve them",
        "when": "There are queued leads (found, nothing written yet), or drafts to improve.",
        "steps": [
            AO("product_show", "What we sell and for whom. Read it before writing anything."),
            S("leads", "The queue. Each lead has post_title, snippet (their own words), reason (why they matched), fit, and `problem` and `specifics` (concrete things they wrote: names, numbers, places, if you recorded them).", id="<id>", status="queued"),
            S("read_reddit_thread", "OPTIONAL for a high-fit lead: read the whole thread so you know what was already answered.", url="https://www.reddit.com/r/saas/comments/abc123/"),
            S("lead_edit", "Write the DM. Refer to THEIR words, one clear thing, honest about who we are, short, no link in a first message. This moves it queued -> draft.", id="<id>", username="<user>", message="..."),
            S("lead_skip", "Reject a lead that is not a real fit, hostile, already served, or that you cannot write something honest and specific for.", id="<id>", username="<user>"),
            S("lead_approve", "Approve your own draft once you would sign it. Only approved leads can be sent.", id="<id>", username="<user>"),
        ],
        "stop_if": ["You can't say in one sentence why THIS person would want to hear from us: skip them.",
                    "Never invent facts about the product, pricing, customers or results. Use only what product_show says.",
                    "Never reuse the same wording for two people: each must read as written for that person."],
        "done_when": "No queued or draft leads remain: each is approved or skipped.",
    },
    "review_and_approve": {
        "title": "Be the supervisor: approve only what you would sign",
        "when": "There are draft DMs or comments waiting (yours, or from earlier).",
        "steps": [
            S("review_queue", "Every draft DM (best fit first) and pending comment across all running profiles, tagged with the profile."),
            S("lead_edit", "Rewrite a weak draft.", id="<id>", username="<user>", message="..."),
            S("lead_skip", "Reject one that can't be rescued. They are never messaged.", id="<id>", username="<user>"),
            S("lead_approve", "Approve a draft for sending (optionally replacing the text).", id="<id>", username="<user>"),
        ],
        "stop_if": ["A draft sounds templated or pushy and you can't fix it in one edit: skip it.",
                    "A draft mentions anything not in the lead's own post, or invents facts about us: edit or skip."],
        "done_when": "review_queue shows no draft_dms you are unsure about.",
    },
    "send_dms": {
        "title": "Send the approved DMs, within the account's limits",
        "when": "Approved leads exist and the user wants them sent.",
        "steps": [
            S("shared_limits", "The team's pool is shared by every account: if `left` for dm is 0 (or smaller than the batch) the server refuses the rest. Plan the batch to fit."),
            S("fleet", "Check each account first: DMs today vs cap, any error, and that it isn't paused."),
            S("leads", "Confirm there are 'ready' (approved) leads on the account.", id="<id>", status="ready"),
            S("agent_run", "Send approved DMs with human pacing until the cap, hours or time run out.", id="<id>", mode="dm", minutes=30),
            S("send_lead", "OR: send one specific approved lead right now (still counts against the cap).", id="<id>", username="<user>"),
            WAIT,
            S("leads", "Check outcomes: 'sent' worked; 'failed' has an `error`.", id="<id>", status="failed"),
        ],
        "stop_if": ["status shows paused_until in the future or the cap is reached: stop, do not retry.",
                    "Two or more failed sends in a row: agent_stop, run doctor, tell the user.",
                    "A DM failure is never auto-retried after a lost page. Check the lead's status before sending again, or it may go twice."],
        "done_when": "No 'ready' leads remain, or the cap/hours stopped the run.",
    },
    "comment_campaign": {
        "title": "Write and post public comments where they help",
        "when": "The user wants visibility, karma, or to answer threads rather than DM.",
        "steps": [
            S("communities", "If the client has subreddit playbooks: which subs to work (tier A first), where the product may be named, and what it must never claim.", client="titru"),
            S("community_status", "For THIS account, today: each sub's mode (off / normal / promo), comments and posts left, whether its window is open now, and why promo isn't allowed yet. Write only for subs with room left; in a 'normal' sub never name the brand. If it has a plan, plan.due lists this week's planned comments: post those first, word for word, with opportunity_add on their thread (find it by title if there's no url; skip dead threads), then fill plan.fresh_plain_this_week with your own plain comments.", id="<id>"),
            S("opportunities", "Threads the agent found. `draft` is EMPTY: you write it. `snippet` is what the post says.", id="<id>"),
            S("community", "Before writing for a sub, read its playbook: product rule, requirements, the comment mix to aim for, best time, its rules quoted.", client="titru", subreddit="IndianHaircare"),
            S("read_reddit_thread", "Read the whole thread (and the top comments) before commenting, so you add something new.", url="https://www.reddit.com/r/saas/comments/abc123/"),
            S("opportunity_edit", "Write the comment for a thread the agent found. It must be useful on its own; mention the product only if it truly answers the question.", id="<id>", opp_id="<opp>", draft="..."),
            S("opportunity_add", "OR comment on a thread YOU picked (e.g. from browse_reddit_feed).", id="<id>", url="https://www.reddit.com/r/saas/comments/abc123/x/", draft="...", subreddit="saas"),
            S("community_check", "Check each draft against the sub's playbook. Fix every `problem` (the agent refuses to post one that has any): naming the product where it isn't allowed, no disclosure, a claim, a link.", client="titru", subreddit="IndianHaircare", text="...", kind="comment"),
            S("opportunity_skip", "Drop threads that are old, off-topic, or where promotion would break the sub's rules.", id="<id>", opp_id="<opp>"),
            S("post_comment", "Post one written comment through the agent.", id="<id>", opp_id="<opp>"),
            S("opportunities", "Verify: the comment's status is now 'posted'.", id="<id>"),
        ],
        "stop_if": ["Never post two comments with the same text, or the same link in several subreddits.",
                    "Read the subreddit's tone first: match it. No pitch in a thread where nobody asked for a solution.",
                    "Where the client has playbooks, the sub's `mention` rule decides if the product may be named at all; most comments never name it.",
                    "mode 'off': don't write for that sub at all. mode 'normal': plain helpful comments and posts, no brand, no link, even if the thread asks. "
                    "mode 'promo': the brand may be named where the sub's mention rule allows, with the disclosure. The mode is decided per sub, per account, per day: re-check it, don't remember it.",
                    "A draft the agent refuses comes back with `rejected` (your text and why). If the reason is the brand or a rule, rewrite it; if it's a cap or the posting window, leave it, it goes later on its own."],
        "done_when": "Every pending comment is posted or skipped.",
    },
    "client_playbook": {
        "title": "Set up a new client's subreddits: where, how much, when, and when promotion is allowed",
        "when": "A new client (or new subs for one): the user says 'pick subreddits for X', 'set up the strategy for X', or communities() has no playbook for them.",
        "steps": [
            S("communities", "See which clients already have playbooks and the shape one takes (the new_client hint).", client=""),
            S("community_research", "Read each candidate sub as it is now: subscribers, every rule in full, 100 recent posts timed in the client's timezone, recent titles. Up to 15 subs, slow and read-only.", id="<id>", subreddits=["IndianHaircare", "SkincareAddictionIndia"], tz="Asia/Kolkata"),
            WAIT,
            S("read_reddit_thread", "Read a few top threads in the subs that look right, to learn the tone and what gets removed.", url="https://www.reddit.com/r/saas/comments/abc123/"),
            S("community_save", "Write the playbook: per sub tier (A/B/C, X = don't touch), mention and post rules from THEIR rules, comment types, never-list, an example. limits, schedule and promo default from tier and timing; set them only where you have a reason. It is refused if anything is missing or an example breaks the sub's own rule.",
              playbook={"client": "acme", "title": "Acme", "product": "Acme", "disclosure": "(I work on Acme)", "claims_note": "No medical claims.",
                        "ground_rules": ["Help first."], "subreddits": {"saas": {"tier": "B", "fit": "...", "mention": "if_asked", "mention_rule": "...",
                        "post": "help_only", "post_rule": "...", "links_ok": False, "requirements": [], "comment_types": ["answer"], "never": ["..."]}}}),
            S("community_set", "Adjust one sub later: a tighter cap, quiet hours, promo days, or approved=true once mods say yes.", client="acme", subreddit="saas", fields={"limits": {"comments_per_day": 1}}),
            S("community_status", "Check what it means for an account today: which subs are off, normal or promo, and why.", id="<id>"),
        ],
        "stop_if": ["Never invent rules, timing or subscriber counts: use what community_research returned. If timing says too little data, leave the schedule at its defaults.",
                    "A sub whose rules ban self-promotion is mention 'never' (normal only, forever) or tier X. When unsure, ask the user, or use mod_approval.",
                    "Promo is never a default: it needs campaign day, karma, a warmup of plain comments, the 1-in-N ratio and the weekly cap. Don't loosen those without the user saying so."],
        "done_when": "community_save returned the overview and community_status shows every sub with a mode.",
    },
    "handle_replies": {
        "title": "Read how each conversation has gone, then take it forward",
        "when": "Daily, and whenever the user asks 'did anyone reply', 'answer the replies', or about anyone who engaged in any form.",
        "steps": [
            AJ("replies", "Finds everyone who engaged: replies to our DMs, replies to our comments and posts, mentions, and people who wrote to us first. It reads each new DM conversation in full."),
            WAIT,
            S("review_queue", "Who is waiting: people_waiting_for_an_answer (DMs) and unanswered_engagement (public replies)."),
            S("leads", "DM conversations. `conversation.pm` and `conversation.chat` are the WHOLE exchange, oldest first, each line who='us'|'them'; `conversation.transcript` is the plain text if the lines look off.", id="<id>", status="replied"),
            S("read_conversation", "If a DM has no `conversation` yet, or you suspect it's stale, read it again before answering.", id="<id>", username="<user>"),
            S("engagements", "Public replies. `context.chain` is the exact exchange (mine=true is us), `context.post` is what it's about, `context.replies` is what's been said since.", id="<id>", status="new"),
            S("reply_dm", "Answer a DM. Write it from the whole conversation, not just their last line.", id="<id>", username="<user>", text="..."),
            S("reply_engagement", "Answer a public reply under their own comment.", id="<id>", engagement_id="<engagement>", text="..."),
            S("dm_engager", "OR take it private: DM someone who engaged with us in public. Only when a private message helps them (they asked for details, or the thread is the wrong place). It's a new DM: draft -> lead_approve -> send_lead, and it counts against the daily cap.", id="<id>", engagement_id="<engagement>", message="..."),
            S("engagement_skip", "Not worth answering (spam, hostile, nothing to add).", id="<id>", engagement_id="<engagement>"),
            AO("lead_skip", "They said no or asked not to be contacted: don't answer, mark them skipped. They're never messaged again.", username="<user>"),
        ],
        "guide": CONVERSATION_GUIDE,
        "stop_if": ["Hand to the user, don't answer, when: they ask for pricing or a contract, a call, legal/medical/financial claims, they are angry, "
                    "they report a bug or a bad experience, or you'd have to promise something. Show them the conversation.",
                    "If you can't see the whole conversation (conversation is empty, chat_ok is false and pm is empty), say so and ask the user before answering.",
                    "A reply moves a DM lead back to 'sent' (we spoke last). Run agent_job replies again later to catch their next message."],
        "done_when": "Every conversation has been answered, skipped, or handed to the user.",
    },
    "publish_a_post": {
        "title": "Write and publish an original post",
        "when": "The user wants a new post in a subreddit rather than replying to others.",
        "steps": [
            AO("product_show", "What we sell, and who for."),
            S("browse_reddit_feed", "See what the subreddit actually likes right now.", subreddit="saas", sort="top", max_posts=10),
            AO("subs_edit", "Check the subreddit isn't one that bans promotion (rules_risk 'high' is refused by submit_post)."),
            S("idea_add", "Save the post you wrote: a title that gives value, a body that earns the click. No pitch.", id="<id>", subreddit="saas", title="...", body="...", angle="what it is for"),
            S("submit_post", "Publish it (counts against posts_per_day).", id="<id>", idea_id="<idea>"),
            WAIT,
            AO("posts_list", "Confirm it went live and get the URL."),
        ],
        "stop_if": ["Don't post the same idea to more than one subreddit.", "posts_per_day is a governor limit and can't be changed from here.",
                    "Give value first. A post that is only an ad will be removed and can get the account banned."],
        "done_when": "posts_list shows the URL.",
    },
    "multi_account_campaign": {
        "title": "Run the whole campaign across several accounts",
        "when": "The user says 'run the campaign', 'work all accounts', or has more than one account.",
        "steps": [
            S("profiles", "Which accounts exist, and which are running (`live`)."),
            S("profiles_start", "Start the accounts you need together: staggered, then it waits until each answers. Each must have its OWN proxy: the result warns about shared or missing ones. At most PIGEON_MAX_LIVE_PROFILES run at a time.", ids=["<id1>", "<id2>", "<id3>"], headless=False),
            AO("team_pull", "Give a new account the team's shared product, subreddits and template instead of redoing setup (repeat per account)."),
            S("fleet_dispatch", "Different jobs on different accounts in one call, e.g. find on two, collect replies on the third. A busy or missing one is reported, it doesn't stop the others.", tasks=[{"id": "<id1>", "kind": "run", "args": {"mode": "find", "minutes": 30}}, {"id": "<id2>", "kind": "run", "args": {"mode": "find", "minutes": 30}}, {"id": "<id3>", "kind": "replies"}]),
            S("fleet_wait", "Wait until they are all idle. Repeat while `still_running` is not empty.", seconds=90),
            S("shared_limits", "One pool of DMs, comments and posts for ALL these accounts together: split what is left between them, don't plan per account."),
            S("fleet", "State, DMs vs cap, errors, proxy per account. A `warning` means shared proxy or no proxy: tell the user."),
            S("review_queue", "Everything waiting across accounts: queued leads to write (write_dms), drafts to approve, replies to answer (handle_replies)."),
            S("fleet_run", "Send approved DMs on every account, each within its own cap.", ids=["<id1>", "<id2>"], mode="dm", minutes=30),
            S("fleet_wait", "Wait for the sends to finish.", seconds=90),
            S("fleet", "Final check, then report with the `report` playbook."),
            S("profiles_stop", "When the user is done for the day: close and sync them all.", ids=["<id1>", "<id2>", "<id3>"]),
        ],
        "stop_if": ["Any account shows an error or a pause: stop that account (agent_stop), keep the others going, tell the user.",
                    "Two accounts share a proxy (a fleet `warning`): stop sending from both until the user gives them separate proxies.",
                    "Reddit suspends or shadow-limits an account: stop the whole campaign and report. Do not try to work around it."],
        "done_when": "Every account has finished its run and review_queue is empty.",
    },
    "daily_routine": {
        "title": "A normal working day for the campaign",
        "when": "The user says 'do today's outreach' or schedules a daily run.",
        "steps": [
            S("fleet", "Start of day: who's running, who's paused, any errors."),
            S("shared_limits", "How much of today's shared DM / comment / post pool is left."),
            AJ("replies", "Collect overnight answers first (per account), then read and answer them (handle_replies)."),
            S("browse_reddit_feed", "Find new leads yourself: read feeds and threads, then queue each fit person on the account that suits them with leads_add (split sensibly across accounts, one subreddit per account).", subreddit="saas", sort="new", max_posts=10),
            S("review_queue", "Write DMs for queued leads (write_dms), then review (review_and_approve)."),
            S("fleet_run", "Send what's approved, inside the caps and active hours.", ids=["<id1>", "<id2>"], mode="dm", minutes=30),
            S("fleet", "End of day snapshot, then summarise with the `report` playbook."),
        ],
        "stop_if": ["Outside active hours the agent waits or refuses: that is correct, don't force it."],
        "done_when": "Replies are collected, approved DMs are sent or capped out, and the user has the report.",
    },
    "report": {
        "title": "Tell the user how the campaign is going",
        "when": "The user asks for status, results, or a summary.",
        "steps": [
            S("fleet", "Per account: state, DMs today vs cap, lead counts, errors."),
            S("agent_status", "Detail for one account: stats (scanned, leads, upvotes, dms, errors), recent log.", id="<id>"),
            AO("leads_list", "All leads and their status; count sent vs replied for the reply rate."),
            AO("posts_list", "Posts the agent has published."),
            AO("leads_export", "A CSV of leads if the user wants a file."),
        ],
        "stop_if": ["Report only what these calls returned. If a number isn't there, say you don't have it."],
        "done_when": "You have given: leads found, DMs sent, replies, replies per DM sent, errors, and what to do next.",
    },
    "health_check_and_incidents": {
        "title": "Something looks wrong: diagnose before doing anything else",
        "when": "A job errored, an account is paused, sends are failing, or Reddit looks different.",
        "steps": [
            S("fleet", "Find the account and read its `error` and `last`."),
            S("agent_status", "The recent log lines usually say why.", id="<id>"),
            S("agent_stop", "Stop whatever is in flight on that account.", id="<id>"),
            AJ("doctor", "Re-check selectors. Failing checks mean Reddit changed its page and the agent needs a fix."),
            WAIT,
        ],
        "stop_if": ["A suspension, shadow-limit, 'unusual activity' or captcha: stop that account and tell the user. Never retry, rotate IPs, or keep sending.",
                    "doctor failures: report which checks failed and stop sending on every account until fixed."],
        "done_when": "The cause is known and the user has decided what to do. You never resume sending on your own after an incident.",
    },
    "wind_down": {
        "title": "Stop, clean up, close",
        "when": "The user wants to pause, finish, or close accounts.",
        "steps": [
            S("agent_stop", "Stop any running job.", id="<id>"),
            AO("leads_clear", "Optionally clear leads that were never sent. Everyone already contacted stays remembered, so nobody is messaged twice.", unsent=True),
            S("profile_stop", "Close the browser and sync the profile.", id="<id>"),
            S("profile_delete", "ONLY if the person wants this account's browser gone for good (an old or test profile): removes it from the team and wipes its session (cookies, Reddit login, history, leads). Ask them first, then pass the profile's exact name.", id="<id>", confirm="<exact profile name>"),
        ],
        "stop_if": ["Don't clear sent leads: use unsent=True.", "Never delete a profile the person hasn't named for deletion."],
        "done_when": "profile_stop returned ok (and profile_delete, if they asked for it).",
    },
}


def catalog() -> list[dict]:
    return [{"name": k, "title": v["title"], "when": v["when"]} for k, v in PLAYBOOKS.items()]


def get(name: str) -> dict:
    if name not in PLAYBOOKS:
        raise KeyError(f"no playbook {name!r}; choices: {', '.join(PLAYBOOKS)}")
    return {"name": name, **PLAYBOOKS[name], "rules": RULES}


RULES = [
    "Our side only finds. YOU write every DM, comment, post and reply, and you read what people write back.",
    "Write like a person: refer to THEIR words, one clear thing, honest about who we are, short, no link in a first DM, no template feel.",
    "Loft only opens Reddit. Never try to open anything else.",
    "Only approve what you would sign. When unsure, skip.",
    "One job per session at a time: if it says 'already running', agent_wait, don't retry.",
    "The daily cap, active hours, pacing and warm-up are not yours to change. Report when they block you.",
    "Check `proxied` (in fleet, and agent_status.network) before anything that contacts people. proxied=false means that account is on the person's own IP: tell them, and don't send unless they say it's fine.",
    "Never type or ask for a Reddit password. Sign-in is a human step.",
    "Stop on any suspension, captcha, shadow-limit or repeated failure. Report it, don't work around it.",
    "Report only what tools returned. If you didn't check something, say so.",
]


def render_markdown() -> str:
    out = ["# Pigeon playbooks", "",
           "Every kind of job Claude can do with Loft and Pigeon, as the exact tool calls. Claude reads these with the `playbooks` and `playbook` tools; "
           "this file is generated from `pigeon/playbooks.py` (`python -m pigeon.playbooks > docs/PLAYBOOKS.md`).", "", "## Rules for every playbook", ""]
    out += [f"- {r}" for r in RULES] + [""]
    for k, v in PLAYBOOKS.items():
        out += [f"## `{k}`: {v['title']}", "", f"**When:** {v['when']}", ""]
        for n, st in enumerate(v["steps"], 1):
            if st.get("human"):
                out.append(f"{n}. **You (the person):** {st['why']}")
            else:
                args = ", ".join(f"{a}={b!r}" for a, b in st["args"].items())
                out.append(f"{n}. `{st['tool']}({args})`: {st['why']}")
        if v.get("guide"):
            out += ["", "**How to take a conversation forward:**"] + [f"- {g}" for g in v["guide"]]
        out += ["", "**Stop if:**"] + [f"- {s}" for s in v["stop_if"]] + ["", f"**Done when:** {v['done_when']}", ""]
    return "\n".join(out)


if __name__ == "__main__":
    print(render_markdown())
