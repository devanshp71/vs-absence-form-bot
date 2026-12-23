"""
VS Volunteer Absence -- Conversational Bot (v2)
================================================

Replaces the old "here's a link, go fill out a form" bot with an actual
conversation. Two submission modes live in the SAME bot, per Telegram user:

  MODE A -- "Prefilled link" (default, zero backend risk)
    The bot asks the same questions a person would answer on the form,
    then hands back a Microsoft Forms link with every answer already
    filled in -- side, name, phone, dates, part of day, reason. The
    volunteer taps the link, glances at it, and hits Submit. Nothing new
    touches the schedule: it is the exact same official form, exact same
    flow, exact same everything -- just pre-typed.

  MODE B -- "Direct submit" (needs FLOW_B_ENDPOINT configured)
    Same conversation, but instead of handing back a link, the bot POSTs
    the answers straight to an HTTP-triggered clone of the absence flow
    (a separate trigger on a *copy* of the flow -- the original
    Forms-triggered flow is completely untouched). One less tap for the
    volunteer, at the cost of one more integration point.

  A volunteer can flip between the two with the hidden /switch command.
  Nothing about which mode is "official" is decided here -- that's a
  management call. This bot just makes both possible so they can compare.

WHY BOTH MODES CAN SHIP TODAY
------------------------------
Mode A has no dependency on anything new -- it only needs the Microsoft
Form's own "pre-filled answers" setting turned on (done, 8/15/2026) and
knowing each question's field ID (also done -- see FIELD_IDS below,
confirmed against a live form + a live flow run, not guessed).

Mode B needs the HTTP-triggered flow clone to exist first. Until
FLOW_B_ENDPOINT is set, anyone who tries Mode B gets a friendly
"not turned on yet" message and stays on Mode A -- so this file can be
deployed right now without blocking on that follow-up step.

WHAT IS REMEMBERED, AND WHAT ISN'T
-----------------------------------
Phone, side, name, and any in-progress absence report are kept in the
`users` dict in memory AND mirrored to a JSON file on a mounted Railway
Volume (see DATA_DIR below) after every update. Railway's free/hobby tier
fully stops the container after a few minutes of no traffic and starts a
fresh process on the next request -- that used to silently wipe `users`
back to empty, which is exactly the bug reported 8/15/2026 (phone/name/
side "not saving"). On startup the bot now reloads that JSON file first,
so a volunteer's profile (and even a half-finished report) survives the
container going to sleep and waking back up. If DATA_DIR isn't backed by
a real Volume (e.g. running locally, or the Volume isn't attached), saving
just fails silently and behavior falls back to the old memory-only mode.

HOW IDENTITY WORKS
-------------------
Telegram's "share contact" button hands back the phone number attached to
the person's own Telegram account -- they can't type someone else's number
in by accident, and it's the same phone-first matching the backend already
uses to find the right roster row. Side (E/I) and name are asked once and
then reused; name is offered as a guess from their Telegram profile first
("We have you as X -- right?") so most people just tap Yes.

FAST-TRACKING SICK-DAY CALL-OUTS (added 8/16/2026)
----------------------------------------------------
Feedback: the full question-by-question flow is the right amount of detail
for a planned, advance-notice absence (coverage planning genuinely needs
the date range / part-of-day / time specifics) but way too many taps for
"I'm sick, I'm out today" -- at that point who's-out-and-when is what
matters, not a six-question form. Three changes address that, all living
alongside the original flow rather than replacing it:

  1. Split entry point -- once a profile exists, starting a report first
     asks "Calling out today/tomorrow?" vs "Planning ahead?" (ask_entry_choice).
     "Planning ahead" is the untouched original flow. "Calling out" is new.
  2. Shrunk sick-day path -- picking Today/Tomorrow (ask_sick_day) sets
     one_or_multiple/single_day/part_of_day automatically (single day,
     full day -- the overwhelmingly common case for a same-day call-out)
     and skips straight to a quick-reason step (ask_reason_quick: Sick /
     Family emergency / Car trouble / Other / Skip) then confirmation.
     Two taps total instead of the full flow.
  3. Natural-language shortcut -- typing something like "sick today" or
     "calling out tomorrow" as a plain message (when idle, i.e. no step in
     progress) is parsed directly by try_quick_absence() into the same
     single-day/full-day answers and drops straight to the confirm screen.
     One message, one tap ("Open form and submit ➜") and it's submitted.
"""

import calendar
import csv
import datetime
import email.utils
import hashlib
import hmac
import html
import json
import logging
import io
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("vs-absence-bot-v2")

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
PUBLIC_DOMAIN = (
    os.environ.get("PUBLIC_DOMAIN") or os.environ.get("RAILWAY_PUBLIC_DOMAIN") or ""
).strip()

# Set this once the HTTP-triggered flow clone exists (Mode B). Until then,
# Mode B replies with a "not turned on yet" message instead of failing.
FLOW_B_ENDPOINT = os.environ.get("FLOW_B_ENDPOINT", "").strip()

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# The live Microsoft Form. "Enable pre-filled answers" was turned on for
# this form on 8/15/2026 specifically so Mode A can work -- that is the
# only setting on the form itself that changed.
#
# FORM_ID / FIELD_IDS_JSON env vars (UAT support, 11/2026): leave both unset
# in PROD and the bot behaves exactly as before. The UAT environment sets
# them to the duplicated UAT form, because a duplicated form gets its own
# form id and may get new question ids.
_PROD_FORM_ID = "vYPE0EyNF0uHS9KIombwfqWi2RwnglFNix88qhzOJ1tUMzIzSUZXRkVPVUo2RDFTVEtUVE9DRTBLVi4u"
FORM_ID = os.environ.get("FORM_ID", "").strip() or _PROD_FORM_ID
FORM_BASE_URL = "https://forms.cloud.microsoft/Pages/ResponsePage.aspx?id=" + FORM_ID
ENV_LABEL = os.environ.get("ENV_LABEL", "").strip()  # e.g. "UAT" -> prefixes bot replies

# Confirmed 8/15/2026 two ways: (1) the "Get Pre-filled URL" tool inside
# Forms, question by question, and (2) a live flow run's raw trigger
# output (Get_response_details), which showed every one of these IDs with
# a real submitted value next to it. Not guessed.
#
# PHONE FIELD UPDATE (8/16/2026): volunteers reported phone number wasn't
# showing up on the prefilled form. Root cause -- Microsoft Forms cannot
# prefill a Number-type (or Number-restricted) question via URL params at
# all, and "Phone number" had a Number restriction on it, so it was never
# actually prefillable despite being in this dict. Fixed by removing the
# Number restriction on the live form (now a plain Text question, still
# required). That restriction toggle regenerates the question's internal
# field ID, so the id below was updated to match. Before changing it,
# checked the downstream impact: the production Power Automate flow
# ("VS Absence UAT5 - MONTHLY") pulls phone via a hardcoded
# body/<fieldId> reference in its "Run script" action's ScriptParameters,
# and that reference already points at this same new id -- so no flow
# edit was needed. Verified end to end: generated a fresh prefilled link
# via Forms' own "Get Pre-filled URL" tool and confirmed the phone value
# actually lands in the field on the response page.
FIELD_IDS = {
    "side": "r5ac1c0153f1448d2b413d0eeada3707e",
    "first_name": "r14e0025bed3b401a88cfe69183b5f226",
    "last_name": "r20798edeb1a34ca3b118fec8580aa1fa",
    "phone": "r3d424cccd9824ac7af42124987e59a73",
    "one_or_multiple": "rece5a395a04143b0b25f0c1cad8159a8",
    "single_day": "r78b4d212a371440fbb6d259029ce4392",
    "first_day": "ra8b3f26882ee48c38d4ece35de5c45d7",
    "last_day": "r956fdb7ae48c499ca44a68378de36560",
    "part_of_day": "r363582402137452f8505b9ac5e71bd4f",
    "time_text": "r2904d870cd6a40299935fc2abd4c2223",
    "reason": "r6db6981619cf401a97f10c7980a7451b",
    # v2 (UAT only for now): the "Request type" choice question. Empty here
    # means the form has no such question, and the bot hides "Call back in".
    # The UAT environment supplies the id through FIELD_IDS_JSON.
    "request_type": "",
    # v2 confirmation (WP-A): the hidden "Reference code (filled
    # automatically)" question. Empty means no reference code is added to the
    # link and nothing about request tracking is active. Supplied through
    # FIELD_IDS_JSON, e.g. {"ref":"r..."}.
    "ref": "",
    # v2.8: the optional "Email for a confirmation" question. When set, the
    # bot fills it with the address the volunteer used last time.
    "email": "",
}

# Must match the option text on the form exactly.
REQUEST_CANCEL = "Call back in (cancel my absence)"
REQUEST_ABSENCE = "Report an absence"

# Optional override, e.g. FIELD_IDS_JSON='{"side":"r...","phone":"r..."}'.
# Only the keys given are replaced; unknown keys are rejected at startup so a
# typo can't silently send answers to the wrong question.
_field_override = os.environ.get("FIELD_IDS_JSON", "").strip()
if _field_override:
    _parsed = json.loads(_field_override)
    _unknown = set(_parsed) - set(FIELD_IDS)
    if _unknown:
        raise RuntimeError(f"FIELD_IDS_JSON has unknown keys: {sorted(_unknown)}")
    FIELD_IDS.update(_parsed)

# v2 confirmation + My absences (WP-A). All off unless their env is set.
FLOW_RESULT_SECRET = os.environ.get("FLOW_RESULT_SECRET", "").strip()
RESULT_FEED_URL = os.environ.get("RESULT_FEED_URL", "").strip()
SHOW_MY_ABSENCES = os.environ.get("SHOW_MY_ABSENCES", "").strip() == "1"
RECEIPT_LINK_HINT = os.environ.get("RECEIPT_LINK_HINT", "").strip() == "1"
RESULT_PATH = "/flow-result"
# GET variant for the Power Automate RSS connector ("List all RSS feed items"),
# the only standard connector that can reach a URL on this tenant. Independent
# of FLOW_RESULT_SECRET; the reference code in the URL is the capability.
FLOW_RESULT_RSS = os.environ.get("FLOW_RESULT_RSS", "").strip() == "1"
RSS_PATH = "/flow-result-rss"
_RSS_REF_RE = re.compile(r"^[A-Za-z0-9_-]{6,40}$")
_RSS_STATUSES = ("Applied", "NeedsReview", "Pending")
_RSS_KINDS = ("absence", "back_in")
FEED_POLL_SECONDS = 60
FEED_TIMEOUT_SECONDS = 10
MAX_REQUESTS_PER_USER = 30
RECEIPT_WINDOW = datetime.timedelta(hours=24)
# No reference code (v2.1). The flow reports the form's own answers
# (phone4, rid, kind, status, rows, first, last, part, time) and the bot finds
# the request by the last 4 digits of the volunteer's phone + kind + dates.
# When on, the reference-code question is never filled, even if FIELD_IDS
# still names one.
RESULT_MATCH_PHONE = os.environ.get("RESULT_MATCH_PHONE", "").strip() == "1"
_RSS_PHONE4_RE = re.compile(r"^[0-9]{4}$")
_RSS_RID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
MATCH_WINDOW = datetime.timedelta(hours=24)
# "Today or tomorrow" asks which part of the shift (v2.1). Off = Full day, as before.
TODAY_ASK_PART = os.environ.get("TODAY_ASK_PART", "").strip() == "1"
# Swap a shift (v2.2). Off unless SWAP_ENABLED=1. A swap is an absence for
# the shift given up, with the wanted shift written into the form's Reason
# so the coordinator email and the log carry it. A coordinator adds the new
# shift; nothing new is written to the schedule by the bot or the flow.
SWAP_ENABLED = os.environ.get("SWAP_ENABLED", "").strip() == "1"
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").strip().lstrip("@")
TRADE_WINDOW = datetime.timedelta(days=7)
# Swap approval (v2.5). A Telegram group of coordinators: the bot posts each
# swap there with Approve / Decline, and the volunteer only gets the form
# button after an approval. Group chat ids (negative numbers; send /chatid in
# the group to read one). SWAP_APPROVAL_CHAT_E / _I win over SWAP_APPROVAL_CHAT
# for that side. None set = no approval step (swap goes straight to the form).
def _chat_env(name):
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


SWAP_APPROVAL_CHATS = {
    "e": _chat_env("SWAP_APPROVAL_CHAT_E") or _chat_env("SWAP_APPROVAL_CHAT"),
    "i": _chat_env("SWAP_APPROVAL_CHAT_I") or _chat_env("SWAP_APPROVAL_CHAT"),
}
MAX_APPROVALS_PER_USER = 10
MAX_TRADES_PER_USER = 10
# Email confirmation (v2.8). The organisation's Microsoft 365 cannot email
# outside addresses, so the bot sends the confirmation itself over HTTPS.
# Off until a provider is configured:
#   Resend:    RESEND_API_KEY + EMAIL_FROM ("Name <address@your-domain>")
#   Gmail API: GMAIL_CLIENT_ID + GMAIL_CLIENT_SECRET + GMAIL_REFRESH_TOKEN + EMAIL_FROM
# EMAIL_ONLY_TO: optional comma list; when set, only those addresses get mail
# (for testing). EMAIL_REPLY_TO: optional. EMAIL_DAILY_CAP: default 80.
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
GMAIL_CLIENT_ID = os.environ.get("GMAIL_CLIENT_ID", "").strip()
GMAIL_CLIENT_SECRET = os.environ.get("GMAIL_CLIENT_SECRET", "").strip()
GMAIL_REFRESH_TOKEN = os.environ.get("GMAIL_REFRESH_TOKEN", "").strip()
EMAIL_FROM = os.environ.get("EMAIL_FROM", "").strip()
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO", "").strip()
EMAIL_ONLY_TO = {a.strip().lower() for a in os.environ.get("EMAIL_ONLY_TO", "").split(",") if a.strip()}
try:
    EMAIL_DAILY_CAP = int(os.environ.get("EMAIL_DAILY_CAP", "80"))
except ValueError:
    EMAIL_DAILY_CAP = 80
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}$")
# Rapid double taps on the same button are ignored within this many seconds.
DOUBLE_TAP_SECONDS = 3.0

SIDE_LABELS = {"e": "E-Side (Bhaiyo)", "i": "I-Side (Bheno)"}
PART_LABELS = {
    "full": "Full day",
    "am": "AM only",
    "pm": "PM only",
    "after": "Available after a time",
}


def _derived(purpose: str) -> str:
    return hmac.new(BOT_TOKEN.encode(), purpose.encode(), hashlib.sha256).hexdigest()[:32]


URL_PATH = "/tg/" + _derived("path-v2") if BOT_TOKEN else "/tg/unconfigured"
SECRET_TOKEN = _derived("secret-v2") if BOT_TOKEN else ""

# --------------------------------------------------------------------------
# Per-user state -- in memory, mirrored to disk (see module docstring)
# --------------------------------------------------------------------------

# users[chat_id] = {
#   "mode": "A" | "B",
#   "phone": str, "side": "e"|"i", "first_name": str, "last_name": str,
#   "step": str,                # current question we're waiting on
#   "answers": {...},           # in-progress absence report
# }
users: dict = {}
_lock = threading.Lock()

