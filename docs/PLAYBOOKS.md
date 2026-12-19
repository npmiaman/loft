# Pigeon playbooks

Every kind of job Claude can do with Loft and Pigeon, as the exact tool calls. Claude reads these with the `playbooks` and `playbook` tools; this file is generated from `pigeon/playbooks.py` (`python -m pigeon.playbooks > docs/PLAYBOOKS.md`).

## Rules for every playbook

- Our side only finds. YOU write every DM, comment, post and reply, and you read what people write back.
- Write like a person: refer to THEIR words, one clear thing, honest about who we are, short, no link in a first DM, no template feel.
- Loft only opens Reddit. Never try to open anything else.
- Only approve what you would sign. When unsure, skip.
- One job per session at a time: if it says 'already running', agent_wait, don't retry.
- The daily cap, active hours, pacing and warm-up are not yours to change. Report when they block you.
- Check `proxied` (in fleet, and agent_status.network) before anything that contacts people. proxied=false means that account is on the person's own IP: tell them, and don't send unless they say it's fine.
- Never type or ask for a Reddit password. Sign-in is a human step.
- Stop on any suspension, captcha, shadow-limit or repeated failure. Report it, don't work around it.
- Report only what tools returned. If you didn't check something, say so.

## `onboard_account`: Add a new Reddit account and get it ready to work

**When:** The user wants another account, or a fresh start on a new one.

1. `extension_status()`: Profiles can't be created until the Pigeon extension is installed.
2. `extension_install()`: Only if `installed` was false. Safe to repeat.
3. `profile_create(name='Reddit 3', proxy='http://user:pass@host:port', proxy_name='resi-3', tags=['reddit'])`: One profile per account, each with its OWN proxy (accounts sharing an IP get linked).
4. `proxy_set(id='<id>', proxy='http://user:pass@host:port', proxy_name='resi-3')`: If it was created without one: the person can paste the account's proxy right here. Tested before it's saved; never repeat the password.
5. `profile_start(id='<id>', headless=False)`: Opens it in Camoufox with the agent attached. Headed is safer on real Reddit.
6. `agent_status(id='<id>')`: Poll until it answers (the browser takes a few seconds). A 'not running' error just means keep waiting.
7. **You (the person):** Sign in to Reddit in the browser window with the account's username and password. Never ask for or type the password yourself. Google/Apple sign-in is blocked, since Loft only opens Reddit.
8. `agent_job(id='<id>', kind='doctor')`: Checks Reddit's page markup still matches the agent's selectors. Do this on every new account before sending anything.
9. `agent_wait(id='<id>', seconds=60)`: Block until the job finishes (repeat while state is still 'running'). The result is in `last`; an error is in `error`.
10. `agent_op(id='<id>', op='status')`: Confirms the account, the cap and the active hours.

**Stop if:**
- doctor reports failed checks: tell the user which, and don't run the agent until fixed.
- profile_create says 412: run extension_install, then retry once.

**Done when:** doctor passes and the user has signed in.

## `set_up_product`: Teach an account what we sell and who to look for

**When:** First run on an account, or the product/ICP changed.

1. `agent_op(id='<id>', op='product_set', args={'fields': {'name': 'Acme', 'summary': 'one sentence', 'offer': 'what they get', 'icp': 'Seed-stage SaaS founders doing their own outreach', 'painPhrases': ["can't find customers", 'no one replies to my emails']}})`: Write the product yourself. If the user gave a website, read it with your own web tool first; otherwise ask for two sentences on what it does and who it is for. Fields: name, summary, offer, icp; list fields (personas, painPhrases, buyingSignals, competitors, subredditIdeas, searchQueries) take a list or 'a|b|c'. Use only what the site or user said.
2. `playbook(name='research_a_community')`: Pick the subreddits yourself: follow research_a_community on candidates (rules on promotion and DMs matter most).
3. `agent_op(id='<id>', op='subs_edit', args={'add': ['r/saas', 'r/startups'], 'disable': ['r/example']})`: Enable the ones that fit; leave out any that ban promotion or DMs.
4. `agent_op(id='<id>', op='product_show')`: Read it back and check it matches what the user sells.
5. `agent_op(id='<id>', op='team_publish')`: Share this setup so every other account adopts it (owners/admins only). Other accounts then run team_pull.

