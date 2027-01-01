# VS absence bot — how to deploy it and keep it alive

One Python process (standard library only) on Railway, state in one JSON file on a volume. This page is everything the owner
has to set, check by hand and do in order. History and per-build details stay in `DEPLOY_NOTES.md`.

## 1. Files that must be in the repo (same folder)

| File | Needed | Without it |
|---|---|---|
| `bot.py` | yes | nothing runs |
| `i18n.py` | yes | `ModuleNotFoundError` at start: the bot never comes up (check with `python -c "import bot"` before every push) |
| `lang_gu.py` | for Gujarati | English only, one WARNING |
| `emailtpl.py` | only for confirmation emails | no emails, everything else works |
| `Procfile` | yes | `web: python bot.py` |
| `.python-version` | yes | contains `3.13`, the version every test ran on. Without it the builder picks its own default, which changes over time |
| `requirements.txt` | yes (comments only) | the builder may not see a Python project |

## 2. Environment variables

Required: `BOT_TOKEN`. Everything else is optional and has a safe default.

### New in this build (all optional)

| Variable | Default | Meaning |
|---|---|---|
| `OWNER_ALERT_CHAT` | unset = **nobody is told anything** (one WARNING at start) | Chat id that gets the bot's alerts, the daily heartbeat and the owner commands. A private chat id, or better a small group ("VS bot health": you + one more person + the bot). A second id may follow after a comma. How to get the id: section 5. |
| `OWNER_BACKUP_TO_CHAT` | unset = off | `1` allows the owner command `/backup`, which sends the current data file into the owner chat as a document. **The file holds every volunteer's name, phone number and email.** Off: the copy never leaves Railway. On: you have an off-Railway copy in a Telegram chat, with everything that means (anyone in that chat, any device logged in to it). Recommended: on only if the owner chat is your own private chat. |
| `BUILD_ID` | the Git commit Railway deployed (`RAILWAY_GIT_COMMIT_SHA`), else a hash of `bot.py` | Shown in `/status`, the heartbeat and `/health`. |

Read from Railway, never set by hand: `RAILWAY_VOLUME_MOUNT_PATH` (where the volume is mounted; compared with `DATA_DIR`),
`RAILWAY_GIT_COMMIT_SHA`, `RAILWAY_PUBLIC_DOMAIN`, and `RAILWAY_ENVIRONMENT` / `RAILWAY_ENVIRONMENT_NAME` /
`RAILWAY_ENVIRONMENT_ID` / `RAILWAY_SERVICE_ID` / `RAILWAY_PROJECT_ID` (any of them = "this is Railway").

Set by hand in Railway, read by Railway (not by the bot): `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=15` (section 3).

### All the others (unchanged)