# Mount a Railway Volume at this path and the JSON file below survives a
# container restart/sleep-wake cycle. Without a Volume attached, DATA_DIR
# just points at ordinary (ephemeral) container disk -- saving still works
# for as long as that particular container is alive, but a fresh container
# starts from an empty file again, same as the old memory-only behavior.
DATA_DIR = os.environ.get("DATA_DIR", "/data")
STATE_FILE = os.path.join(DATA_DIR, "users.json")


def load_users() -> None:
    global users
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        with _lock:
            users = {int(k): v for k, v in raw.items()}
            for _u in users.values():
                tidy_name(_u)
        rebuild_ref_index()
        logger.info("Loaded %d saved user(s) from %s", len(users), STATE_FILE)
    except FileNotFoundError:
        logger.info("No saved state file at %s yet -- starting fresh.", STATE_FILE)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to load saved state from %s: %s", STATE_FILE, exc)


def save_users() -> None:
    """Best-effort, atomic (write-temp-then-rename) snapshot of `users` to
    disk. Called after every update is processed. Never raises -- a save
    failure should not take the bot down mid-conversation."""
    try:
        # _req_lock too: flow results can arrive on another thread.
        with _req_lock, _lock:
            snapshot = json.dumps({str(k): v for k, v in users.items()})
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp_path = STATE_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(snapshot)
        os.replace(tmp_path, STATE_FILE)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to save state to %s: %s", STATE_FILE, exc)


# Reference code -> chat id, for matching flow results back to a volunteer.
# Not saved separately: rebuilt from each user's "requests" list on load, so
# the state file keeps its existing shape ({chat_id: user}).
_ref_index: dict = {}
# Trade code -> chat id of the volunteer who offered it (rebuilt on load).
_trade_index: dict = {}
# Approval id -> chat id of the volunteer who asked (rebuilt on load).
_appr_index: dict = {}
_req_lock = threading.RLock()


def rebuild_ref_index() -> None:
    with _req_lock:
        _ref_index.clear()
        for chat_id, u in users.items():
            for r in u.get("requests") or []:
                if r.get("ref"):
                    _ref_index[r["ref"]] = chat_id
        _appr_index.clear()
        for chat_id, u in users.items():
            for aid in (u.get("approvals") or {}):
                _appr_index[aid] = chat_id
        _trade_index.clear()
        for chat_id, u in users.items():
            for code in (u.get("trades") or {}):
                _trade_index[code] = chat_id


def get_user(chat_id) -> dict:
    with _lock:
        return users.setdefault(chat_id, {"mode": "A"})


def _range_start(u: dict):
    """First day of a range being picked, as a date (None if not set)."""
    raw = u.get("_range_start")
    if not raw:
        return None
    if isinstance(raw, datetime.date):
        return raw
    try:
        return datetime.date.fromisoformat(str(raw))
    except ValueError:
        return None


def reset_answers(u: dict) -> None:
    u["step"] = "entry"
    u["answers"] = {}
    u.pop("_cancel", None)
    u.pop("_cancels", None)
    u.pop("_change", None)
    u.pop("_change_summary", None)
    u.pop("_swap", None)
    u.pop("_undo", None)
    u.pop("_trade", None)
    u.pop("_range_start", None)
    u.pop("cal_year", None)
    u.pop("cal_month", None)


def _clean_name(text: str) -> str:
    """Trim, collapse spaces, and fix all-lowercase / ALL-CAPS typing."""
    text = " ".join(str(text or "").replace(",", " ").split())[:60]
    if text and (text.islower() or text.isupper()):
        text = text.title()
    return text


def split_full_name(text: str):
    """'Himani Patel' -> ('Himani', 'Patel'); one word -> (word, '')."""
    words = _clean_name(text).split()
    if not words:
        return "", ""
    if len(words) == 1:
        return words[0], ""
    return " ".join(words[:-1]), words[-1]


def last_name_from(text: str, first: str) -> str:
    """Last name out of whatever was typed at 'your last name?'. Someone who
    types their full name again ('Himani Patel') still ends up as 'Patel'."""
    words = _clean_name(text).split()
    first_words = _clean_name(first).casefold().split()
    if len(words) > len(first_words) and [w.casefold() for w in words[:len(first_words)]] == first_words:
        words = words[len(first_words):]
    return " ".join(words)


def tidy_name(u: dict) -> bool:
    """Repair a doubled last name saved by the old two-question flow
    ('Himani Patel' + 'Patel' -> 'Himani' + 'Patel'). True when changed."""
    first, last = _clean_name(u.get("first_name")), _clean_name(u.get("last_name"))
    words = first.split()
    if last and len(words) >= 2 and words[-1].casefold() == last.casefold():
        u["first_name"], u["last_name"] = " ".join(words[:-1]), last
        return True
    return False


def ask_full_name(chat_id, u: dict) -> None:
    u["step"] = "full_name"
    send_message(chat_id, "Please type your <b>full name</b> (first and last) in one message.\n"
                          "Example: <i>Himani Patel</i>")


def ask_name_check(chat_id, u: dict, first: str, last: str) -> None:
    """Show the name back before saving it, with a one-tap way to redo it."""
    u["_guess_first"], u["_guess_last"] = first, last
    u["step"] = "name_check"
    send_message(
        chat_id,
        f"First name: <b>{html.escape(first, quote=False)}</b>\n"
        f"Last name: <b>{html.escape(last, quote=False)}</b>\n\nIs that right?",
        kb([[("✅ Yes", "name:yes")], [("✏️ No, type it again", "name:no")]]),
    )


def has_profile(u: dict) -> bool:
    return bool(u.get("phone") and u.get("side") and u.get("first_name"))


def needs_last_name(u: dict) -> bool:
    # Profiles saved before the 8/28/2026 last-name fix can have an empty
    # last name (Telegram profile had no last name and the old confirm step
    # accepted it). Matching is phone-first so nothing broke downstream, but
    # the form's required Last Name field arrived blank. Self-heal: the next
    # time such a volunteer starts a report, ask once, save, move on.
    return has_profile(u) and not (u.get("last_name") or "").strip()


def prompt_last_name_heal(chat_id, u: dict) -> None:
    u["step"] = "last_name_typed"
    u["_guess_first"] = u.get("first_name", "")
    send_message(
        chat_id,
        "One quick thing first -- we only have your first name "
        f"(<b>{u.get('first_name', '')}</b>) on file. What's your <b>last name</b>?",
    )


# --------------------------------------------------------------------------
# Telegram API helpers
# --------------------------------------------------------------------------