**Stop if:**
- You can't tell what the product does: ask the user. Never invent features, pricing or customers.

**Done when:** product_show matches what the user sells and at least a few subreddits are enabled.

## `warm_up_account`: Bring a young account up gently before it sends any DMs

**When:** The account is new, or has been idle for weeks.

1. `agent_op(id='<id>', op='status')`: Shows the warm-up ramp: today's DM cap grows day by day (5, 8, 12, 18, ...). Leave warm-up ON.
2. `agent_job(id='<id>', kind='run', args={'mode': 'find', 'minutes': 20})`: 'find' browses, reads a couple of posts and upvotes like a person; it queues and contacts nobody (finding is yours). Run it daily for the first week.
3. `agent_wait(id='<id>', seconds=60)`: Block until the job finishes (repeat while state is still 'running'). The result is in `last`; an error is in `error`.
4. `opportunities(id='<id>')`: Comment drafts on posts worth answering. Helpful public comments build karma before DMs.
5. `opportunity_edit(id='<id>', opp_id='<opp>', draft='...')`: Make each comment genuinely useful. No pitch, no link.
6. `post_comment(id='<id>', opp_id='<opp>')`: At most a couple a day. Only for comments you would be glad to have under your name.

**Stop if:**
- Reddit shows a rate-limit or 'you're doing that too much' banner: stop for the day (agent_stop).
- Do not raise the daily cap or turn off warm-up: those are refused unless the server has --allow-governor.

**Done when:** About a week of daily runs with no errors, then move to find_leads and send_dms.

## `find_leads`: Find people who have the problem we solve (you do the finding)

**When:** The user wants more leads, or a specific thread, subreddit or list looked at.

1. `agent_op(id='<id>', op='product_show')`: What we sell and for whom: who has this problem, in what words. Read it before searching.
2. `shared_limits()`: How much outreach is left today. Don't over-find: queue about what can be sent.
3. `browse_reddit_feed(subreddit='saas', sort='new', max_posts=10)`: Candidate posts in a subreddit where the problem shows up. Read-only.
4. `read_reddit_thread(url='https://www.reddit.com/r/saas/comments/abc123/', dwell_seconds=12)`: READ the thread before anyone goes on the list: what they wrote, what was already answered, who is asking vs. who is selling.
5. `agent_job(id='<id>', kind='scan', args={'url': 'https://www.reddit.com/r/saas/comments/abc123/', 'no_score': True})`: OR, for threads you already picked: queue the people on a Reddit page into the account without scoring (you grade them next).
6. `leads_add(id='<id>', leads=[{'username': 'someuser', 'post_url': 'https://www.reddit.com/r/saas/comments/abc123/', 'post_title': '...', 'subreddit': 'saas', 'snippet': 'what they actually wrote', 'reason': 'why they match', 'fit': 80, 'specifics': ['a concrete detail']}])`: Queue each person you judged a real fit, with the evidence: their own words (snippet), why they fit (reason), your grade (fit 0-100), and the concrete things they wrote (specifics). Skips anyone already known, contacted, on the team's list or one of our accounts.
7. `leads(id='<id>', status='queued')`: Review the queue: for anything the scan queued, read snippet and reason yourself and lead_skip the ones that aren't real fits.
8. `agent_op(id='<id>', op='leads_import', args={'text': 'someuser\notheruser'})`: OR: queue a plain list of usernames you already have, one per line.

**Stop if:**
- You can't point to something THEY wrote that shows the problem: don't queue them.
- Don't queue more people than shared_limits says can be sent today plus a small buffer.
- Someone selling a competing product, a moderator, a bot, or an obvious throwaway: skip.

**Done when:** There are queued leads, each with evidence. Continue with write_dms.

## `research_a_community`: Read a subreddit or thread yourself before deciding anything

**When:** The user asks 'what is r/x like', 'is this thread worth it', or you need context before finding or writing.