| Variable | Default | Meaning |
|---|---|---|
| `BOT_TOKEN` | — required | Telegram bot token. The webhook path and its secret are derived from it. |
| `PORT` | `8080` | HTTP port (Railway sets it). |
| `PUBLIC_DOMAIN`, else `RAILWAY_PUBLIC_DOMAIN` | empty | Public host name used to register the webhook. Empty = owner alert, nothing can be delivered. |
| `DATA_DIR` | `/data` | Folder of the saved state. **Must be the volume's mount path** (or a folder inside it). |
| `ENV_LABEL` | empty | `UAT` = every message starts with [UAT]; also: no daily "no secret" alert in UAT. |
| `FORM_ID`, `FIELD_IDS_JSON` | the PROD form | UAT sets its own form id and question ids. |
| `TEST_TODAY` | empty | UAT only: the bot treats that day as today. |
| `FLOW_RESULT_RSS` | off | `1` = the result address `/flow-result-rss` (Power Automate RSS connector). |
| `FLOW_RESULT_SECRET` | empty | Secret for the result address. **Set it in PROD** (section 6). Empty outside UAT = an owner alert every day. |
| `RESULT_MATCH_PHONE` | off | `1` = results matched by phone + kind + dates. |
| `RESULT_FEED_URL` | empty | Results also polled from this feed. |
| `SHOW_MY_ABSENCES`, `TODAY_ASK_PART`, `RECEIPT_LINK_HINT` | off | Screens / wording switches (see `DEPLOY_NOTES.md`). |
| `FLOW_B_ENDPOINT` | empty | Retired. |
| `SIMPLE_BOT` | on | `0` = the v3.4 screens (before the simple version). |
| `GUJARATI_ENABLED` | off | `1` = second language. |
| `SWAP_ENABLED` | off | `1` = swaps, the coordinators' group, reminders. |
| `BOT_USERNAME` | empty | The bot's @name for swap links. |
| `SWAP_AUTO_FORM` | 1 | Approved swaps: the bot sends the Microsoft Form itself. `0` = the volunteer gets the Finish button. |
| `SWAP_AUTO_ADD` | 1 | Approved swaps: the bot also puts the volunteer on the new day. NEEDS absence flow v13 or later (an older flow would mark them absent on it). `0` = the coordinators add them by hand. Before going back to a build without it: set it to `0`, wait 20 minutes, then deploy the old build (it knows nothing of an entry that is still on its way, and nobody would be asked to add that volunteer). |
| `PIN_FORM` | 1 | For when the bot is down: the Microsoft form's button is pinned at the top of every volunteer's chat (their details filled in) and in the coordinators' group. A form sent that way shows in My absences too. `0` = nothing is pinned. Only with `SIMPLE_BOT`. |
| `NO_FORM` | 1 | Absences, cancels and changes: ✅ Confirm is enough, the bot sends the Microsoft Form itself. `0` = Confirm opens the form and the volunteer presses Submit. Only with `SIMPLE_BOT` on. |
| `NEED_SEND_TO` | me | 🙋 Ask for help (`/need` in the coordinators' group): who gets the question. Empty or `me` = TEST: ONLY the coordinator who taps Send (if they are signed up in the bot). `all` = every volunteer it fits. A comma list of chat ids = only these, if it fits them. Anything else counts as `me`. On UAT leave it empty: other testers must not get a message. Set it to `all` in PROD on the day the coordinators start to use it. NEEDS the office script v5.7 or later (it writes the note "Added: extra shift, Vidhi (bot)"). |
| `KEEP_MESSAGES` | 1 | Older messages stay in the chat without buttons. `0` = they are deleted. |
| `SWAP_APPROVAL_CHAT`, `SWAP_APPROVAL_CHAT_E`, `SWAP_APPROVAL_CHAT_I` | none | Chat id of the coordinators' group (per side wins). |
| `SWAP_APPROVERS` | empty | Telegram user ids allowed to approve. |
| `SWAP_APPROVAL_THREAD` | empty | Only when the group uses Topics: the topic id every post goes to. |
| `FORM_LANG` | `en-US` | Language of the form page, so its button always reads **Submit**. Empty = the phone decides. |
| `SWAP_DAILY_SUMMARY_HOUR` | `8` | New York hour of the group's daily list; `-1` = off. |
| `EMAIL_FROM`, `RESEND_API_KEY`, `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`, `EMAIL_REPLY_TO`, `EMAIL_ONLY_TO`, `EMAIL_DAILY_CAP` | empty / `80` | Confirmation email (off until `EMAIL_FROM` and one provider are set). |

## 3. Railway settings to check BY HAND (the bot cannot see or change these)

Do this once for UAT and once for PROD. Tick each one.

1. **Volume attached**, mount path = `DATA_DIR` (default `/data`). Service → Settings → Volumes. The bot checks this itself at
   every start (`RAILWAY_VOLUME_MOUNT_PATH`) and tells the owner chat "NOT on a volume" every 6 hours until fixed — but only if
   `OWNER_ALERT_CHAT` is set.
2. **Serverless OFF** (Settings → Deploy → Serverless). On = the container sleeps when idle: no reminders, no daily summary,
   no retries, no heartbeat, and the first result after a quiet spell can be lost. An idle Python process costs cents.
3. **Restart policy**: "On failure", 10 retries (the default). The bot alerts "started 3 times in 10 minutes" when it loops.
4. **`RAILWAY_DEPLOYMENT_DRAINING_SECONDS=15`** as a service variable. Default is 0 = Railway kills the container at once and a
   tap that was already acknowledged is lost. With 15: on a redeploy the bot stops accepting (Telegram and the flow retry and
   reach the new container), finishes what is being handled (up to 8 s), saves, and exits — always within 10 s.
5. **Do NOT set `RAILWAY_DEPLOYMENT_OVERLAP_SECONDS`** and do not add replicas (Railway does not allow replicas with a volume).
   If two copies ever share the data folder anyway, the older one notices the newer one's lease file, stops its timers, stops
   writing and answers 503.
6. **Healthcheck path** (Settings → Deploy): `/` — plain "the process is up" (it catches a build that crashes at import).
   Do not use `/health` here: `/health` is deliberately red when the volume is full, and a new deployment that can never turn
   green would never go live.
7. **Usage / billing**: no hard usage limit below about $10; an email alert at $4; a card that does not expire next month.
   A hard limit or an empty balance stops the bot without a word. Add a second workspace member if possible.
8. **PR environments off** (or without `BOT_TOKEN`). Any second process started with the same token steals the webhook; the
   bot notices within the hour, takes it back and alerts ("another copy of the bot was probably started").
9. **Builder**: note which one Settings shows (Railpack / Nixpacks). `.python-version` pins 3.13 for both.
10. **Backups tab** on the volume, if your plan shows it: one daily backup. (Whether Hobby has it was not verified.)
11. Deploy outside 7:00–21:00 New York when you can: a service with a volume is down for a short moment at every deploy
    (Railway docs: "there will be a small amount of downtime when re-deploying a service that has a volume attached").
12. The GitHub repo should be private (the PROD form id and the result address format are in the code).

## 4. Telegram / BotFather settings

- The bot must be an **admin of the coordinators' group** (or have privacy mode off in BotFather → Bot Settings → Group Privacy),
  otherwise it does not see `/todo` typed there. Make the group a **supergroup before go-live** (its id changes when Telegram
  upgrades it: `-100…`), then put that id in `SWAP_APPROVAL_CHAT`.
- Commands list (BotFather → Edit Commands, or the build that sets them itself): private chats `/start`, `/menu`, `/language`;
  groups `/todo`.
- Nothing else to set: the bot registers its webhook itself **at every start** (address, secret, `allowed_updates` =
  `message`, `callback_query`, `my_chat_member`; `max_connections` 10; pending updates are never dropped) and re-checks it
  every hour.
- While the bot is down Telegram keeps what volunteers send and delivers it when the bot is back — for **at most 24 hours**
  (updates "will not be kept longer than 24 hours", https://core.telegram.org/bots/api#getting-updates ; after a failed
  delivery Telegram will "repeat the request and give up after a reasonable amount of attempts",
  https://core.telegram.org/bots/api#setwebhook — the retry timing is not published). An outage longer than a day loses taps.

## 5. The owner's safety net

### Set it up (5 minutes)
1. Make a Telegram group "VS bot health" with yourself and one more person, add the bot. Type `/chatid` there: the bot answers
   with the group's id (a negative number). For a private chat instead: your chat id is your Telegram user id, and you must
   have pressed START in the bot once.
2. Railway → Variables → `OWNER_ALERT_CHAT=<that id>` → redeploy. Within a minute the chat gets
   `ℹ️ Bot started · build … · N volunteers loaded`. If nothing arrives, the log has a WARNING that says why.

### What arrives there
| Message | Means | Do |
|---|---|---|
| `✅ Bot OK · 3 results yesterday · 0 waiting · queue 0 · …` every day at 8:05 New York | alive | **No heartbeat by 8:15 = the bot is down or cannot send.** |
| `⚠️ Bot is running, but: …` | alive with a named problem | fix the named thing |
| "…forms have been waiting … no form result at all has reached the bot since …" | Power Automate is probably stopped, or cannot reach the bot. (It also fires when one person opened a form and walked away during a quiet spell: the bot cannot tell the difference and says so.) | Open the flow's run history. |
| "cannot save its data" | disk full / volume problem | Do NOT redeploy. Check the volume. |
| "NOT on a volume" / "started with NO saved data" | section 3.1 | Attach the volume; restore (below). |
| "could not be read as it was" | the state file was damaged; the bot runs on what it recovered | Compare with the newest daily copy. |
| "cannot post in the coordinators' group" / "was removed from" | the group is gone, upgraded, or the bot was removed | Add the bot again / set the new id. |
| "messages have been waiting to be sent for more than 15 minutes" | Telegram is refusing or unreachable | Usually passes; if not, look at the deployment. |
| "Telegram was sending this bot's messages to a different address" | another process used the same token | Find and stop it. |
| "could not deliver messages to the bot" / "N messages … waiting at Telegram" | the bot was down, slow or asleep | Look at the deployment; check Serverless is off. |
| "FLOW_RESULT_SECRET is not set" (daily, not in UAT) | section 6 | Set it. |
| "Requests to the result address were refused" | too many calls in a minute without the secret | Set the secret. |
| "has started 3 times in the last 10 minutes" | crash loop | Deployment log. |
| "The bot logged an error: …" | any ERROR line, once per distinct message per 6 h, at most 10 an hour | Read it; phone numbers and emails are already removed. |

The same alert is never repeated within 6 hours. Alerts that cannot be delivered are kept (file `ops.json`) and retried for
24 hours.

### Commands (only in the owner chat)
`/status` — uptime, build, volunteers, forms waiting, open swaps, queue, last form result, last error, webhook, data.
`/chatid` — that chat's id. `/backup` — sends the data file, only with `OWNER_BACKUP_TO_CHAT=1`.

### An outside monitor (tells you when the bot cannot tell you itself)
`GET https://<your Railway domain>/health` answers `200` and a small JSON (`ok`, `build`, `telegram_ok_age_s`, `queue`,
`state_writable`, `volume_ok`, …; nothing personal, no secrets) — or `503` when the data cannot be written, when Telegram has
been unreachable for more than 5 minutes, or when this copy is shutting down. `HEAD` works too.

One concrete free option: **UptimeRobot** (https://uptimerobot.com/pricing — free plan: 50 monitors, 5-minute interval, HTTP
monitors, "Good for personal and commercial projects"). New monitor → type HTTP(s) → URL
`https://incredible-vision-uat.up.railway.app/health` for UAT (and `https://<prod domain>/health` for PROD) → interval
5 minutes → alert contact: your email. The free plan has one login and no extra "notify seats": to tell a second person,
forward that email with a mailbox rule. A ping every 5 minutes also keeps a Serverless service awake if that switch is ever
left on. Not verified from here: the UAT host name could not be reached from the build environment.

### Logs
INFO and WARNING go to stdout, ERROR to stderr, one line per event (a traceback is joined with ` | `). In Railway's log
explorer `@level:error` now shows only real errors. Phone numbers and email addresses are removed from every line; the part of
a request address after `?` is never logged.

## 6. Result secret (do this before PROD)

1. Railway → `FLOW_RESULT_SECRET=<a long random string>`.
2. Power Automate → the flow → action `Send_result_to_bot` → add `&k=<the same string>` to the feed URL; turn on
   **Secure inputs** for that action (hides phone, email and the secret in the run history).
3. `curl https://<domain>/flow-result-rss` → `403`. Submit one real form → the volunteer still gets the confirmation.

With the secret the flow is never rate-limited. Without it: 300 calls a minute per address, 1500 in total, and at most 40
different phone endings per address per minute (stops guessing; Microsoft's connectors share addresses, so the plain count is
generous). A refusal alerts the owner.
Also recommended in the flow (not in the bot): exponential retry on `Send_result_to_bot` over ~15 minutes, so a result sent
during a deploy is not lost; failure notifications on; a co-owner.

## 7. Data: where it is, copies, Restore

Under `DATA_DIR`:
- `users.json` — everything about volunteers (unchanged format; older builds load it). `users.json.meta` — update ids handled.
- `users.json.bak-YYYYMMDD` — **new**: one copy per New York day (made at the first start / first minute of the day, of the
  file as it is on disk; written to a temporary file, synced, renamed). The newest **7** are kept. An empty or damaged file
  is never copied. When the disk is full the bot gives up all but the newest two to make room.
- `ops.json` — **new**: alert queue, the 6-hour memory per alert, results per day, last heartbeat day. Safe to delete.
- `bot.lease`, `bot.beat`, `.vs-bot-volume`, `.health-probe` — **new**, tiny: which process owns the folder, its last sign of
  life, "this folder has been used before (N volunteers)", and the write test of `/health`. Safe to delete while stopped.
- only after trouble: `users.json.bad-<time>` (a damaged file, kept for ever), `users.json.recovery`.

**Restore** (the state is wrong, empty or damaged):
1. Stop new damage: Railway → the service → remove the deployment (or scale to zero). Do not redeploy first.
2. Get a shell with the volume: temporarily set the service's start command to `sleep infinity`, redeploy, and open a shell
   in the container with the Railway CLI (`railway ssh`; not verified from here — check `railway --help` for the current name).
3. `cd $DATA_DIR; ls -la users.json*` — pick the newest `users.json.bak-YYYYMMDD` from before the problem.
   `cp users.json users.json.before-restore; cp users.json.bak-YYYYMMDD users.json; rm -f bot.lease`
4. Start the bot normally. `/status` → "Volunteers signed up: N" should be the old number.
5. What is lost: everything volunteers did in the bot after that copy (at most a day). The schedule itself is not affected:
   forms that were submitted stay applied in Excel. Tell the coordinators' group.
If `OWNER_BACKUP_TO_CHAT=1` and you ran `/backup`, the document in the owner chat is another copy: upload it as `users.json`.
If the volume itself is gone: attach a new one at `DATA_DIR`, put a copy there the same way, start.

## 8. PROD go-live order

1. UAT is green: `./run_all.sh` (both language modes), and the two-phone checklist is done.
2. Repo: `bot.py`, `i18n.py`, `lang_gu.py`, `emailtpl.py`, `Procfile`, `.python-version`, `requirements.txt` on the PROD branch;
   `python -c "import bot"` runs with `BOT_TOKEN` empty.
3. Railway PROD service: section 3, every line (volume first).
4. Variables: `BOT_TOKEN` (PROD bot), `DATA_DIR`, `OWNER_ALERT_CHAT`, `FLOW_RESULT_SECRET`, `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=15`,
   then the feature switches exactly as in UAT, **without** `ENV_LABEL`, `TEST_TODAY`, `FORM_ID`, `FIELD_IDS_JSON`.
5. Coordinators' group: supergroup, bot is admin, its id in `SWAP_APPROVAL_CHAT`.
6. Flow (PROD copy): result URL = `https://<prod domain>/flow-result-rss?...&k=<secret>`, Secure inputs on, retry policy,
   failure alerts, co-owner.
7. Deploy at a quiet hour. In the owner chat: "ℹ️ Bot started …". Send `/status`: volume OK, webhook "address OK, 0 waiting,
   no errors".
8. UptimeRobot monitor on `https://<prod domain>/health`.
9. One real absence end to end with your own phone: form → "✅ You're marked off" in the chat → Excel row → undo it.
10. Redeploy once on purpose: `/status` still shows the same number of volunteers ("Loaded N saved user(s)" in the log).
11. Next morning 8:05 New York: the heartbeat arrives. From then on, no heartbeat by 8:15 is an alarm.

## 9. Sources checked for this page

- Telegram Bot API: https://core.telegram.org/bots/api (getting updates: 24 hours; `setWebhook`: `allowed_updates` keeps the
  previous setting when not sent, `max_connections` 1–100 default 40, `drop_pending_updates`, `secret_token`; `WebhookInfo`:
  `pending_update_count`, `last_error_date`, `last_error_message`; `my_chat_member`).
- Railway variables: https://docs.railway.com/reference/variables (`RAILWAY_VOLUME_MOUNT_PATH` "The mount path of the attached
  volume, if any"; `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` default 0; `RAILWAY_DEPLOYMENT_OVERLAP_SECONDS` default 0;
  `RAILWAY_GIT_COMMIT_SHA`).
- Railway volumes: https://docs.railway.com/reference/volumes (downtime on redeploy; no replicas; Hobby 5 GB).
- UptimeRobot pricing: https://uptimerobot.com/pricing

## 10. Privacy (v5.9)
- `/privacy` (also in "My details") says what is kept, where, who sees it and for how long. `Delete my info` removes the volunteer from this bot; the schedule, its log and the coordinators' posts stay. It is refused while a request, a swap or a help day is still open.
- `PROFILE_IDLE_DAYS` (default 365, 0 = never): a signed-up volunteer who has not used the bot that long, and has nothing open, is removed and signs up again next time.
- Set-aside damaged files (`users.json.bad-*`, `.recovery.used-*`) are deleted after 60 days.