def call(method: str, payload: dict, timeout: int = 15) -> dict:
    req = urllib.request.Request(
        f"{API}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read()
        logger.error("%s failed: HTTP %s %s", method, exc.code, body[:400])
        try:
            parsed = json.loads(body.decode())
            if isinstance(parsed, dict) and parsed.get("ok") is False:
                return parsed
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        logger.error("%s failed: %s", method, exc)
    return {}


def ensure_webhook() -> None:
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is not set.")
        return
    if not PUBLIC_DOMAIN:
        logger.error("No public domain -- generate one in Railway, then redeploy.")
        return
    wanted = f"https://{PUBLIC_DOMAIN}{URL_PATH}"
    info = call("getWebhookInfo", {}).get("result", {})
    if info.get("url") == wanted:
        logger.info("Webhook already correct: %s", wanted)
        return
    result = call(
        "setWebhook",
        {
            "url": wanted,
            "secret_token": SECRET_TOKEN,
            "allowed_updates": ["message", "callback_query"],
            "max_connections": 10,
        },
    )
    logger.info("setWebhook -> %s", result.get("ok"))


# UAT only: the test rosters cover fixed past months, and the bot never lets a
# volunteer pick a date before "today". Setting TEST_TODAY=YYYY-MM-DD makes the
# bot treat that day as today (calendar floor, Today/Tomorrow buttons, typed
# shortcuts). Unset -- as on the live bot -- it is always the real date.
_TEST_TODAY_RAW = os.environ.get("TEST_TODAY", "").strip()
_TEST_TODAY = datetime.date.fromisoformat(_TEST_TODAY_RAW) if _TEST_TODAY_RAW else None


def _eastern_now() -> "datetime.datetime":
    """Current time in US Eastern. The server clock is UTC, so date.today()
    rolled over to tomorrow at 7 or 8 PM ET. Uses zoneinfo when the image has
    tz data; otherwise applies the US DST rule by hand (2nd Sunday of March
    to 1st Sunday of November, 2 AM local)."""
    utc_now = datetime.datetime.now(datetime.timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        return utc_now.astimezone(ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001 -- no tz database in the image
        return _eastern_by_rule(utc_now)


def _eastern_by_rule(utc_now: "datetime.datetime") -> "datetime.datetime":
    y = utc_now.year

    def nth_sunday(month, n):
        d = datetime.date(y, month, 1)
        d += datetime.timedelta(days=(6 - d.weekday()) % 7)
        return d + datetime.timedelta(weeks=n - 1)

    # DST starts 2 AM EST (= 07:00 UTC), ends 2 AM EDT (= 06:00 UTC).
    start = datetime.datetime.combine(nth_sunday(3, 2), datetime.time(7), datetime.timezone.utc)
    end = datetime.datetime.combine(nth_sunday(11, 1), datetime.time(6), datetime.timezone.utc)
    offset = -4 if start <= utc_now < end else -5
    return utc_now.astimezone(datetime.timezone(datetime.timedelta(hours=offset)))


def _today() -> "datetime.date":
    return _TEST_TODAY or _eastern_now().date()


def _tag(text):
    return f"<b>[{ENV_LABEL}]</b> {text}" if ENV_LABEL else text


def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": _tag(text), "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    call("sendMessage", payload)


def answer_callback(callback_id, text=None):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    call("answerCallbackQuery", payload)


def edit_markup(chat_id, message_id, reply_markup):
    call(
        "editMessageReplyMarkup",
        {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup},
    )


def edit_message(chat_id, message_id, text, reply_markup=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": _tag(text),
        "parse_mode": "HTML",
        "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
    }
    call("editMessageText", payload)


def kb(rows):
    """rows: list of lists of (label, callback_data) tuples."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row] for row in rows
        ]
    }


def contact_kb():
    return {
        "keyboard": [[{"text": "📱 Share my phone number", "request_contact": True}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    }


def remove_kb():
    return {"remove_keyboard": True}


_WEEKDAY_HEADERS = ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"]
_MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def _fmt_date(d: "datetime.date") -> str:
    return f"{d.month}/{d.day}/{d.year}"


def _nice(d) -> str:
    """Date as people say it: 'Wed, Nov 25'. Accepts a date or the M/D/YYYY
    text stored in answers. The year is added only when it is not this year."""
    if isinstance(d, str):
        try:
            m, day, y = (int(x) for x in d.split("/"))
            d = datetime.date(y, m, day)
        except ValueError:
            return d
    text = f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"
    return text if d.year == _today().year else f"{text}, {d.year}"


def _shift_month(year: int, month: int, delta: int):
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def build_calendar_kb(year: int, month: int, min_date: "datetime.date | None" = None):
    """
    Flight-picker-style date grid as an inline keyboard. Days before today
    (or before min_date, for the "last day" of a range -- so you can't pick
    an end date earlier than the start date) render as a disabled '·12'
    label with a no-op callback; everything else is tappable.
    """
    weeks = calendar.Calendar(firstweekday=6).monthdayscalendar(year, month)
    today = _today()
    floor = max(today, min_date) if min_date else today

    prev_y, prev_m = _shift_month(year, month, -1)
    next_y, next_m = _shift_month(year, month, 1)
    can_go_prev = (year, month) > (floor.year, floor.month)

    rows = [
        [
            ("‹", f"cal:nav:{prev_y}-{prev_m:02d}") if can_go_prev else (" ", "cal:noop"),
            (f"{_MONTH_NAMES[month - 1]} {year}", "cal:noop"),
            ("›", f"cal:nav:{next_y}-{next_m:02d}"),
        ],
        [(w, "cal:noop") for w in _WEEKDAY_HEADERS],
    ]
    for week in weeks:
        row = []
        for day in week:
            if day == 0:
                row.append((" ", "cal:noop"))
                continue
            d = datetime.date(year, month, day)
            if d < floor:
                row.append((f"·{day}", "cal:noop"))
            else:
                row.append((str(day), f"cal:pick:{d.isoformat()}"))
        rows.append(row)
    return kb(rows)


# --------------------------------------------------------------------------
# Conversation
# --------------------------------------------------------------------------

GREETING = (
    "Jai Swaminarayan! I'll help you report an absence -- a few quick taps, "
    "no form to hunt down.\n\nFirst, can I grab your phone number? Tap the "
    "button below (it just shares the number already on your Telegram "
    "account -- nothing typed, nothing that can go to the wrong person)."
)


def start_profile(chat_id):
    send_message(chat_id, GREETING, contact_kb())


def ask_side(chat_id):
    send_message(
        chat_id,
        "Which side are you on?",
        kb([[("E-Side (Bhaiyo)", "side:e"), ("I-Side (Bheno)", "side:i")]]),
    )


def ask_name_confirm(chat_id, guess_first, guess_last):
    if guess_first:
        send_message(
            chat_id,
            f"We have you as <b>{guess_first} {guess_last}</b> from Telegram -- is that right?",
            kb([[("Yes, that's me", "name:yes"), ("No, let me type it", "name:no")]]),
        )
    else:
        send_message(chat_id, "What's your first name?")


def ask_last_name_only(chat_id, guess_first):
    # Telegram profiles often carry only a first name (reported 8/28/2026:
    # "Sanjiv", no last name). The old flow showed "We have you as Sanjiv --
    # right?", the volunteer tapped Yes, and an EMPTY last name was saved --
    # which left the form's required Last Name field blank, forcing them to
    # type it there. Now a first-name-only profile lands here instead: keep
    # the first name, ask just for the last name.
    send_message(
        chat_id,
        f"Telegram has your first name as <b>{guess_first}</b>. What's your "
        "<b>last name</b>? (Type it below -- or tap the button to enter your "
        "full name instead.)",
        kb([[("Let me type my full name", "name:no")]]),
    )


def cancel_enabled() -> bool:
    return bool(FIELD_IDS.get("request_type"))


MENU_SICK = "🤒 I can't come today or tomorrow"
MENU_PLANNED = "📅 I'll be away on a later date"
MENU_CANCEL = "↩️ I can come (cancel absence)"
MENU_MINE = "🗓 My absences"
MENU_SWAP = "🔁 Swap my shift"
LATEST_CHANGE = "✏️ Change it"
LATEST_CANCEL = "↩️ Cancel it"
LATEST_UNDO = "🤒 Undo, I can't come"
BACK_IN_LABELS = {
    "sent": "Sent",
    "applied": "You're back on the schedule",
    "pending": "Waiting for that month's schedule",
    "review": "A coordinator is checking",
}


def latest_back_in(u: dict) -> "dict | None":
    """Newest upcoming call-back-in that was actually submitted (v2.3)."""
    today = _today()
    recs = []
    for r in u.get("requests") or []:
        if r.get("kind") != "back_in" or r.get("status") not in BACK_IN_LABELS:
            continue
        try:
            if datetime.date.fromisoformat(r.get("last", "")) < today:
                continue
        except ValueError:
            continue
        recs.append(r)
    return recs[-1] if recs else None


def start_undo_cancel(chat_id, u: dict, ref: str) -> None:
    """Undo a cancel: report the same absence again, dates already filled in.
    ref is a call-back-in, or an absence that shows as Cancelled."""
    rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
    if not rec:
        _back_to_menu(chat_id, u)
        return
    absence = rec if rec.get("kind") == "absence" else next(
        (r for r in u.get("requests") or [] if r.get("ref") == rec.get("cancels")), None)
    try:
        first = datetime.date.fromisoformat(rec["first"])
        last = datetime.date.fromisoformat(rec["last"])
    except (KeyError, TypeError, ValueError):
        _back_to_menu(chat_id, u)
        return
    first = max(first, _today())
    if last < first:
        _back_to_menu(chat_id, u)
        return
    reset_answers(u)
    if first == last:
        part = (absence or {}).get("part_of_day") or PART_LABELS["full"]
        if part not in (PART_LABELS["full"], PART_LABELS["am"], PART_LABELS["pm"]):
            part = PART_LABELS["full"]
        u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(first),
                        "part_of_day": part, "reason": ""}
    else:
        u["answers"] = {"one_or_multiple": "Multiple days", "first_day": _fmt_date(first),
                        "last_day": _fmt_date(last), "part_of_day": "", "reason": ""}
    u["_undo"] = True
    u["step"] = "confirm"
    ask_confirm(chat_id, u)


def latest_absence(u: dict) -> "dict | None":
    """Newest upcoming absence reported through the bot (same data as My
    absences), not cancelled. None when there is none."""
    recs = [r for r in upcoming_absences(u, limit=None) if r.get("status") != "cancelled"]
    if not recs:
        return None
    return max(recs, key=lambda r: r.get("created", ""))


def ask_entry_choice(chat_id):
    u = get_user(chat_id)
    pending = u.pop("_pending_trade", None)
    if pending and SWAP_ENABLED:
        # Came in through a trade link before having a profile.
        show_trade_offer(chat_id, u, pending)
        return
    rows = []
    latest_line = ""
    waiting_line = ""
    if SWAP_ENABLED:
        for aid, rec in pending_swaps(u):
            waiting_line += (f"⏳ Waiting for a coordinator: swap {_shift_text(rec['give_day'], rec['give_part'])}"
                             f" → {html.escape(rec.get('instead', ''), quote=False)}\n")
            rows.append([(f"✖️ Withdraw swap · {_nice(rec['give_day'])}", f"swdrop:{aid}")])
    latest = latest_absence(u)
    back = latest_back_in(u)
    _reqs = u.get("requests") or []
    # Newest = later in the list (timestamps only go down to the second).
    if back is not None and (latest is None or _reqs.index(back) > _reqs.index(latest)):
        # The newest thing they did was a cancel: show that, with a way back.
        latest = None
        latest_line = (
            f"Your latest: coming in on {html.escape(back.get('summary', ''), quote=False)}"
            f" · {BACK_IN_LABELS[back['status']]}\n"
        )
        rows.append([(LATEST_UNDO, f"latest:undo:{back['ref']}")])
    if latest is not None:
        latest_line = (
            f"Your latest: {html.escape(latest.get('summary', ''), quote=False)}"
            f" · {MY_STATUS_LABELS[latest['status']]}\n"
        )
        if cancel_enabled():
            rows.append([(LATEST_CHANGE, f"latest:change:{latest['ref']}"),
                         (LATEST_CANCEL, f"latest:cancel:{latest['ref']}")])
    rows += [
        [(MENU_SICK, "entry:sick")],
        [(MENU_PLANNED, "entry:planned")],
    ]
    if SWAP_ENABLED:
        rows.append([(MENU_SWAP, "entry:swap")])
    if cancel_enabled():
        rows.append([(MENU_CANCEL, "entry:cancel")])
    if SHOW_MY_ABSENCES:
        rows.append([(MENU_MINE, "mine:list")])
    who = ""
    if u.get("first_name") and u.get("side") in SIDE_LABELS:
        name = html.escape(f"{u['first_name']} {u.get('last_name', '')}".strip(), quote=False)
        who = f"\n<i>Reporting as {name}, {SIDE_LABELS[u['side']]}. Not you? Send /profile</i>"
    note = f"\n<i>Test mode: today is treated as {_TEST_TODAY.strftime('%a %b %d, %Y')}.</i>" if _TEST_TODAY else ""
    send_message(chat_id, waiting_line + latest_line + "What do you need to do?" + who + note, kb(rows))


def ask_cancel_start(chat_id):
    send_message(
        chat_id,
        "Glad you can make it! Are you coming back in for one day, or multiple days?",
        kb([[("Just one day", "days:one"), ("Multiple days", "days:multi")]]),
    )


def after_single_day(chat_id, u):
    """Absence: ask part of day. Call back in: whole day, straight to confirm."""
    if u.get("_cancel"):
        u["answers"]["part_of_day"] = PART_LABELS["full"]
        u["answers"]["reason"] = ""
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
    else:
        u["step"] = "part_of_day"
        ask_part_of_day(chat_id)


def after_dates(chat_id, u):
    """Absence: ask for a reason. Call back in: no reason needed."""
    if u.get("_cancel"):
        u["answers"]["reason"] = ""
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
    else:
        u["step"] = "reason"
        ask_reason(chat_id)


def ask_sick_day(chat_id, u):
    u["answers"] = {}
    u.pop("_range_start", None)
    u["step"] = "sickday"
    send_message(chat_id, "When?", kb([[("Today", "sickday:today"), ("Tomorrow", "sickday:tomorrow")]]))


def ask_today_part(chat_id):
    send_message(
        chat_id,
        "Which part?",
        kb([[("My whole shift", "sickpart:full")], [("Only AM", "sickpart:am"), ("Only PM", "sickpart:pm")]]),
    )


def ask_reason_quick(chat_id):
    send_message(
        chat_id,
        "Quick reason? (optional)",
        kb(
            [
                [("Sick", "reasonquick:Sick"), ("Family emergency", "reasonquick:Family emergency")],
                [("Car trouble", "reasonquick:Car trouble"), ("Other", "reasonquick:other")],
                [("Skip", "reasonquick:")],
            ]
        ),
    )


_QUICK_ABSENCE_TRIGGERS = (
    "sick", "calling out", "call out", "won't be in", "wont be in",
    "can't come in", "cant come in", "not coming in", "absent",
)


def try_quick_absence(text: str) -> "datetime.date | None":
    """
    Parses free-typed messages like "sick today" or "calling out tomorrow"
    into a date, so a volunteer can skip straight to the confirm screen
    without touching a single button. Only ever consulted when there's no
    step in progress (see handle_text) -- it never intercepts an answer to
    an actual question. See FAST-TRACKING SICK-DAY CALL-OUTS in the module
    docstring.
    """
    t = text.lower()
    if "tomorrow" in t:
        day = _today() + datetime.timedelta(days=1)
    elif "today" in t:
        day = _today()
    else:
        return None
    if not any(k in t for k in _QUICK_ABSENCE_TRIGGERS):
        return None
    return day


def ask_absence_start(chat_id):
    send_message(
        chat_id,
        "One day, or multiple days?",
        kb([[("Just one day", "days:one"), ("Multiple days", "days:multi")]]),
    )


def ask_single_day(chat_id, u):
    today = _today()
    u["cal_year"], u["cal_month"] = today.year, today.month
    send_message(
        chat_id,
        ("Which day are you coming back in for? Tap a date:" if u.get("_cancel") else "Which day will you be away? Tap a date:"),
        build_calendar_kb(today.year, today.month),
    )


def ask_first_day(chat_id, u):
    today = _today()
    u["cal_year"], u["cal_month"] = today.year, today.month
    u.pop("_range_start", None)
    send_message(
        chat_id,
        ("What's the first day you're coming back in for? Tap a date:" if u.get("_cancel") else "What's the first day you'll be away? Tap a date:"),
        build_calendar_kb(today.year, today.month),
    )


def ask_last_day(chat_id, u, min_date=None):
    if min_date:
        year, month = min_date.year, min_date.month
    else:
        today = _today()
        year, month = today.year, today.month
    u["cal_year"], u["cal_month"] = year, month
    label = f" (on or after {_nice(min_date)})" if min_date else ""
    send_message(
        chat_id,
        f"And the last day?{label} Tap a date:",
        build_calendar_kb(year, month, min_date=min_date),
    )


def ask_part_of_day(chat_id):
    send_message(
        chat_id,
        "What part of the day?",
        kb(
            [
                [("Full day", "part:full"), ("AM only", "part:am")],
                [("PM only", "part:pm"), ("Available after a time", "part:after")],
            ]
        ),
    )


def ask_time_text(chat_id):
    send_message(chat_id, "What time will you be available after? (e.g. 6pm)")


def ask_reason(chat_id):
    send_message(
        chat_id,
        "Reason for the absence? (Optional -- <b>Type</b> it in below, or tap "
        "Skip if you'd rather not say.)",
        kb([[("Skip", "reason:skip")]]),
    )


def summary_text(u: dict) -> str:
    a = u["answers"]
    side_label = SIDE_LABELS[u["side"]]
    one = a["one_or_multiple"] == "Just one day"
    dates = _nice(a["single_day"]) if one else f"{_nice(a['first_day'])} to {_nice(a['last_day'])}"
    who = f"{html.escape(u['first_name'], quote=False)} {html.escape(u['last_name'], quote=False)} · {side_label}"
    if u.get("_cancel"):
        return (
            f"<b>Calling back in</b>\n"
            f"{who}\n"
            f"📅 {dates}\n\n"
            f"You'll be marked available again for {'that day' if one else 'those days'}."
        )
    part = a.get("part_of_day") or ""
    if part == PART_LABELS["after"]:
        part = f"Available from {html.escape(a.get('time_text', ''), quote=False)}"
    when = f"{dates} · {part}" if part else dates
    if u.get("_swap", {}).get("instead"):
        sw = u["_swap"]
        return (
            f"<b>{'Trading a shift' if sw.get('kind') == 'trade' else 'Swapping a shift'}</b>\n"
            f"{who}\n"
            f"➖ Giving up: {when}\n"
            f"➕ Instead: {html.escape(sw['instead'], quote=False)}\n\n"
            + (f"Approved by {html.escape(sw['by'], quote=False)}. Submitting marks you off the shift "
               "you're giving up, and a coordinator adds you to the new one."
               if sw.get("by") else
               "You'll be marked off the shift you're giving up. A coordinator "
               "confirms the new one.")
        )
    reason = a.get("reason") or ""
    reason_line = f"📝 {html.escape(reason, quote=False)}\n" if reason else ""
    mode_line = "\nMode: Direct submit" if u.get("mode") == "B" else ""
    return (
        f"<b>Reporting an absence</b>\n"
        f"{who}\n"
        f"📅 {when}\n"
        f"{reason_line}"
        f"{mode_line}"
    ).rstrip()


def ask_confirm(chat_id, u):
    if u.get("mode") == "B":
        send_message(
            chat_id,
            summary_text(u),
            kb([[("Submit ➜", "confirm:yes"), ("Start over", "confirm:no")]]),
        )
        return
    # Prefilled-link mode: the button opens the form directly, so there is no
    # separate "here is your link" message to find and tap.
    ref = new_request(chat_id, u)
    rows = [[{"text": "✅ Open form to submit", "url": build_prefill_url(u, ref)}]]
    step_line = ""
    if u.get("_undo"):
        step_line = "<b>Undoing your cancel:</b> this marks you off again.\n\n"
    if u.get("_change"):
        # "Change it": step 1 cancels the old request, step 2 reports new dates.
        old = html.escape(u.get("_change_summary", ""), quote=False)
        step_line = (
            f"<b>Step 1 of 2:</b> cancel {old}. After you submit, tap "
            "<b>Report the new dates</b>.\n\n"
        )
        rows.append([{"text": "Report the new dates", "callback_data": "change:new"}])
    rows.append([{"text": "Start over", "callback_data": "confirm:no"}])
    markup = {"inline_keyboard": rows}
    hint = ""
    if RECEIPT_LINK_HINT and ref:
        # Telegram cannot show text below a button, so this is the message's
        # last line, which sits right above the button.
        hint = "\n<i>After Submit, tap Back to Telegram on the thank-you page to get a receipt.</i>"
    send_message(
        chat_id,
        step_line
        + summary_text(u)
        + "\n\n<b>Last step:</b> tap the button, check the form, then press "
        "<b>Submit</b> in the form. Nothing is sent until you do."
        "\n<i>If the form asks about a previous draft, tap New draft.</i>"
        + hint,
        markup,
    )


# --------------------------------------------------------------------------
# Submission
# --------------------------------------------------------------------------


def _choice(value: str) -> str:
    """
    Confirmed 8/15/2026 against the live form: Microsoft Forms prefill
    only accepts a plain string for text/date questions, but a
    CHOICE question (radio buttons -- Side, One/Multiple days, Part of
    day) needs its value wrapped as a JSON string, i.e. literal quote
    characters around it, before URL-encoding. Skip this and the radio
    button silently stays unselected -- checked by generating a link with
    Microsoft's own "Get Pre-filled Link" tool and diffing it against a
    naive attempt.
    """
    return json.dumps(value)


def build_prefill_url(u: dict, ref: "str | None" = None) -> str:
    a = u["answers"]
    params = {
        FIELD_IDS["side"]: _choice(SIDE_LABELS[u["side"]]),
        FIELD_IDS["first_name"]: u["first_name"],
        FIELD_IDS["last_name"]: u["last_name"],
        # Phone number: prefillable as of 8/16/2026 (see FIELD_IDS note
        # above) now that the question is plain Text instead of
        # Number-restricted.
        FIELD_IDS["phone"]: u["phone"],
        FIELD_IDS["one_or_multiple"]: _choice(a["one_or_multiple"]),
    }
    if a["one_or_multiple"] == "Just one day":
        params[FIELD_IDS["single_day"]] = a["single_day"]
        # Part of day only exists as a question on the single-day branch --
        # confirmed 8/15/2026 (see handle_text). Leave it out entirely for
        # multi-day submissions rather than sending an answer to a question
        # that was never shown.
        if a.get("part_of_day"):
            params[FIELD_IDS["part_of_day"]] = _choice(a["part_of_day"])
        if a.get("part_of_day") == PART_LABELS["after"]:
            params[FIELD_IDS["time_text"]] = a.get("time_text", "")
    else:
        params[FIELD_IDS["first_day"]] = a["first_day"]
        params[FIELD_IDS["last_day"]] = a["last_day"]
    if a.get("reason"):
        params[FIELD_IDS["reason"]] = a["reason"]
    if FIELD_IDS.get("email") and clean_email(u.get("email")):
        params[FIELD_IDS["email"]] = u["email"]
    if cancel_enabled():
        # Always say which it is, so the form's first question is never blank.
        params[FIELD_IDS["request_type"]] = _choice(REQUEST_CANCEL if u.get("_cancel") else REQUEST_ABSENCE)
    if ref and ref_enabled() and not RESULT_MATCH_PHONE:
        # Hidden helper: plain text question, never shown in Telegram.
        params[FIELD_IDS["ref"]] = ref
    # quote_via=quote (not the default quote_plus) is required: this form
    # only recognizes %20 for spaces inside a prefill value, not '+'.
    # Confirmed 8/15/2026 -- a '+'-encoded link left every choice question
    # unanswered even though the URL looked identical apart from that.
    return FORM_BASE_URL + "&" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


# --------------------------------------------------------------------------
# v2 confirmation: reference codes, receipts, flow results (WP-A)
# --------------------------------------------------------------------------
#
# When FIELD_IDS has a "ref" question id, every pre-filled link carries a
# random 10-character reference code, and the bot keeps a small record of the
# request under that code (users[chat]["requests"], newest last, max 30). The
# code itself is never shown in Telegram.
#
# Record statuses: opened (link made) -> sent (volunteer came back through the
# thank-you page, /start sent) -> applied | pending | review (flow result),
# and an absence becomes cancelled when a call-back-in started from
# My absences comes back Applied.

_RESULT_STATUS = {"applied": "Applied", "needsreview": "NeedsReview", "pending": "Pending"}
_STATUS_AFTER_RESULT = {"Applied": "applied", "NeedsReview": "review", "Pending": "pending"}
_PART_SHORT = {
    PART_LABELS["full"]: "Full day",
    PART_LABELS["am"]: "AM",
    PART_LABELS["pm"]: "PM",
}
MY_STATUS_LABELS = {
    "sent": "Sent",
    "applied": "On the schedule",
    "pending": "Waiting for that month's schedule",
    "review": "A coordinator is checking",
    "cancelled": "Cancelled",
}


def ref_enabled() -> bool:
    return bool(FIELD_IDS.get("ref"))


def tracking_enabled() -> bool:
    """Requests are remembered (receipts, results, My absences). With
    RESULT_MATCH_PHONE the internal code stays in the bot and never goes on
    the form."""
    return ref_enabled() or RESULT_MATCH_PHONE


def _parse_mdy(text) -> "datetime.date | None":
    try:
        m, d, y = (int(x) for x in str(text).split("/"))
        return datetime.date(y, m, d)
    except (TypeError, ValueError):
        return None


def _utcnow() -> "datetime.datetime":
    return datetime.datetime.now(datetime.timezone.utc)


def _new_ref() -> str:
    while True:
        ref = secrets.token_urlsafe(8)[:10]
        if ref not in _ref_index:
            return ref


def request_summary(u: dict) -> str:
    """One line, e.g. 'Sat, Dec 20 · AM' or 'Sat, Dec 20 to Tue, Dec 23'."""
    a = u.get("answers") or {}
    if a.get("one_or_multiple") == "Just one day":
        text = _nice(a.get("single_day", ""))
        if not u.get("_cancel"):
            part = a.get("part_of_day") or ""
            if part == PART_LABELS["after"]:
                short = f"after {a.get('time_text', '').strip()}".strip()
            else:
                short = _PART_SHORT.get(part, part)
            if short:
                text = f"{text} · {short}"
        return text
    return f"{_nice(a.get('first_day', ''))} to {_nice(a.get('last_day', ''))}"


def new_request(chat_id, u: dict) -> "str | None":
    """Make a reference code and remember the request. None when tracking is
    off (no reference question and no RESULT_MATCH_PHONE): nothing is stored."""
    if not tracking_enabled():
        return None
    a = u.get("answers") or {}
    one = a.get("one_or_multiple") == "Just one day"
    first = _parse_mdy(a.get("single_day") if one else a.get("first_day"))
    last = _parse_mdy(a.get("single_day") if one else a.get("last_day"))
    with _req_lock:
        ref = _new_ref()
        rec = {
            "ref": ref,
            "kind": "back_in" if u.get("_cancel") else "absence",
            "one_or_multiple": a.get("one_or_multiple", ""),
            "single_day": a.get("single_day", "") if one else "",
            "first_day": "" if one else a.get("first_day", ""),
            "last_day": "" if one else a.get("last_day", ""),
            "part_of_day": a.get("part_of_day", "") or "",
            "time_text": a.get("time_text", "") or "",
            "first": first.isoformat() if first else "",
            "last": last.isoformat() if last else "",
            "summary": request_summary(u),
            "created": _utcnow().isoformat(timespec="seconds"),
            "status": "opened",
            "seen": [],
        }
        if u.get("_cancel") and u.get("_cancels"):
            rec["cancels"] = u["_cancels"]
        if not u.get("_cancel") and u.get("_swap", {}).get("instead"):
            rec["swap"] = u["_swap"]["instead"]
            if u["_swap"].get("group"):
                rec["swap_group"] = u["_swap"]["group"]
                rec["swap_who"] = f"{_full_name(u)} · {SIDE_LABELS.get(u.get('side'), '')}"
        reqs = u.setdefault("requests", [])
        reqs.append(rec)
        _ref_index[ref] = chat_id
        while len(reqs) > MAX_REQUESTS_PER_USER:
            # Drop the oldest never-sent link first, else the oldest record.
            idx = next((i for i, r in enumerate(reqs) if r.get("status") == "opened"), 0)
            dropped = reqs.pop(idx)
            _ref_index.pop(dropped.get("ref"), None)
    return ref


def _created(rec) -> "datetime.datetime | None":
    try:
        dt = datetime.datetime.fromisoformat(rec.get("created", ""))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def mark_latest_sent(u: dict) -> "dict | None":
    """/start sent: the newest 'opened' request under 24 h old becomes 'sent'."""
    now = _utcnow()
    with _req_lock:
        for rec in reversed(u.get("requests") or []):
            if rec.get("status") != "opened":
                continue
            created = _created(rec)
            if created and now - created <= RECEIPT_WINDOW:
                rec["status"] = "sent"
                return rec
            return None  # newest open link is too old; don't reach further back
    return None


def receipt_text(rec) -> str:
    return (
        f"Got it. Your request for {html.escape(rec.get('summary', ''), quote=False)} "
        "was sent to the seva coordinators. I'll message you here when the "
        "schedule is updated."
    )


def result_text(kind: str, status: str, summary: str) -> str:
    s = html.escape(summary, quote=False)
    if kind == "back_in":
        if status == "Applied":
            return f"✅ You're back on the schedule for {s}. See you then!"
        return f"👀 We got your request to come in on {s}. A coordinator will confirm."
    if status == "Applied":
        return f"✅ You're marked off for {s}. Thank you for letting us know."
    if status == "Pending":
        return (
            "📌 Saved. The schedule for those dates isn't loaded yet, so you'll "
            "be marked off automatically when it is."
        )
    return (
        f"👀 We got your request for {s}, but a coordinator needs to check it. "
        "You don't need to do anything."
    )


def result_markup(rec: dict):
    """One-tap next steps right under a result message (v2.4), so nobody has
    to send /start to cancel, change or undo. None when there is nothing
    sensible to offer (past dates, cancel turned off)."""
    if not cancel_enabled():
        return None
    try:
        if datetime.date.fromisoformat(rec.get("last", "")) < _today():
            return None
    except ValueError:
        return None
    ref = rec.get("ref")
    if not ref:
        return None
    if rec.get("kind") == "back_in":
        rows = [[(LATEST_UNDO, f"latest:undo:{ref}")]]
    elif rec.get("status") in ("applied", "pending", "review", "sent"):
        rows = [[("↩️ I can come after all", f"latest:cancel:{ref}"), ("✏️ Change dates", f"latest:change:{ref}")]]
    else:
        return None
    rows.append([("☰ Menu", "latest:menu:")])
    return kb(rows)


def _normalize_status(value) -> "str | None":
    key = str(value or "").replace(" ", "").replace("_", "").strip().lower()
    return _RESULT_STATUS.get(key)


def apply_result(payload) -> bool:
    """One flow result -> at most one Telegram message. Idempotent per
    ref + status. Unknown codes and unknown statuses are ignored. Returns True
    when a message was sent."""
    if not isinstance(payload, dict):
        return False
    if RESULT_MATCH_PHONE and not payload.get("ref") and payload.get("phone4"):
        return apply_phone_result(payload)
    ref = str(payload.get("ref") or "").strip()
    status = _normalize_status(payload.get("status"))
    if not ref or not status:
        return False
    with _req_lock:
        chat_id = _ref_index.get(ref)
        if chat_id is None:
            logger.info("Flow result for unknown reference code ignored")
            return False
        u = users.get(chat_id) or {}
        reqs = u.get("requests") or []
        rec = next((r for r in reqs if r.get("ref") == ref), None)
        if rec is None:
            return False
        text = _record_result(reqs, rec, status, payload)
    if text is None:
        return False
    send_message(chat_id, text, result_markup(rec))
    _flush_group_outbox()
    return True


_group_outbox: list = []


def _queue_group_note(reqs: list, rec: dict, kind: str, status: str) -> None:
    """Tell the coordinators' group what actually happened to an approved
    swap (caller holds _req_lock; sent later by _flush_group_outbox)."""
    esc = lambda v: html.escape(str(v or ""), quote=False)  # noqa: E731
    if kind == "absence" and rec.get("swap_group") and not rec.get("group_told"):
        rec["group_told"] = True
        who, shift, want = esc(rec.get("swap_who")), esc(rec.get("summary")), esc(rec.get("swap"))
        if status == "Applied":
            text = f"📝 <b>{who}</b> submitted the form: marked off {shift}.\n➕ Please add them to: {want}"
        elif status == "Pending":
            text = (f"📝 <b>{who}</b> submitted the form for {shift}. That month's schedule isn't loaded yet, "
                    f"so they'll be marked off when it is.\n➕ Please add them to: {want}")
        else:
            text = (f"📝 <b>{who}</b> submitted the form for {shift}, but it needs a manual check "
                    f"(no matching schedule row found).\n➕ They want: {want}")
        _group_outbox.append((rec["swap_group"], text))
    elif kind == "back_in" and rec.get("cancels") and not rec.get("group_told"):
        target = next((r for r in reqs if r.get("ref") == rec["cancels"]), None)
        if target is not None and target.get("swap_group"):
            rec["group_told"] = True
            sure = "is back on" if status == "Applied" else "asked to come back on"
            _group_outbox.append((target["swap_group"],
                f"↩️ <b>{esc(target.get('swap_who'))}</b> cancelled their swap and {sure} {esc(target.get('summary'))}.\n"
                f"If you already added them to {esc(target.get('swap'))}, please remove them."))


def _flush_group_outbox() -> None:
    with _req_lock:
        items = list(_group_outbox)
        _group_outbox.clear()
    for group, text in items:
        send_message(group, text)


def _record_result(reqs: list, rec: dict, status: str, payload: dict, note: str = "") -> "str | None":
    """Update one request with a flow result (caller holds _req_lock).
    Returns the message to send, or None when nothing should be sent."""
    seen = rec.setdefault("seen", [])
    if status in seen:
        return None
    seen.append(status)
    kind = rec.get("kind") or ("back_in" if payload.get("kind") == "back_in" else "absence")
    if rec.get("status") in ("applied", "cancelled") and status != "Applied":
        # Never move a finished request backwards (e.g. a late Pending).
        return None
    rec["status"] = _STATUS_AFTER_RESULT[status]
    rec["rows"] = payload.get("rows")
    if kind == "back_in" and status == "Applied" and rec.get("cancels"):
        target = next((r for r in reqs if r.get("ref") == rec["cancels"]), None)
        if target is not None and target.get("kind") == "absence":
            target["status"] = "cancelled"
    _queue_group_note(reqs, rec, kind, status)
    text = result_text(kind, status, rec.get("summary", "")) + note
    if kind == "absence" and rec.get("swap"):
        text += (f"\n🔁 Instead: {html.escape(rec['swap'], quote=False)}. "
                 "A coordinator will confirm your new shift.")
    return text



# --------------------------------------------------------------------------
# Email confirmation (v2.8)
# --------------------------------------------------------------------------

try:
    import emailtpl  # same folder; renders subject / text / html
except Exception:  # noqa: BLE001
    emailtpl = None

_email_state = {"day": "", "count": 0, "token": "", "token_until": 0.0}
_email_lock = threading.Lock()


def email_provider() -> str:
    if not EMAIL_FROM or emailtpl is None:
        return ""
    if RESEND_API_KEY:
        return "resend"
    if GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET and GMAIL_REFRESH_TOKEN:
        return "gmail"
    return ""


def clean_email(value) -> str:
    """A usable address, lower-cased domain kept as typed otherwise; '' when
    it doesn't look like one (a typo'd address would only bounce)."""
    text = str(value or "").strip()
    if len(text) > 254 or ".." in text or not _EMAIL_RE.fullmatch(text):
        return ""
    return text


def mask_email(addr: str) -> str:
    name, _, domain = addr.partition("@")
    return f"{name[:1]}…@{domain}" if domain else ""


def email_allowed(addr: str) -> bool:
    return bool(addr) and (not EMAIL_ONLY_TO or addr.lower() in EMAIL_ONLY_TO)


def _http_json(url, data: bytes, headers: dict, timeout: int = 15):
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return exc.code, {}


def _gmail_token() -> str:
    with _email_lock:
        if _email_state["token"] and time.time() < _email_state["token_until"]:
            return _email_state["token"]
    code, body = _http_json(
        "https://oauth2.googleapis.com/token",
        urllib.parse.urlencode({"client_id": GMAIL_CLIENT_ID, "client_secret": GMAIL_CLIENT_SECRET,
                                "refresh_token": GMAIL_REFRESH_TOKEN, "grant_type": "refresh_token"}).encode(),
        {"Content-Type": "application/x-www-form-urlencoded"})
    token = body.get("access_token", "") if code == 200 else ""
    if not token:
        logger.error("Email: Gmail token refresh failed (HTTP %s %s)", code, body.get("error", ""))
        return ""
    with _email_lock:
        _email_state["token"] = token
        _email_state["token_until"] = time.time() + max(60, int(body.get("expires_in", 3600)) - 300)
    return token


def _deliver_email(to: str, subject: str, text: str, html_body: str) -> bool:
    provider = email_provider()
    if provider == "resend":
        payload = {"from": EMAIL_FROM, "to": [to], "subject": subject, "text": text, "html": html_body}
        if EMAIL_REPLY_TO:
            payload["reply_to"] = EMAIL_REPLY_TO
        code, body = _http_json("https://api.resend.com/emails", json.dumps(payload).encode(),
                                {"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json",
                                 "User-Agent": "vs-absence-bot/2.8"})
        if code in (200, 201) and body.get("id"):
            return True
        logger.error("Email: Resend said HTTP %s %s", code, str(body.get("name") or body.get("message") or "")[:120])
        return False
    if provider == "gmail":
        import base64
        from email.message import EmailMessage
        token = _gmail_token()
        if not token:
            return False
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = EMAIL_FROM, to, subject
        if EMAIL_REPLY_TO:
            msg["Reply-To"] = EMAIL_REPLY_TO
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(text)
        msg.add_alternative(html_body, subtype="html")
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        code, body = _http_json("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                                json.dumps({"raw": raw}).encode(),
                                {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        if code == 200 and body.get("id"):
            return True
        logger.error("Email: Gmail said HTTP %s %s", code, str((body.get("error") or {}).get("status", ""))[:80])
        return False
    return False


def queue_confirmation_email(to: str, u: dict, rec: dict, status: str) -> bool:
    """Send the confirmation email in the background. True when one was
    started (so the Telegram message can say a copy is on its way). Never
    raises and never logs the address."""
    to = clean_email(to)
    if not email_provider() or not email_allowed(to):
        return False
    today = _today().isoformat()
    with _email_lock:
        if _email_state["day"] != today:
            _email_state["day"], _email_state["count"] = today, 0
        if _email_state["count"] >= EMAIL_DAILY_CAP:
            logger.warning("Email: daily cap reached, not sending")
            return False
        _email_state["count"] += 1
    try:
        parts = emailtpl.render_confirmation(
            first_name=u.get("first_name", ""), kind=rec.get("kind") or "absence", status=status,
            summary=rec.get("summary", ""), swap=rec.get("swap") or None,
            approved_by=None, env_label=ENV_LABEL)
    except Exception:  # noqa: BLE001
        logger.exception("Email: could not build the message")
        return False

    def run():
        try:
            ok = _deliver_email(to, parts["subject"], parts["text"], parts["html"])
            logger.info("Email confirmation %s", "sent" if ok else "NOT sent")
        except Exception as exc:  # noqa: BLE001
            logger.error("Email: send failed: %s", type(exc).__name__)

    threading.Thread(target=run, daemon=True).start()
    return True


# --------------------------------------------------------------------------
# Matching a result without a reference code (RESULT_MATCH_PHONE=1)
# --------------------------------------------------------------------------
#
# The flow sends the form's own answers. Candidates are requests of the same
# kind, made within 24 h of the submission, not yet matched to a form response,
# whose volunteer's saved phone ends in phone4. Same dates win over different
# dates. More than one volunteer left -> nobody is messaged (logged only). The
# Forms response id (rid) is saved on the request, so the same response never
# produces a second message.


def _phone4(phone) -> str:
    digits = re.sub(r"[^0-9]", "", str(phone or ""))
    return digits[-4:] if len(digits) >= 4 else ""


def _parse_form_date(text) -> "datetime.date | None":
    """Form date answer: 2026-12-20, 2026-12-20T00:00:00Z or 12/20/2026."""
    t = str(text or "").strip()
    if not t:
        return None
    try:
        return datetime.date.fromisoformat(t[:10])
    except ValueError:
        return _parse_mdy(t)


def _form_summary(kind: str, first, last, part: str, time_text: str) -> str:
    """Same wording as request_summary, built from the form's answers."""
    if first == last:
        a = {"one_or_multiple": "Just one day", "single_day": _fmt_date(first),
             "part_of_day": part, "time_text": time_text}
    else:
        a = {"one_or_multiple": "Multiple days", "first_day": _fmt_date(first), "last_day": _fmt_date(last)}
    return request_summary({"answers": a, "_cancel": kind == "back_in"})


def _rid_seen(rid: str):
    """(chat_id, user, request) already holding this response id, else None."""
    for chat_id, u in users.items():
        for r in u.get("requests") or []:
            if r.get("rid") == rid:
                return chat_id, u, r
    return None


def apply_phone_result(payload: dict) -> bool:
    phone4 = str(payload.get("phone4") or "").strip()
    rid = str(payload.get("rid") or "").strip()
    kind = str(payload.get("kind") or "").strip()
    status = _normalize_status(payload.get("status"))
    first = _parse_form_date(payload.get("first"))
    last = _parse_form_date(payload.get("last")) or first
    if (not _RSS_PHONE4_RE.fullmatch(phone4) or not _RSS_RID_RE.fullmatch(rid)
            or kind not in _RSS_KINDS or not status or not first or last < first):
        logger.info("Phone-matched result ignored: invalid input")
        return False
    part = str(payload.get("part") or "").strip()
    time_text = str(payload.get("time") or "").strip()
    when = _utcnow()
    with _req_lock:
        hit = _rid_seen(rid)
        if hit is not None:
            # Same form response again: only a new status may go through.
            chat_id, u, rec = hit
            text = _record_result(u.get("requests") or [], rec, status, payload)
        else:
            by_user = {}
            for chat_id, u in users.items():
                if _phone4(u.get("phone")) != phone4:
                    continue
                for r in u.get("requests") or []:
                    created = _created(r)
                    if (r.get("kind") != kind or r.get("rid") or r.get("status") not in ("opened", "sent")
                            or created is None or abs(when - created) > MATCH_WINDOW):
                        continue
                    by_user.setdefault(chat_id, []).append(r)
            same = {c: [r for r in rs if r.get("first") == first.isoformat() and r.get("last") == last.isoformat()]
                    for c, rs in by_user.items()}
            same = {c: rs for c, rs in same.items() if rs}
            pool = same or by_user
            if len(pool) != 1:
                logger.info("Phone-matched result: %d possible volunteers, nobody messaged", len(pool))
                return False
            chat_id, recs = next(iter(pool.items()))
            u = users[chat_id]
            rec = max(recs, key=lambda r: r.get("created", ""))
            rec["rid"] = rid
            picked = rec.get("summary", "")
            # A blank part/time from the flow means "not reported", not "changed".
            form = _form_summary(kind, first, last, part or rec.get("part_of_day", ""),
                                 time_text or rec.get("time_text", ""))
            note = ""
            if form != picked:
                note = (f"\n<i>The form said {html.escape(form, quote=False)}, not "
                        f"{html.escape(picked, quote=False)}. The form's answer is what was sent.</i>")
                rec["picked_summary"] = picked
            # Word everything (here and in My absences) from the form's answers.
            rec["summary"] = form
            rec["first"], rec["last"] = first.isoformat(), last.isoformat()
            if part:
                rec["part_of_day"] = part
            text = _record_result(u.get("requests") or [], rec, status, payload, note)
        form_email = clean_email(payload.get("email"))
        if form_email:
            u["email"] = form_email  # remembered, so the next form is pre-filled
    if text is None:
        return False
    if form_email and queue_confirmation_email(form_email, u, rec, status):
        text += f"\n📧 A copy is on its way to {html.escape(mask_email(form_email), quote=False)}."
    send_message(chat_id, text, result_markup(rec))
    _flush_group_outbox()
    return True


def apply_results(items) -> int:
    if isinstance(items, dict):
        items = [items]
    sent = 0
    for item in items or []:
        try:
            if apply_result(item):
                sent += 1
        except Exception:  # noqa: BLE001 -- one bad row must not stop the rest
            logger.exception("Applying a flow result failed")
    if sent:
        save_users()
    return sent


_FEED_COLUMNS = ("ref", "status", "kind", "rows", "note")


def parse_feed(body: bytes) -> list:
    """JSON array of payloads, or CSV with columns ref,status,kind,rows,note
    (header row optional)."""
    text = body.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return []
    if text[0] in "[{":
        data = json.loads(text)
        if isinstance(data, dict):
            data = [data]
        return [d for d in data if isinstance(d, dict)]
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        return []
    header = [c.strip().lower() for c in rows[0]]
    if "ref" in header and "status" in header:
        cols, rows = header, rows[1:]
    else:
        cols = list(_FEED_COLUMNS)
    out = []
    for r in rows:
        item = {cols[i]: r[i].strip() for i in range(min(len(cols), len(r)))}
        try:
            item["rows"] = int(item.get("rows") or 0)
        except ValueError:
            item["rows"] = 0
        out.append(item)
    return out


def poll_feed_once() -> int:
    if not RESULT_FEED_URL:
        return 0
    try:
        req = urllib.request.Request(RESULT_FEED_URL, headers={"User-Agent": "vs-absence-bot"})
        with urllib.request.urlopen(req, timeout=FEED_TIMEOUT_SECONDS) as resp:
            body = resp.read(2_000_000)
        return apply_results(parse_feed(body))
    except Exception as exc:  # noqa: BLE001 -- the poller must never crash
        logger.error("Result feed poll failed: %s", type(exc).__name__)
        return 0


def feed_loop() -> None:
    while True:
        poll_feed_once()
        time.sleep(FEED_POLL_SECONDS)


def handle_flow_result(raw: bytes, secret_header) -> "tuple[int, bytes]":
    """POST /flow-result. Returns (HTTP status, body)."""
    given = (secret_header or "").encode("utf-8", errors="replace")
    if not FLOW_RESULT_SECRET or not hmac.compare_digest(given, FLOW_RESULT_SECRET.encode()):
        return 403, b'{"ok":false}'
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except Exception:  # noqa: BLE001
        return 400, b'{"ok":false,"error":"bad json"}'
    if not isinstance(payload, (dict, list)):
        return 400, b'{"ok":false,"error":"bad json"}'
    apply_results(payload)
    return 200, b'{"ok":true}'


def rss_body(ref=None) -> bytes:
    """Minimal RSS 2.0 document: one channel, exactly one item. Always the same
    shape so the Power Automate RSS connector never fails on it."""
    link = f"https://{PUBLIC_DOMAIN}" if PUBLIC_DOMAIN else "https://example.invalid"
    guid = ref if ref else "none"
    esc = lambda v: html.escape(v, quote=True)  # noqa: E731
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>'
        "<title>VS bot result</title>"
        f"<link>{esc(link)}</link>"
        "<description>ok</description>"
        "<item><title>ok</title>"
        f'<guid isPermaLink="false">{esc(guid)}</guid>'
        f"<pubDate>{email.utils.formatdate(usegmt=True)}</pubDate>"
        "</item></channel></rss>\n"
    ).encode("utf-8")


def handle_flow_result_rss(query: str, apply: bool = True) -> "tuple[int, bytes]":
    """GET /flow-result-rss?ref=&status=&kind=&rows=&note=[&k=].
    Always 200 + a valid feed, except 403 when FLOW_RESULT_SECRET is set and a
    wrong k is given. Bad or unknown input is logged and otherwise ignored.
    apply=False (HEAD) validates and answers but changes nothing."""
    q = urllib.parse.parse_qs(query or "", keep_blank_values=True)
    get = lambda name: (q.get(name) or [""])[0].strip()  # noqa: E731
    if RESULT_MATCH_PHONE and not get("ref") and get("phone4"):
        return _handle_phone_rss(q, get, apply)
    ref, status, kind = get("ref"), get("status"), get("kind")
    valid_ref = bool(_RSS_REF_RE.fullmatch(ref))
    feed_ref = ref if valid_ref else None
    if FLOW_RESULT_SECRET:
        if "k" in q:
            given = get("k").encode("utf-8", errors="replace")
            if not hmac.compare_digest(given, FLOW_RESULT_SECRET.encode()):
                logger.warning("RSS flow result: wrong k, 403")
                return 403, b"forbidden\n"
        else:
            logger.info("RSS flow result: no k sent (accepted; ref is the capability)")
    if not valid_ref or status not in _RSS_STATUSES or kind not in _RSS_KINDS:
        logger.info(
            "RSS flow result ignored: invalid input (ref_ok=%s status=%r kind=%r)",
            valid_ref, status[:20], kind[:20],
        )
        return 200, rss_body(feed_ref)
    try:
        rows = int(get("rows") or 0)
    except ValueError:
        rows = 0
    with _req_lock:
        known = ref in _ref_index
    if not known:
        logger.info("RSS flow result for unknown reference code ignored")
        return 200, rss_body(ref)
    if apply:
        apply_results([{"ref": ref, "status": status, "kind": kind, "rows": rows,
                        "note": get("note")[:500]}])
    return 200, rss_body(ref)


def _handle_phone_rss(q, get, apply: bool) -> "tuple[int, bytes]":
    """GET /flow-result-rss?phone4=&rid=&kind=&status=&rows=&first=&last=&part=&time=[&k=]
    (RESULT_MATCH_PHONE=1). Same rules as the ref variant: always 200 + a
    feed, except 403 on a wrong k."""
    rid = get("rid")
    feed_id = rid if _RSS_RID_RE.fullmatch(rid) else None
    if FLOW_RESULT_SECRET and "k" in q:
        given = get("k").encode("utf-8", errors="replace")
        if not hmac.compare_digest(given, FLOW_RESULT_SECRET.encode()):
            logger.warning("RSS flow result: wrong k, 403")
            return 403, b"forbidden\n"
    try:
        rows = int(get("rows") or 0)
    except ValueError:
        rows = 0
    if apply:
        apply_results([{
            "phone4": get("phone4"), "rid": rid, "kind": get("kind"), "status": get("status"),
            "rows": rows, "first": get("first"), "last": get("last"),
            "part": get("part")[:100], "time": get("time")[:100], "note": get("note")[:500],
            "email": get("email")[:254],
        }])
    return 200, rss_body(feed_id)


# --------------------------------------------------------------------------
# My absences (SHOW_MY_ABSENCES=1)
# --------------------------------------------------------------------------


def _short_dates(rec) -> str:
    try:
        first = datetime.date.fromisoformat(rec["first"])
        last = datetime.date.fromisoformat(rec["last"])
    except (KeyError, TypeError, ValueError):
        return rec.get("summary", "")
    if first == last:
        return f"{first.strftime('%b')} {first.day}"
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.strftime('%b')} {first.day}–{last.day}"
    return f"{first.strftime('%b')} {first.day}–{last.strftime('%b')} {last.day}"