1. `browse_reddit_feed(subreddit='saas', sort='new', max_posts=10)`: Candidate posts in a subreddit, read-only (opens the standalone profile).
2. `read_reddit_thread(url='https://www.reddit.com/r/saas/comments/abc123/', dwell_seconds=12)`: One thread's text and top comments, with a natural reading pause.
3. `agent_op(id='<id>', op='opps_list')`: Comment targets already queued for threads like this.

**Stop if:**
- Only reddit.com URLs work. Anything else is refused.

**Done when:** You can say what the community wants, what the rules allow, and whether the product fits.

## `write_dms`: Write the DMs yourself, one per lead, then approve them

**When:** There are queued leads (found, nothing written yet), or drafts to improve.

1. `agent_op(id='<id>', op='product_show')`: What we sell and for whom. Read it before writing anything.
2. `leads(id='<id>', status='queued')`: The queue. Each lead has post_title, snippet (their own words), reason (why they matched), fit, and `problem` and `specifics` (concrete things they wrote: names, numbers, places, if you recorded them).
3. `read_reddit_thread(url='https://www.reddit.com/r/saas/comments/abc123/')`: OPTIONAL for a high-fit lead: read the whole thread so you know what was already answered.
4. `lead_edit(id='<id>', username='<user>', message='...')`: Write the DM. Refer to THEIR words, one clear thing, honest about who we are, short, no link in a first message. This moves it queued -> draft.
5. `lead_skip(id='<id>', username='<user>')`: Reject a lead that is not a real fit, hostile, already served, or that you cannot write something honest and specific for.
6. `lead_approve(id='<id>', username='<user>')`: Approve your own draft once you would sign it. Only approved leads can be sent.

**Stop if:**
- You can't say in one sentence why THIS person would want to hear from us: skip them.
- Never invent facts about the product, pricing, customers or results. Use only what product_show says.
- Never reuse the same wording for two people: each must read as written for that person.

**Done when:** No queued or draft leads remain: each is approved or skipped.

## `review_and_approve`: Be the supervisor: approve only what you would sign

**When:** There are draft DMs or comments waiting (yours, or from earlier).

1. `review_queue()`: Every draft DM (best fit first) and pending comment across all running profiles, tagged with the profile.
2. `lead_edit(id='<id>', username='<user>', message='...')`: Rewrite a weak draft.
3. `lead_skip(id='<id>', username='<user>')`: Reject one that can't be rescued. They are never messaged.
4. `lead_approve(id='<id>', username='<user>')`: Approve a draft for sending (optionally replacing the text).

**Stop if:**
- A draft sounds templated or pushy and you can't fix it in one edit: skip it.
- A draft mentions anything not in the lead's own post, or invents facts about us: edit or skip.

**Done when:** review_queue shows no draft_dms you are unsure about.

## `send_dms`: Send the approved DMs, within the account's limits

**When:** Approved leads exist and the user wants them sent.

1. `shared_limits()`: The team's pool is shared by every account: if `left` for dm is 0 (or smaller than the batch) the server refuses the rest. Plan the batch to fit.
2. `fleet()`: Check each account first: DMs today vs cap, any error, and that it isn't paused.
3. `leads(id='<id>', status='ready')`: Confirm there are 'ready' (approved) leads on the account.
4. `agent_run(id='<id>', mode='dm', minutes=30)`: Send approved DMs with human pacing until the cap, hours or time run out.
5. `send_lead(id='<id>', username='<user>')`: OR: send one specific approved lead right now (still counts against the cap).
6. `agent_wait(id='<id>', seconds=60)`: Block until the job finishes (repeat while state is still 'running'). The result is in `last`; an error is in `error`.
7. `leads(id='<id>', status='failed')`: Check outcomes: 'sent' worked; 'failed' has an `error`.

**Stop if:**
- status shows paused_until in the future or the cap is reached: stop, do not retry.
- Two or more failed sends in a row: agent_stop, run doctor, tell the user.
- A DM failure is never auto-retried after a lost page. Check the lead's status before sending again, or it may go twice.

**Done when:** No 'ready' leads remain, or the cap/hours stopped the run.

## `comment_campaign`: Write and post public comments where they help

**When:** The user wants visibility, karma, or to answer threads rather than DM.

1. `opportunities(id='<id>')`: Threads the agent found. `draft` is EMPTY: you write it. `snippet` is what the post says.
2. `read_reddit_thread(url='https://www.reddit.com/r/saas/comments/abc123/')`: Read the whole thread (and the top comments) before commenting, so you add something new.
3. `opportunity_edit(id='<id>', opp_id='<opp>', draft='...')`: Write the comment for a thread the agent found. It must be useful on its own; mention the product only if it truly answers the question.
4. `opportunity_add(id='<id>', url='https://www.reddit.com/r/saas/comments/abc123/x/', draft='...', subreddit='saas')`: OR comment on a thread YOU picked (e.g. from browse_reddit_feed).
5. `opportunity_skip(id='<id>', opp_id='<opp>')`: Drop threads that are old, off-topic, or where promotion would break the sub's rules.
6. `post_comment(id='<id>', opp_id='<opp>')`: Post one written comment through the agent.
7. `opportunities(id='<id>')`: Verify: the comment's status is now 'posted'.

**Stop if:**
- Never post two comments with the same text, or the same link in several subreddits.
- Read the subreddit's tone first: match it. No pitch in a thread where nobody asked for a solution.

**Done when:** Every pending comment is posted or skipped.

## `handle_replies`: Read how each conversation has gone, then take it forward

**When:** Daily, and whenever the user asks 'did anyone reply', 'answer the replies', or about anyone who engaged in any form.

1. `agent_job(id='<id>', kind='replies')`: Finds everyone who engaged: replies to our DMs, replies to our comments and posts, mentions, and people who wrote to us first. It reads each new DM conversation in full.
2. `agent_wait(id='<id>', seconds=60)`: Block until the job finishes (repeat while state is still 'running'). The result is in `last`; an error is in `error`.
3. `review_queue()`: Who is waiting: people_waiting_for_an_answer (DMs) and unanswered_engagement (public replies).
4. `leads(id='<id>', status='replied')`: DM conversations. `conversation.pm` and `conversation.chat` are the WHOLE exchange, oldest first, each line who='us'|'them'; `conversation.transcript` is the plain text if the lines look off.
5. `read_conversation(id='<id>', username='<user>')`: If a DM has no `conversation` yet, or you suspect it's stale, read it again before answering.
6. `engagements(id='<id>', status='new')`: Public replies. `context.chain` is the exact exchange (mine=true is us), `context.post` is what it's about, `context.replies` is what's been said since.
7. `reply_dm(id='<id>', username='<user>', text='...')`: Answer a DM. Write it from the whole conversation, not just their last line.
8. `reply_engagement(id='<id>', engagement_id='<engagement>', text='...')`: Answer a public reply under their own comment.
9. `dm_engager(id='<id>', engagement_id='<engagement>', message='...')`: OR take it private: DM someone who engaged with us in public. Only when a private message helps them (they asked for details, or the thread is the wrong place). It's a new DM: draft -> lead_approve -> send_lead, and it counts against the daily cap.
10. `engagement_skip(id='<id>', engagement_id='<engagement>')`: Not worth answering (spam, hostile, nothing to add).
11. `agent_op(id='<id>', op='lead_skip', args={'username': '<user>'})`: They said no or asked not to be contacted: don't answer, mark them skipped. They're never messaged again.

**How to take a conversation forward:**
- Before writing a word, read the WHOLE conversation top to bottom, then say to yourself: (1) where it stands (curious / asking a question / raising an objection / interested / not interested / went quiet), (2) what they asked that we haven't answered, (3) what we already said or promised, (4) what the single next step is.
- Answer their actual question first, in their terms. Don't repeat what we already said. Don't introduce new claims we haven't made before.
- Move it forward by ONE step: a useful answer, one clear question back, or (only if they asked or clearly want it) the link or a call. Never several at once.
- Match their length and tone. Short question, short answer. No pressure, no urgency tricks, no 'just following up' filler.
- If they're not interested, thank them in one line and stop; mark them skipped. Silence after our reply is normal: don't chase more than once.
- Public replies are read by everyone in the thread: keep them useful to a stranger, and never put private details in them.
- Going from a public exchange to a DM is fine when it helps them, and the DM should say why you're writing (what they said, where), not read like a cold pitch.