def upcoming_absences(u: dict, limit: "int | None" = 5) -> list:
    today = _today()
    out = []
    for r in u.get("requests") or []:
        if r.get("kind") != "absence" or r.get("status") not in MY_STATUS_LABELS:
            continue
        try:
            last = datetime.date.fromisoformat(r.get("last", ""))
        except ValueError:
            continue  # typed, unparseable date: can't tell if it's upcoming
        if last >= today:
            out.append(r)
    out.sort(key=lambda r: (r.get("first", ""), r.get("created", "")))
    return out if limit is None else out[:limit]


def show_my_absences(chat_id, u: dict) -> None:
    recs = upcoming_absences(u)
    rows = []
    if recs:
        lines = [
            f"{html.escape(r.get('summary', ''), quote=False)} · {MY_STATUS_LABELS[r['status']]}"
            for r in recs
        ]
        text = "\n".join(lines)
        if cancel_enabled():
            for r in recs:
                if r["status"] != "cancelled":
                    rows.append([(f"↩️ Cancel · {_short_dates(r)}", f"mine:in:{r['ref']}")])
                else:
                    rows.append([(f"🤒 Can't come after all · {_short_dates(r)}", f"mine:undo:{r['ref']}")])
    else:
        text = "You have no upcoming absences reported through this bot."
    text += "\n\n<i>Only shows what you reported through this bot.</i>"
    rows.append([("« Back", "mine:back")])
    send_message(chat_id, text, kb(rows))


def _back_to_menu(chat_id, u: dict) -> None:
    reset_answers(u)
    ask_entry_choice(chat_id)


def start_back_in_from(chat_id, u: dict, ref: str, change: bool = False, fallback=None) -> None:
    """'I can come after all' on a listed absence: the existing call-back-in
    path, with that absence's dates already filled in (past days dropped).
    change=True is step 1 of "Change it" (the confirm screen then offers
    Report the new dates). fallback: screen to show when the absence can't be
    called back in (default: My absences)."""
    fallback = fallback or show_my_absences
    rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
    if not rec or rec.get("kind") != "absence" or rec.get("status") == "cancelled" or not cancel_enabled():
        fallback(chat_id, u)
        return
    try:
        first = datetime.date.fromisoformat(rec["first"])
        last = datetime.date.fromisoformat(rec["last"])
    except (KeyError, TypeError, ValueError):
        fallback(chat_id, u)
        return
    first = max(first, _today())
    if last < first:
        fallback(chat_id, u)
        return
    reset_answers(u)
    u["_cancel"] = True
    u["_cancels"] = ref
    if change:
        u["_change"] = True
        u["_change_summary"] = rec.get("summary", "")
    if first == last:
        u["answers"] = {
            "one_or_multiple": "Just one day",
            "single_day": _fmt_date(first),
            "part_of_day": PART_LABELS["full"],
            "reason": "",
        }
    else:
        u["answers"] = {
            "one_or_multiple": "Multiple days",
            "first_day": _fmt_date(first),
            "last_day": _fmt_date(last),
            "part_of_day": "",
            "reason": "",
        }
    u["step"] = "confirm"
    ask_confirm(chat_id, u)