**Stop if:**
- Hand to the user, don't answer, when: they ask for pricing or a contract, a call, legal/medical/financial claims, they are angry, they report a bug or a bad experience, or you'd have to promise something. Show them the conversation.
- If you can't see the whole conversation (conversation is empty, chat_ok is false and pm is empty), say so and ask the user before answering.
- A reply moves a DM lead back to 'sent' (we spoke last). Run agent_job replies again later to catch their next message.

**Done when:** Every conversation has been answered, skipped, or handed to the user.

## `publish_a_post`: Write and publish an original post

**When:** The user wants a new post in a subreddit rather than replying to others.

1. `agent_op(id='<id>', op='product_show')`: What we sell, and who for.
2. `browse_reddit_feed(subreddit='saas', sort='top', max_posts=10)`: See what the subreddit actually likes right now.
3. `agent_op(id='<id>', op='subs_edit')`: Check the subreddit isn't one that bans promotion (rules_risk 'high' is refused by submit_post).
4. `idea_add(id='<id>', subreddit='saas', title='...', body='...', angle='what it is for')`: Save the post you wrote: a title that gives value, a body that earns the click. No pitch.
5. `submit_post(id='<id>', idea_id='<idea>')`: Publish it (counts against posts_per_day).
6. `agent_wait(id='<id>', seconds=60)`: Block until the job finishes (repeat while state is still 'running'). The result is in `last`; an error is in `error`.
7. `agent_op(id='<id>', op='posts_list')`: Confirm it went live and get the URL.

**Stop if:**
- Don't post the same idea to more than one subreddit.
- posts_per_day is a governor limit and can't be changed from here.
- Give value first. A post that is only an ad will be removed and can get the account banned.

**Done when:** posts_list shows the URL.

## `multi_account_campaign`: Run the whole campaign across several accounts

**When:** The user says 'run the campaign', 'work all accounts', or has more than one account.

1. `profiles()`: Which accounts exist, and which are running (`live`).
2. `profiles_start(ids=['<id1>', '<id2>', '<id3>'], headless=False)`: Start the accounts you need together: staggered, then it waits until each answers. Each must have its OWN proxy: the result warns about shared or missing ones. At most PIGEON_MAX_LIVE_PROFILES run at a time.
3. `agent_op(id='<id>', op='team_pull')`: Give a new account the team's shared product, subreddits and template instead of redoing setup (repeat per account).
4. `fleet_dispatch(tasks=[{'id': '<id1>', 'kind': 'run', 'args': {'mode': 'find', 'minutes': 30}}, {'id': '<id2>', 'kind': 'run', 'args': {'mode': 'find', 'minutes': 30}}, {'id': '<id3>', 'kind': 'replies'}])`: Different jobs on different accounts in one call, e.g. find on two, collect replies on the third. A busy or missing one is reported, it doesn't stop the others.
5. `fleet_wait(seconds=90)`: Wait until they are all idle. Repeat while `still_running` is not empty.
6. `shared_limits()`: One pool of DMs, comments and posts for ALL these accounts together: split what is left between them, don't plan per account.
7. `fleet()`: State, DMs vs cap, errors, proxy per account. A `warning` means shared proxy or no proxy: tell the user.
8. `review_queue()`: Everything waiting across accounts: queued leads to write (write_dms), drafts to approve, replies to answer (handle_replies).
9. `fleet_run(ids=['<id1>', '<id2>'], mode='dm', minutes=30)`: Send approved DMs on every account, each within its own cap.
10. `fleet_wait(seconds=90)`: Wait for the sends to finish.
11. `fleet()`: Final check, then report with the `report` playbook.
12. `profiles_stop(ids=['<id1>', '<id2>', '<id3>'])`: When the user is done for the day: close and sync them all.