def submit_mode_a(chat_id, u):
    link = build_prefill_url(u, new_request(chat_id, u))
    send_message(
        chat_id,
        "Almost done -- one last step! Tap the link below, glance over the "
        "pre-filled form, and hit <b>Submit</b> in the form. It's not sent "
        "until you do.\n\n"
        f'<a href="{link}">Open the pre-filled form</a>',
    )


def submit_mode_b(chat_id, u):
    if not FLOW_B_ENDPOINT:
        send_message(
            chat_id,
            "Direct-submit mode isn't turned on yet -- switching you back to "
            "the prefilled-link mode for this one.",
        )
        u["mode"] = "A"
        submit_mode_a(chat_id, u)
        return

    a = u["answers"]
    body = {
        "firstName": u["first_name"],
        "lastName": u["last_name"],
        "side": SIDE_LABELS[u["side"]],
        "phone": u["phone"],
        "oneOrMultiple": a["one_or_multiple"],
        "singleDay": a.get("single_day", ""),
        "firstDay": a.get("first_day", ""),
        "lastDay": a.get("last_day", ""),
        "partOfDay": a["part_of_day"],
        "timeText": a.get("time_text", ""),
        "reason": a.get("reason", ""),
    }
    req = urllib.request.Request(
        FLOW_B_ENDPOINT,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        send_message(chat_id, "✅ Submitted directly -- you're all set.")
    except Exception as exc:  # noqa: BLE001
        logger.error("Mode B submit failed: %s", exc)
        send_message(
            chat_id,
            "That didn't go through. Sending you the prefilled link instead so "
            "nothing gets lost:",
        )
        submit_mode_a(chat_id, u)



# --------------------------------------------------------------------------
# Swap a shift (v2.2, SWAP_ENABLED=1)
# --------------------------------------------------------------------------
#
# Three kinds, all ending in the normal "Open form to submit" screen for an
# absence on the shift given up:
#   same  - other half of the same day (AM <-> PM)
#   day   - a different day
#   trade - with another volunteer, who has to agree here first. The offer is
#           a link (t.me/<bot>?start=trade_<code>) the volunteer forwards.
#           When the other volunteer agrees, both get their own form button.
# The wanted shift goes into the form's Reason ("SWAP: ..." / "TRADE with
# ..."), which the coordinator email and the log already show.

_SWAP_PART = {"am": "AM", "pm": "PM", "full": "Whole day"}
_bot_username_cache = {}


def bot_username() -> str:
    if BOT_USERNAME:
        return BOT_USERNAME
    if "name" not in _bot_username_cache:
        try:
            _bot_username_cache["name"] = ((call("getMe", {}) or {}).get("result") or {}).get("username", "") or ""
        except Exception:  # noqa: BLE001
            _bot_username_cache["name"] = ""
    return _bot_username_cache["name"]


def _shift_text(day_text: str, part: str) -> str:
    """'Sat, Jan 9 · AM' from M/D/YYYY text and am/pm/full."""
    return f"{_nice(day_text)} · {_SWAP_PART.get(part, part)}"


def _full_name(u: dict) -> str:
    return f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()


def _swap_calendar(chat_id, u, text):
    today = _today()
    u["cal_year"], u["cal_month"] = today.year, today.month
    send_message(chat_id, text, build_calendar_kb(today.year, today.month))


def _part_rows(prefix: str, whole: bool = True):
    rows = [[("AM", f"{prefix}:am"), ("PM", f"{prefix}:pm")]]
    if whole:
        rows.append([("Whole day", f"{prefix}:full")])
    return rows


def ask_swap_give_day(chat_id, u):
    reset_answers(u)
    u["_swap"] = {}
    u["step"] = "swap_give_day"
    _swap_calendar(chat_id, u, "Which shift do you want to swap? Tap the date:")


def swap_day_picked(chat_id, u, step, picked, message_id):
    day = _fmt_date(picked)
    if step == "swap_give_day":
        u.setdefault("_swap", {})["give_day"] = day
        u["step"] = "swap_give_part"
        if message_id:
            edit_message(chat_id, message_id, f"🔁 Swapping my shift on <b>{_nice(picked)}</b>")
        send_message(chat_id, "Which shift is yours that day?", kb(_part_rows("swgive")))
        return
    if step == "swap_want_day":
        sw = u.get("_swap") or {}
        if not sw.get("give_day"):
            _back_to_menu(chat_id, u)
            return
        sw["want_day"] = day
        u["step"] = "swap_want_part"
        if message_id:
            edit_message(chat_id, message_id, f"➕ Instead: <b>{_nice(picked)}</b>")
        send_message(chat_id, "Which shift that day?", kb(_part_rows("swwant")))
        return
    if step == "trade_b_day":
        t = (u.get("_trade") or {})
        if not t.get("code"):
            _back_to_menu(chat_id, u)
            return
        t["day"] = day
        u["step"] = "trade_b_part"
        if message_id:
            edit_message(chat_id, message_id, f"My shift to trade: <b>{_nice(picked)}</b>")
        send_message(chat_id, "Which shift is yours that day?", kb(_part_rows(f"trade:part:{t['code']}")))


def ask_swap_instead(chat_id, u):
    sw = u["_swap"]
    rows = []
    if sw["give_part"] == "am":
        rows.append([("PM that same day", "swto:same")])
    elif sw["give_part"] == "pm":
        rows.append([("AM that same day", "swto:same")])
    rows.append([("A different day", "swto:day")])
    rows.append([("🤝 Trade with another volunteer", "swto:trade")])
    send_message(
        chat_id,
        f"Giving up <b>{_shift_text(sw['give_day'], sw['give_part'])}</b>.\nWhat would you like instead?",
        kb(rows),
    )


def approval_chat(u: dict):
    return SWAP_APPROVAL_CHATS.get(u.get("side")) if SWAP_ENABLED else None


def _person_line(u: dict) -> str:
    return f"{html.escape(_full_name(u), quote=False)} · {SIDE_LABELS.get(u.get('side'), '')}"


def pending_swaps(u: dict) -> list:
    """(id, record) of this volunteer's swap requests still waiting, upcoming only."""
    today = _today()
    out = []
    for aid, rec in (u.get("approvals") or {}).items():
        day = _parse_mdy(rec.get("give_day"))
        if rec.get("status") == "pending" and day is not None and day >= today:
            out.append((aid, rec))
    return out


def _post_to_group(group, text, markup):
    """sendMessage to the coordinators' group. Follows Telegram's 'group was
    upgraded' answer once (the id changes when a group becomes a supergroup).
    Returns (group id used, message id) or (None, None)."""
    for _ in range(2):
        result = call("sendMessage", {"chat_id": group, "text": _tag(text), "parse_mode": "HTML",
                                      "reply_markup": markup}) or {}
        if result.get("ok"):
            return group, (result.get("result") or {}).get("message_id")
        new_id = (result.get("parameters") or {}).get("migrate_to_chat_id")
        if not new_id:
            break
        logger.warning("Approval group was upgraded; set SWAP_APPROVAL_CHAT to the new id (send /chatid there)")
        for side, gid in list(SWAP_APPROVAL_CHATS.items()):
            if gid == group:
                SWAP_APPROVAL_CHATS[side] = new_id
        group = new_id
    return None, None


def request_swap_approval(chat_id, u, give_day, give_part, kind, instead, reason, partner=None) -> bool:
    """Post the swap to the coordinators' group. partner (trade only) is
    (chat id, user, day, part, instead, reason) for the other volunteer.
    False only when no group is set (caller then goes straight to the form).
    With a group set this never falls through to the form: if the post
    fails, the volunteer is told nothing was sent."""
    group = approval_chat(u)
    if group is None:
        return False
    for aid, rec in pending_swaps(u):
        if rec.get("give_day") == give_day and rec.get("give_part") == give_part:
            reset_answers(u)
            send_message(chat_id, f"You already have a swap request waiting for {_shift_text(give_day, give_part)}. "
                                  "A coordinator hasn't answered yet.",
                         kb([[("✖️ Withdraw it", f"swdrop:{aid}")], [("☰ Menu", "latest:menu:")]]))
            return True
    with _req_lock:
        while True:
            aid = secrets.token_urlsafe(8)[:10].replace("-", "x").replace("_", "y")
            if aid not in _appr_index:
                break
    rec = {"kind": kind, "give_day": give_day, "give_part": give_part, "instead": instead,
           "reason": reason, "status": "pending", "created": _utcnow().isoformat(timespec="seconds")}
    if partner:
        p_chat, p_user, p_day, p_part, p_instead, p_reason = partner
        rec["partner"] = {"chat": p_chat, "day": p_day, "part": p_part, "instead": p_instead, "reason": p_reason}
        text = (f"🤝 <b>Trade request</b> (both volunteers agreed)\n"
                f"{_person_line(u)}\n   gives up {_shift_text(give_day, give_part)}\n"
                f"{_person_line(p_user)}\n   gives up {_shift_text(p_day, p_part)}\n"
                "They cover each other's shift.")
    else:
        text = (f"🔁 <b>Swap request</b>\n{_person_line(u)}\n"
                f"Gives up: {_shift_text(give_day, give_part)}\n"
                f"Wants: {html.escape(instead, quote=False)}")
    rec["text"] = text
    used, msg_id = _post_to_group(group, text, kb([[("✅ Approve", f"appr:yes:{aid}"), ("❌ Decline", f"appr:no:{aid}")]]))
    people = [(chat_id, u)] + ([(partner[0], partner[1])] if partner else [])
    if used is None:
        logger.error("Swap approval post failed; nothing sent")
        for c, usr in people:
            reset_answers(usr)
            send_message(c, "⚠️ I couldn't reach the coordinators just now, so <b>nothing was sent</b> and your "
                            "shift is unchanged. Please try again in a few minutes.",
                         kb([[("☰ Menu", "latest:menu:")]]))
        return True
    rec["group"], rec["msg"] = used, msg_id
    with _req_lock:
        appr = u.setdefault("approvals", {})
        appr[aid] = rec
        _appr_index[aid] = chat_id
        while len(appr) > MAX_APPROVALS_PER_USER:
            old = next(iter(appr))
            appr.pop(old)
            _appr_index.pop(old, None)
    waiting = ("📨 Sent to the coordinators for approval. I'll message you here when they answer. "
               "<b>Nothing has changed yet.</b>")
    reset_answers(u)
    send_message(chat_id, f"<b>{'Trade' if partner else 'Swap'} request</b>\n"
                          f"➖ Giving up: {_shift_text(give_day, give_part)}\n"
                          f"➕ Instead: {html.escape(instead, quote=False)}\n\n{waiting}",
                 kb([[("✖️ Withdraw request", f"swdrop:{aid}")], [("☰ Menu", "latest:menu:")]]))
    if partner:
        reset_answers(p_user)
        send_message(p_chat, f"<b>Trade request</b>\n➖ Giving up: {_shift_text(p_day, p_part)}\n"
                             f"➕ Instead: {html.escape(p_instead, quote=False)}\n\n{waiting}",
                     kb([[("☰ Menu", "latest:menu:")]]))
    return True


def withdraw_swap(chat_id, u, aid) -> None:
    with _req_lock:
        rec = (u.get("approvals") or {}).get(aid)
        if not rec or rec.get("status") != "pending":
            rec = None
        else:
            rec["status"] = "withdrawn"
    if rec is None:
        send_message(chat_id, "That request was already answered or withdrawn.", kb([[("☰ Menu", "latest:menu:")]]))
        return
    if rec.get("group") and rec.get("msg"):
        edit_message(rec["group"], rec["msg"], f"{rec.get('text', '')}\n\n<b>✖️ Withdrawn by the volunteer</b>")
    reset_answers(u)
    send_message(chat_id, f"Withdrawn. Your shift on {_shift_text(rec['give_day'], rec['give_part'])} is unchanged.",
                 kb([[("☰ Menu", "latest:menu:")]]))
    partner = rec.get("partner")
    if partner and partner.get("chat") in users:
        send_message(partner["chat"], f"{html.escape(_full_name(u), quote=False)} withdrew the trade. "
                                      "Your shift is unchanged.", kb([[("☰ Menu", "latest:menu:")]]))


def handle_approval_tap(group_chat, message_id, data, from_user) -> None:
    """Approve / Decline tapped in the coordinators' group. First tap decides."""
    _, _, rest = data.partition(":")
    verdict, _, aid = rest.partition(":")
    with _req_lock:
        v_chat = _appr_index.get(aid)
        u = users.get(v_chat) if v_chat is not None else None
        rec = (u.get("approvals") or {}).get(aid) if u else None
        if not rec or verdict not in ("yes", "no") or group_chat not in (approval_chat(u), rec.get("group")):
            return
        if rec.get("status") != "pending":
            # Already settled (or withdrawn): make the post say so, so a
            # coordinator isn't left tapping a dead button.
            by = html.escape(rec.get("by", "") or "", quote=False)
            label = {"approved": f"✅ Approved by {by}", "declined": f"❌ Declined by {by}",
                     "withdrawn": "✖️ Withdrawn by the volunteer",
                     "expired": "⌛ Expired: that date has passed"}.get(rec.get("status"), "Closed")
            stale_text = f"{rec.get('text', '')}\n\n<b>{label}</b>"
        else:
            stale_text = None
    if stale_text is not None:
        if message_id:
            edit_message(group_chat, message_id, stale_text)
        return
    with _req_lock:
        if rec.get("status") != "pending":
            return
        day = _parse_mdy(rec.get("give_day"))
        if day is None or day < _today():
            rec["status"] = "expired"
            expired_text = rec.get("text", "")
        else:
            expired_text = None
            who = f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip() or "a coordinator"
            rec["status"] = "approved" if verdict == "yes" else "declined"
            rec["by"] = who
    if expired_text is not None:
        if message_id:
            edit_message(group_chat, message_id, f"{expired_text}\n\n<b>⌛ Expired: that date has passed</b>")
        return
    safe_who = html.escape(who, quote=False)
    mark = f"✅ Approved by {safe_who}" if verdict == "yes" else f"❌ Declined by {safe_who}"
    if message_id:
        edit_message(group_chat, message_id, f"{rec.get('text', '')}\n\n<b>{mark}</b>")
    people = [(v_chat, u, rec["give_day"], rec["give_part"], rec["instead"], rec["reason"])]
    partner = rec.get("partner")
    if partner and partner.get("chat") in users:
        people.append((partner["chat"], users[partner["chat"]], partner["day"], partner["part"],
                       partner["instead"], partner["reason"]))
    for c, usr, day, part, instead, reason in people:
        if verdict == "no":
            send_message(c, f"❌ Your swap for {_shift_text(day, part)} was not approved ({safe_who}). "
                            "Your shift stays the same.", kb([[("☰ Menu", "latest:menu:")]]))
            continue
        send_message(c, f"✅ Approved by {safe_who}. One step left:")
        reset_answers(usr)
        _swap_confirm(c, usr, day, part, rec["kind"], instead, f"{reason} Approved by {who} in Telegram.",
                      approved=True, by=who, group=group_chat)


def _swap_confirm(chat_id, u, give_day, give_part, kind, instead, reason, approved=False, partner=None,
                  by=None, group=None):
    """Fill the absence answers for the shift given up and show the normal
    last-step screen (form button). With a coordinators' group set, the
    request goes there first and this runs again (approved=True) on approval."""
    if not approved and request_swap_approval(chat_id, u, give_day, give_part, kind, instead, reason, partner):
        return
    if partner and not approved:
        # No approval group: both volunteers go straight to their own form.
        p_chat, p_user, p_day, p_part, p_instead, p_reason = partner
        reset_answers(p_user)
        _swap_confirm(p_chat, p_user, p_day, p_part, kind, p_instead, p_reason, approved=True)
    u["_swap"] = {"kind": kind, "instead": instead, "give_day": give_day, "give_part": give_part}
    if by:
        u["_swap"]["by"] = by
    if group:
        u["_swap"]["group"] = group
    u.pop("_cancel", None)
    u.pop("_change", None)
    u["answers"] = {
        "one_or_multiple": "Just one day",
        "single_day": give_day,
        "part_of_day": PART_LABELS[give_part],
        "reason": reason,
    }
    u["step"] = "confirm"
    ask_confirm(chat_id, u)


def _find_trade(code: str):
    """(offering chat id, offering user, trade record) or None."""
    with _req_lock:
        a_chat = _trade_index.get(code)
        if a_chat is None or a_chat not in users:
            return None
        t = (users[a_chat].get("trades") or {}).get(code)
        return (a_chat, users[a_chat], t) if t else None


def _trade_open(t: dict) -> bool:
    try:
        created = datetime.datetime.fromisoformat(t.get("created", ""))
    except (TypeError, ValueError):
        return False
    day = _parse_mdy(t.get("give_day"))
    if day is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=datetime.timezone.utc)
    return t.get("status") == "open" and _utcnow() - created <= TRADE_WINDOW and day >= _today()


def start_trade_offer(chat_id, u):
    sw = u["_swap"]
    with _req_lock:
        while True:
            code = secrets.token_urlsafe(8)[:10].replace("-", "x").replace("_", "y")
            if code not in _trade_index:
                break
        trades = u.setdefault("trades", {})
        trades[code] = {
            "give_day": sw["give_day"], "give_part": sw["give_part"],
            "created": _utcnow().isoformat(timespec="seconds"), "status": "open",
        }
        _trade_index[code] = chat_id
        while len(trades) > MAX_TRADES_PER_USER:
            old = next(iter(trades))
            trades.pop(old)
            _trade_index.pop(old, None)
    shift = _shift_text(sw["give_day"], sw["give_part"])
    name = bot_username()
    rows = []
    if name:
        link = f"https://t.me/{name}?start=trade_{code}"
        share = "https://t.me/share/url?" + urllib.parse.urlencode(
            {"url": link, "text": f"Can you trade shifts with me? I'm giving up {shift}. Tap to pick which of your shifts I cover."},
            quote_via=urllib.parse.quote,
        )
        rows.append([{"text": "📤 Send to the other volunteer", "url": share}])
        how = "Tap the button and pick the volunteer you're trading with."
    else:
        how = f"Ask the other volunteer to send this to this bot:\n<code>/trade {code}</code>"
    rows.append([{"text": "« Back to menu", "callback_data": "trade:menu"}])
    reset_answers(u)
    send_message(
        chat_id,
        f"<b>Trade offer ready</b>\nYou give up: {shift}\n\n{how} They choose which of "
        "their shifts you cover. When they agree, you both get a button to submit. "
        "Nothing changes until then.\n<i>The offer is good for 7 days.</i>",
        {"inline_keyboard": rows},
    )


def show_trade_offer(chat_id, u, code):
    found = _find_trade(code)
    if not found or not _trade_open(found[2]):
        send_message(chat_id, "That trade offer is no longer open.", kb([[("« Menu", "trade:menu")]]))
        return
    a_chat, a, t = found
    if a_chat == chat_id:
        send_message(chat_id, "That's your own trade offer. Forward it to the volunteer you're trading with.",
                     kb([[("« Menu", "trade:menu")]]))
        return
    if a.get("side") != u.get("side"):
        send_message(chat_id, f"That trade is for {SIDE_LABELS.get(a.get('side'), 'another side')} volunteers.",
                     kb([[("« Menu", "trade:menu")]]))
        return
    who = html.escape(_full_name(a), quote=False)
    send_message(
        chat_id,
        f"<b>{who} wants to trade shifts with you</b>\n"
        f"You would cover: {_shift_text(t['give_day'], t['give_part'])}\n\n"
        f"Next: pick which of your shifts {html.escape(a.get('first_name', 'they'), quote=False)} covers for you.",
        kb([[("Pick my shift", f"trade:pick:{code}")], [("No thanks", f"trade:no:{code}")]]),
    )


def _trade_reason(me: dict, other: dict, their_shift: str) -> str:
    o = _full_name(other)
    return (f"TRADE with {o} (both agreed in Telegram): {o} covers this shift; "
            f"{_full_name(me)} covers {their_shift} instead.")


def handle_swap_callback(chat_id, u, kind, value):
    sw = u.get("_swap") or {}
    if kind == "swgive":
        if value not in _SWAP_PART or not sw.get("give_day"):
            _back_to_menu(chat_id, u)
            return
        sw["give_part"] = value
        u["step"] = "swap_instead"
        ask_swap_instead(chat_id, u)
        return
    if kind == "swto":
        if not sw.get("give_day") or sw.get("give_part") not in _SWAP_PART:
            _back_to_menu(chat_id, u)
            return
        if value == "same" and sw["give_part"] in ("am", "pm"):
            other = "pm" if sw["give_part"] == "am" else "am"
            instead = _shift_text(sw["give_day"], other)
            _swap_confirm(chat_id, u, sw["give_day"], sw["give_part"], "same", instead,
                          f"SWAP: wants {_SWAP_PART[other]} the same day instead. Please add to {_SWAP_PART[other]}.")
        elif value == "day":
            u["step"] = "swap_want_day"
            _swap_calendar(chat_id, u, "Which day would you like instead? Tap the date:")
        elif value == "trade":
            start_trade_offer(chat_id, u)
        else:
            _back_to_menu(chat_id, u)
        return
    if kind == "swwant":
        if value not in _SWAP_PART or not sw.get("give_day") or not sw.get("want_day"):
            _back_to_menu(chat_id, u)
            return
        if sw["want_day"] == sw["give_day"] and value in (sw["give_part"], "full") or (
                sw["want_day"] == sw["give_day"] and sw["give_part"] == "full"):
            send_message(chat_id, "That's the shift you're giving up. Pick a different one.",
                         kb([[("A different day", "swto:day")], [("« Menu", "trade:menu")]]))
            return
        instead = _shift_text(sw["want_day"], value)
        _swap_confirm(chat_id, u, sw["give_day"], sw["give_part"], "day", instead,
                      f"SWAP: wants {instead} instead. Please add to that shift.")
        return

    # kind == "trade"
    sub, _, rest = value.partition(":")
    if sub == "menu":
        _back_to_menu(chat_id, u)
        return
    if sub == "part":
        code, _, part = rest.partition(":")
    else:
        code, part = rest, ""
    found = _find_trade(code)
    if not found or not _trade_open(found[2]) or found[0] == chat_id:
        send_message(chat_id, "That trade offer is no longer open.", kb([[("« Menu", "trade:menu")]]))
        return
    a_chat, a, t = found
    if sub == "no":
        with _req_lock:
            t["status"] = "declined"
        reset_answers(u)
        send_message(chat_id, "OK, no trade. Nothing was changed.", kb([[("« Menu", "trade:menu")]]))
        send_message(a_chat, f"{html.escape(_full_name(u), quote=False)} can't trade for "
                             f"{_shift_text(t['give_day'], t['give_part'])}. Your shift is unchanged.")
        return
    if sub == "pick":
        reset_answers(u)
        u["_trade"] = {"code": code}
        u["step"] = "trade_b_day"
        _swap_calendar(chat_id, u, "Which of your shifts are you trading? Tap the date:")
        return
    tr = u.get("_trade") or {}
    if sub == "part":
        if part not in _SWAP_PART or tr.get("code") != code or not tr.get("day"):
            _back_to_menu(chat_id, u)
            return
        if tr["day"] == t["give_day"] and (part == t["give_part"] or "full" in (part, t["give_part"])):
            send_message(chat_id, "That's the same shift. Pick a different one of yours.",
                         kb([[("Pick my shift", f"trade:pick:{code}")], [("No thanks", f"trade:no:{code}")]]))
            return
        tr["part"] = part
        u["step"] = "trade_b_confirm"
        send_message(
            chat_id,
            f"<b>Trade with {html.escape(_full_name(a), quote=False)}</b>\n"
            f"You cover: {_shift_text(t['give_day'], t['give_part'])}\n"
            f"{html.escape(a.get('first_name', 'They'), quote=False)} covers: {_shift_text(tr['day'], part)}",
            kb([[("🤝 Agree", f"trade:yes:{code}")], [("No thanks", f"trade:no:{code}")]]),
        )
        return
    if sub == "yes":
        if tr.get("code") != code or not tr.get("day") or tr.get("part") not in _SWAP_PART:
            _back_to_menu(chat_id, u)
            return
        a_shift = _shift_text(t["give_day"], t["give_part"])
        b_shift = _shift_text(tr["day"], tr["part"])
        with _req_lock:
            t.update({"status": "agreed", "with": chat_id, "b_day": tr["day"], "b_part": tr["part"]})
        b_day, b_part = tr["day"], tr["part"]
        send_message(a_chat, f"🤝 {html.escape(_full_name(u), quote=False)} agreed to trade.")
        reset_answers(u)
        reset_answers(a)
        # The volunteer who offered is the requester; the one who agreed rides along.
        _swap_confirm(a_chat, a, t["give_day"], t["give_part"], "trade",
                      f"{b_shift} (trade with {_full_name(u)})", _trade_reason(a, u, b_shift),
                      partner=(chat_id, u, b_day, b_part,
                               f"{a_shift} (trade with {_full_name(a)})", _trade_reason(u, a, a_shift)))
        return
    _back_to_menu(chat_id, u)


# --------------------------------------------------------------------------
# Update handling
# --------------------------------------------------------------------------


def handle_command(chat_id, u, text, from_user):
    parts = text.split()
    cmd = parts[0].lower()
    if cmd == "/start" and parts[1:] == ["sent"]:
        # Deep link t.me/<bot>?start=sent from the form's thank-you page.
        rec = mark_latest_sent(u)
        if rec is not None:
            send_message(chat_id, receipt_text(rec))
            return True
        # Nothing waiting for a receipt: behave like plain /start.
    trade_code = None
    if cmd == "/start" and len(parts) == 2 and parts[1].startswith("trade_"):
        trade_code = parts[1][len("trade_"):]
    elif cmd == "/trade" and len(parts) == 2:
        trade_code = parts[1]
    if trade_code is not None and SWAP_ENABLED:
        if has_profile(u) and not needs_last_name(u):
            reset_answers(u)
            show_trade_offer(chat_id, u, trade_code)
            return True
        # No profile yet: set it up first, then show the offer.
        u["_pending_trade"] = trade_code
    if cmd in ("/start", "/absence", "/trade"):
        if has_profile(u):
            if needs_last_name(u):
                prompt_last_name_heal(chat_id, u)
                return True
            reset_answers(u)
            ask_entry_choice(chat_id)
        else:
            u["step"] = "phone"
            start_profile(chat_id)
        return True
    if cmd == "/switch":
        u["mode"] = "B" if u.get("mode", "A") == "A" else "A"
        label = "direct-submit" if u["mode"] == "B" else "prefilled-link"
        send_message(chat_id, f"Switched to {label} mode.")
        return True
    if cmd == "/profile":
        u.clear()
        u["mode"] = "A"
        u["step"] = "phone"
        start_profile(chat_id)
        return True
    return False


def handle_text(chat_id, u, text, from_user):
    if text.startswith("/"):
        if handle_command(chat_id, u, text, from_user):
            return
    step = u.get("step")

    if step in ("full_name", "first_name_typed"):
        first, last = split_full_name(text)
        if not first:
            ask_full_name(chat_id, u)
        elif last:
            ask_name_check(chat_id, u, first, last)
        else:
            u["_guess_first"] = first
            u["step"] = "last_name_typed"
            send_message(chat_id, f"Thanks, {html.escape(first, quote=False)}. And your <b>last name</b>?")
        return
    if step in ("last_name_typed", "last_name_only"):
        first = u.get("_guess_first") or u.get("first_name", "")
        last = last_name_from(text, first)
        if not first or not last:
            ask_full_name(chat_id, u)
        else:
            ask_name_check(chat_id, u, _clean_name(first), last)
        return
    if step == "name_check":
        # They typed again instead of tapping: take it as the corrected name.
        first, last = split_full_name(text)
        if first and last:
            ask_name_check(chat_id, u, first, last)
        else:
            ask_full_name(chat_id, u)
        return
    if step == "phone":
        digits = "".join(ch for ch in text if ch.isdigit())
        if 10 <= len(digits) <= 15:
            # Typed the number instead of tapping the share button: accept it.
            handle_contact(chat_id, u, {"phone_number": digits if len(digits) > 10 else "1" + digits})
        else:
            send_message(chat_id, "Please tap the <b>📱 Share my phone number</b> button below, "
                                  "or type your 10-digit phone number.", contact_kb())
        return
    if step == "single_day":
        u["answers"]["single_day"] = text.strip()
        after_single_day(chat_id, u)
        return
    if step == "first_day":
        u["answers"]["first_day"] = text.strip()
        u["step"] = "last_day"
        ask_last_day(chat_id, u)
        return
    if step == "last_day":
        # The live form only asks "Part of day" on the single-day branch --
        # confirmed 8/15/2026 by prefilling a multi-day answer and watching
        # that question not even render. Go straight to reason here so this
        # matches the form exactly rather than asking something it never would.
        u["answers"]["last_day"] = text.strip()
        u["answers"]["part_of_day"] = ""
        after_dates(chat_id, u)
        return
    if step == "time_text":
        u["answers"]["time_text"] = text.strip()
        u["step"] = "reason"
        ask_reason(chat_id)
        return
    if step == "reason":
        u["answers"]["reason"] = text.strip()
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
        return

    if str(step or "").startswith(("swap_", "trade_")) and SWAP_ENABLED:
        # Mid-swap and they typed instead of tapping: don't throw the swap away.
        send_message(chat_id, "Please tap one of the buttons above to continue your swap, "
                              "or tap Menu to start again.", kb([[("☰ Menu", "latest:menu:")]]))
        return

    # No step in progress -- treat any message as "let's start." First check
    # whether it's already enough on its own ("sick today") to skip straight
    # to the confirm screen; see try_quick_absence().
    if has_profile(u):
        if needs_last_name(u):
            prompt_last_name_heal(chat_id, u)
            return
        quick_day = try_quick_absence(text)
        if quick_day is not None:
            u["answers"] = {
                "one_or_multiple": "Just one day",
                "single_day": _fmt_date(quick_day),
                "part_of_day": PART_LABELS["full"],
                "reason": "Sick" if "sick" in text.lower() else "",
            }
            u.pop("_range_start", None)
            u["step"] = "confirm"
            ask_confirm(chat_id, u)
            return
        reset_answers(u)
        ask_entry_choice(chat_id)
    else:
        u["step"] = "phone"
        start_profile(chat_id)