**Stop if:**
- Any account shows an error or a pause: stop that account (agent_stop), keep the others going, tell the user.
- Two accounts share a proxy (a fleet `warning`): stop sending from both until the user gives them separate proxies.
- Reddit suspends or shadow-limits an account: stop the whole campaign and report. Do not try to work around it.

**Done when:** Every account has finished its run and review_queue is empty.

## `daily_routine`: A normal working day for the campaign

**When:** The user says 'do today's outreach' or schedules a daily run.

1. `fleet()`: Start of day: who's running, who's paused, any errors.
2. `shared_limits()`: How much of today's shared DM / comment / post pool is left.
3. `agent_job(id='<id>', kind='replies')`: Collect overnight answers first (per account), then read and answer them (handle_replies).
4. `browse_reddit_feed(subreddit='saas', sort='new', max_posts=10)`: Find new leads yourself: read feeds and threads, then queue each fit person on the account that suits them with leads_add (split sensibly across accounts, one subreddit per account).
5. `review_queue()`: Write DMs for queued leads (write_dms), then review (review_and_approve).
6. `fleet_run(ids=['<id1>', '<id2>'], mode='dm', minutes=30)`: Send what's approved, inside the caps and active hours.
7. `fleet()`: End of day snapshot, then summarise with the `report` playbook.

**Stop if:**
- Outside active hours the agent waits or refuses: that is correct, don't force it.

**Done when:** Replies are collected, approved DMs are sent or capped out, and the user has the report.

## `report`: Tell the user how the campaign is going

**When:** The user asks for status, results, or a summary.

1. `fleet()`: Per account: state, DMs today vs cap, lead counts, errors.
2. `agent_status(id='<id>')`: Detail for one account: stats (scanned, leads, upvotes, dms, errors), recent log.
3. `agent_op(id='<id>', op='leads_list')`: All leads and their status; count sent vs replied for the reply rate.
4. `agent_op(id='<id>', op='posts_list')`: Posts the agent has published.
5. `agent_op(id='<id>', op='leads_export')`: A CSV of leads if the user wants a file.

**Stop if:**
- Report only what these calls returned. If a number isn't there, say you don't have it.

**Done when:** You have given: leads found, DMs sent, replies, replies per DM sent, errors, and what to do next.

## `health_check_and_incidents`: Something looks wrong: diagnose before doing anything else

**When:** A job errored, an account is paused, sends are failing, or Reddit looks different.

1. `fleet()`: Find the account and read its `error` and `last`.
2. `agent_status(id='<id>')`: The recent log lines usually say why.
3. `agent_stop(id='<id>')`: Stop whatever is in flight on that account.
4. `agent_job(id='<id>', kind='doctor')`: Re-check selectors. Failing checks mean Reddit changed its page and the agent needs a fix.
5. `agent_wait(id='<id>', seconds=60)`: Block until the job finishes (repeat while state is still 'running'). The result is in `last`; an error is in `error`.

**Stop if:**
- A suspension, shadow-limit, 'unusual activity' or captcha: stop that account and tell the user. Never retry, rotate IPs, or keep sending.
- doctor failures: report which checks failed and stop sending on every account until fixed.

**Done when:** The cause is known and the user has decided what to do. You never resume sending on your own after an incident.

## `wind_down`: Stop, clean up, close

**When:** The user wants to pause, finish, or close accounts.

1. `agent_stop(id='<id>')`: Stop any running job.
2. `agent_op(id='<id>', op='leads_clear', args={'unsent': True})`: Optionally clear leads that were never sent. Everyone already contacted stays remembered, so nobody is messaged twice.
3. `profile_stop(id='<id>')`: Close the browser and sync the profile.
4. `profile_delete(id='<id>', confirm='<exact profile name>')`: ONLY if the person wants this account's browser gone for good (an old or test profile): removes it from the team and wipes its session (cookies, Reddit login, history, leads). Ask them first, then pass the profile's exact name.

**Stop if:**
- Don't clear sent leads: use unsent=True.
- Never delete a profile the person hasn't named for deletion.

**Done when:** profile_stop returned ok (and profile_delete, if they asked for it).