def handle_contact(chat_id, u, contact):
    u["phone"] = contact.get("phone_number", "").lstrip("+")
    u["step"] = "side"
    send_message(chat_id, "Thanks!", remove_kb())
    ask_side(chat_id)


def handle_callback(chat_id, u, data, from_user, message_id=None):
    kind, _, value = data.partition(":")

    if kind == "side":
        u["side"] = value
        first = (from_user.get("first_name") or "").strip()
        last = (from_user.get("last_name") or "").strip()
        if first and last:
            # Only offer one-tap confirmation when Telegram has BOTH names --
            # confirming half a name used to save an empty last name (see
            # ask_last_name_only).
            u["_guess_first"], u["_guess_last"] = first, last
            u["step"] = "name_confirm"
            ask_name_confirm(chat_id, first, last)
        elif first:
            u["_guess_first"] = first
            u["step"] = "last_name_only"
            ask_last_name_only(chat_id, first)
        else:
            ask_full_name(chat_id, u)
        return

    if kind == "name":
        if value == "yes":
            first = u.pop("_guess_first", "")
            last = u.pop("_guess_last", "")
            if first and last:
                u["first_name"] = first
                u["last_name"] = last
                reset_answers(u)
                ask_entry_choice(chat_id)
            elif first:
                # Belt and braces: never accept a half-empty name guess even
                # if a stale confirm button gets tapped.
                u["_guess_first"] = first
                u["step"] = "last_name_only"
                ask_last_name_only(chat_id, first)
            else:
                ask_full_name(chat_id, u)
        else:
            u.pop("_guess_first", None)
            u.pop("_guess_last", None)
            ask_full_name(chat_id, u)
        return

    if kind == "swdrop" and SWAP_ENABLED:
        withdraw_swap(chat_id, u, value)
        return
    if kind in ("swgive", "swto", "swwant", "trade") and SWAP_ENABLED:
        handle_swap_callback(chat_id, u, kind, value)
        return

    if kind == "entry":
        if value == "swap" and SWAP_ENABLED:
            ask_swap_give_day(chat_id, u)
        elif value == "sick":
            ask_sick_day(chat_id, u)
        elif value == "cancel" and cancel_enabled():
            u["answers"] = {}
            u.pop("_range_start", None)
            u["_cancel"] = True
            ask_cancel_start(chat_id)
        else:
            ask_absence_start(chat_id)
        return

    if kind == "sickday":
        day = _today() if value == "today" else _today() + datetime.timedelta(days=1)
        u["answers"]["one_or_multiple"] = "Just one day"
        u["answers"]["single_day"] = _fmt_date(day)
        if TODAY_ASK_PART:
            u["step"] = "sickpart"
            ask_today_part(chat_id)
            return
        u["answers"]["part_of_day"] = PART_LABELS["full"]
        u["step"] = "reason"
        ask_reason_quick(chat_id)
        return

    if kind == "sickpart":
        if value not in ("full", "am", "pm") or not u.get("answers", {}).get("single_day"):
            return
        u["answers"]["part_of_day"] = PART_LABELS[value]
        u["step"] = "reason"
        ask_reason_quick(chat_id)
        return

    if kind == "reasonquick":
        if value == "other":
            u["step"] = "reason"
            ask_reason(chat_id)
        else:
            u["answers"]["reason"] = value
            u["step"] = "confirm"
            ask_confirm(chat_id, u)
        return

    if kind == "days":
        u["answers"]["one_or_multiple"] = "Just one day" if value == "one" else "Multiple days"
        if value == "one":
            u["step"] = "single_day"
            ask_single_day(chat_id, u)
        else:
            u["step"] = "first_day"
            ask_first_day(chat_id, u)
        return

    if kind == "cal":
        # Flight-picker-style date selection. "nav" re-renders the same
        # message's keyboard on a new month; "pick" records a date and,
        # for a range, walks straight into picking the end date in the
        # SAME message rather than sending a new one.
        sub, _, val = value.partition(":")
        if sub == "noop":
            return
        if sub == "nav":
            y_str, m_str = val.split("-")
            year, month = int(y_str), int(m_str)
            u["cal_year"], u["cal_month"] = year, month
            min_date = _range_start(u) if u.get("step") == "last_day" else None
            if message_id:
                edit_markup(chat_id, message_id, build_calendar_kb(year, month, min_date=min_date))
            return
        if sub == "pick":
            picked = datetime.date.fromisoformat(val)
            step = u.get("step")
            if step in ("swap_give_day", "swap_want_day", "trade_b_day") and SWAP_ENABLED:
                swap_day_picked(chat_id, u, step, picked, message_id)
                return
            if step == "single_day":
                u["answers"]["single_day"] = _fmt_date(picked)
                if message_id:
                    edit_message(chat_id, message_id, f"📅 {'Back in' if u.get('_cancel') else 'Away'} on <b>{_nice(picked)}</b>")
                after_single_day(chat_id, u)
                return
            if step == "first_day":
                # Stored as text, not a date object: the whole user table is saved
                # as JSON after every update, and a date object in it made that
                # save fail for EVERYONE until this range was finished.
                u["_range_start"] = picked.isoformat()
                u["answers"]["first_day"] = _fmt_date(picked)
                u["step"] = "last_day"
                u["cal_year"], u["cal_month"] = picked.year, picked.month
                if message_id:
                    edit_message(
                        chat_id,
                        message_id,
                        f"First day: <b>{_nice(picked)}</b>\nNow tap your last day:",
                        build_calendar_kb(picked.year, picked.month, min_date=picked),
                    )
                else:
                    ask_last_day(chat_id, u, min_date=picked)
                return
            if step == "last_day":
                start = _range_start(u)
                if start and picked < start:
                    return
                u["answers"]["last_day"] = _fmt_date(picked)
                u["answers"]["part_of_day"] = ""
                if message_id:
                    label = f"{_nice(start)} to {_nice(picked)}" if start else _nice(picked)
                    edit_message(chat_id, message_id, f"📅 {'Back in' if u.get('_cancel') else 'Away'} <b>{label}</b>")
                u.pop("_range_start", None)
                after_dates(chat_id, u)
                return
            return
        return

    if kind == "part":
        u["answers"]["part_of_day"] = PART_LABELS[value]
        if value == "after":
            u["step"] = "time_text"
            ask_time_text(chat_id)
        else:
            u["step"] = "reason"
            ask_reason(chat_id)
        return

    if kind == "reason":
        u["answers"]["reason"] = ""
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
        return

    if kind == "latest":
        sub, _, ref = value.partition(":")
        if sub == "undo":
            start_undo_cancel(chat_id, u, ref)
        elif sub in ("cancel", "change"):
            start_back_in_from(chat_id, u, ref, change=(sub == "change"), fallback=_back_to_menu)
        else:
            _back_to_menu(chat_id, u)
        return

    if kind == "change" and value == "new":
        # Step 2 of "Change it": the normal "later date" absence path.
        reset_answers(u)
        ask_absence_start(chat_id)
        return

    if kind == "mine" and SHOW_MY_ABSENCES:
        sub, _, ref = value.partition(":")
        if sub == "in":
            start_back_in_from(chat_id, u, ref)
        elif sub == "undo":
            start_undo_cancel(chat_id, u, ref)
        elif sub == "back":
            reset_answers(u)
            ask_entry_choice(chat_id)
        else:
            show_my_absences(chat_id, u)
        return

    if kind == "confirm":
        if value == "yes":
            u["step"] = None
            if u.get("mode") == "B":
                submit_mode_b(chat_id, u)
            else:
                submit_mode_a(chat_id, u)
        else:
            reset_answers(u)
            ask_entry_choice(chat_id)
        return


def process_update(update: dict):
    try:
        _dispatch_update(update)
    finally:
        # Persist after every update, whatever happened -- see DATA_DIR /
        # load_users() / save_users() above. Cheap at this bot's traffic
        # volume, and it's exactly what stops a container sleep/restart
        # from losing phone/name/side or an in-progress report.
        save_users()


def _collapse_tapped(chat_id, cq: dict) -> None:
    """Once a button is tapped, replace that message's buttons with the choice.

    Keeps the chat short, and stops an old button being tapped twice (which
    sent the next question twice). The calendar manages its own message.
    """
    try:
        data = cq.get("data", "")
        kind = data.partition(":")[0]
        msg = cq.get("message") or {}
        message_id = msg.get("message_id")
        if kind == "cal" or not message_id:
            return
        if kind == "confirm":
            # Keep the summary's formatting; just take the buttons away.
            edit_markup(chat_id, message_id, {"inline_keyboard": []})
            return
        if kind == "change":
            # Step 2 of "Change it": keep the form button (step 1 may not be
            # submitted yet), drop the rest.
            keep = [row for row in (msg.get("reply_markup") or {}).get("inline_keyboard", [])
                    if any(b.get("url") for b in row)]
            edit_markup(chat_id, message_id, {"inline_keyboard": keep})
            return
        label = ""
        for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []):
            for b in row:
                if b.get("callback_data") == data:
                    label = b.get("text", "")
        text = msg.get("text") or ""
        prefix = f"[{ENV_LABEL}] " if ENV_LABEL else ""
        if prefix and text.startswith(prefix):
            text = text[len(prefix):]
        if not text or not label:
            edit_markup(chat_id, message_id, {"inline_keyboard": []})
            return
        edit_message(chat_id, message_id, f"{html.escape(text, quote=False)}\n➜ <b>{html.escape(label, quote=False)}</b>")
    except Exception:  # never let tidying break the conversation
        logging.exception("collapse failed")


_recent_taps: dict = {}
_tap_lock = threading.Lock()


def is_double_tap(chat_id, message_id, data) -> bool:
    """True when this exact button on this exact message was tapped within
    DOUBLE_TAP_SECONDS (one tap sometimes arrives twice)."""
    now = time.monotonic()
    key = (chat_id, message_id, data)
    with _tap_lock:
        for k, t in list(_recent_taps.items()):
            if now - t > DOUBLE_TAP_SECONDS:
                del _recent_taps[k]
        if key in _recent_taps:
            return True
        _recent_taps[key] = now
    return False


def _dispatch_update(update: dict):
    if "callback_query" in update:
        cq = update["callback_query"]
        chat_id = cq["message"]["chat"]["id"]
        message_id = cq["message"].get("message_id")
        if (cq["message"]["chat"].get("type") or "private") != "private":
            # A group: only swap approvals happen here.
            data = cq.get("data", "")
            if data.startswith("appr:") and SWAP_ENABLED:
                answer_callback(cq["id"])
                handle_approval_tap(chat_id, message_id, data, cq.get("from", {}))
            else:
                answer_callback(cq["id"], "Please message the bot directly.")
            return
        u = get_user(chat_id)
        answer_callback(cq["id"])
        if is_double_tap(chat_id, message_id, cq.get("data", "")):
            return
        _collapse_tapped(chat_id, cq)
        handle_callback(chat_id, u, cq.get("data", ""), cq.get("from", {}), message_id)
        return

    message = update.get("message")
    if not message:
        return
    chat_id = message["chat"]["id"]
    if (message["chat"].get("type") or "private") != "private":
        # A group: never start a conversation there. /chatid tells an admin
        # the number to put in SWAP_APPROVAL_CHAT.
        if (message.get("text") or "").split("@")[0].strip().lower() == "/chatid":
            send_message(chat_id, f"This group's id: <code>{chat_id}</code>")
        return
    u = get_user(chat_id)

    if "contact" in message:
        handle_contact(chat_id, u, message["contact"])
        return

    text = message.get("text", "")
    if text:
        handle_text(chat_id, u, text, message.get("from", {}))


# --------------------------------------------------------------------------
# HTTP plumbing (same shape as v1 -- webhook, not polling; see that file's
# docstring for why: Railway's free tier needs a serverless HTTP service)
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "vs-absence-bot-v2"

    def log_message(self, fmt, *args):
        line = fmt % args
        if "?" in line:
            # Query strings carry the form's answers (phone digits, email): keep them out of the log.
            line = re.sub(r"\?\S*", "?[…]", line)
        logger.info("%s - %s", self.address_string(), line)

    def _send(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _rss(self, head: bool) -> bool:
        """Serve RSS_PATH when FLOW_RESULT_RSS=1. Checked before any other
        routing, so the strict webhook path match never sees it."""
        path, _, query = self.path.partition("?")
        if not (FLOW_RESULT_RSS and path == RSS_PATH):
            return False
        try:
            code, body = handle_flow_result_rss(query, apply=not head)
        except Exception:  # noqa: BLE001 -- the connector must always get a feed
            logger.exception("RSS flow result failed")
            code, body = 200, rss_body(None)
        ctype = "application/rss+xml; charset=utf-8" if code == 200 else "text/plain"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)
        return True

    def do_GET(self):
        if self._rss(head=False):
            return
        self._send(200, b"vs-absence-bot-v2 is awake\n")

    def do_HEAD(self):
        if self._rss(head=True):
            return
        # Any other HEAD: same as before this method existed.
        self.send_error(501, "Unsupported method (%r)" % self.command)

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def do_POST(self):
        raw = self._read_body()
        if FLOW_RESULT_SECRET and self.path.split("?", 1)[0] == RESULT_PATH:
            code, body = handle_flow_result(raw, self.headers.get("X-VS-Secret"))
            self._send(code, body, "application/json")
            return
        if self.path != URL_PATH:
            self._send(404, b"not found\n")
            return
        if SECRET_TOKEN and self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET_TOKEN:
            self._send(403, b"forbidden\n")
            return
        try:
            update = json.loads(raw or b"{}")
        except Exception as exc:  # noqa: BLE001
            logger.error("Bad update JSON: %s", exc)
            self._send(200)
            return

        # Answer Telegram immediately, do the work in a thread -- keeps
        # webhook round-trips fast and avoids Telegram retry storms.
        self._send(200)
        threading.Thread(target=process_update, args=(update,), daemon=True).start()


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is not set.")
    load_users()
    threading.Thread(target=ensure_webhook, daemon=True).start()
    if RESULT_FEED_URL:
        threading.Thread(target=feed_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    logger.info("VS Absence bot v2 listening on port %s (webhook path %s)", PORT, URL_PATH)
    server.serve_forever()


if __name__ == "__main__":
    main()
