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
MATCH_WINDOW = datetime.timedelta(days=7)        # same dates
EDITED_FORM_WINDOW = datetime.timedelta(hours=2)  # different dates (edited on the form)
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
            box = raw.pop(_OUTBOX_KEY, None)
            _group_pending[:] = [i for i in box if isinstance(i, dict)] if isinstance(box, list) else []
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
            data = {str(k): v for k, v in users.items()}
            if _group_pending:
                # Notes that could not be delivered yet. A reserved key of the
                # FILE only: it is never put into `users`.
                data[_OUTBOX_KEY] = list(_group_pending)
            snapshot = json.dumps(data)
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
# Notes for the coordinators' group (or a swap partner) that could not be
# delivered: kept, saved with the state file, and sent again later.
_OUTBOX_KEY = "_outbox"
_group_pending: list = []
OUTBOX_MAX = 50
OUTBOX_KEEP = datetime.timedelta(days=7)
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
    u.pop("_np", None)
    u.pop("_cancel", None)
    u.pop("_cancels", None)
    u.pop("_change", None)
    u.pop("_change_summary", None)
    u.pop("_swap", None)
    u.pop("_undo", None)
    u.pop("_trade", None)
    u.pop("_range_start", None)
    u.pop("_far", None)
    u.pop("cal_year", None)
    u.pop("cal_month", None)


def _clean_name(text: str) -> str:
    """Trim, collapse spaces, drop emoji / symbols / digits, and fix the
    casing of words typed all-lowercase or ALL-CAPS ('himani Patel' ->
    'Himani Patel'). Words already in mixed case are left alone."""
    import unicodedata
    out = []
    for ch in str(text or ""):
        if ch.isalpha() or ch in "-'":
            out.append(ch)
        elif ch == "\u2019":
            out.append("'")
        elif unicodedata.category(ch).startswith("M") and out and out[-1] not in " -'":
            out.append(ch)  # vowel signs / accents that belong to a letter
        else:
            out.append(" ")
    words = []
    for w in "".join(out).split():
        w = w.strip("-'")
        if not w:
            continue
        if w.islower() or w.isupper() or (w[0].islower() and w[1:].isupper()):
            w = w.title()
        words.append(w)
    return " ".join(words)


NAME_MAX = 60
_YES_FIRST = {"yes", "yeah", "yep", "yup", "ok", "okay", "correct", "haan", "haa", "han", "right", "sure"}
_YES_WHOLE = {"y", "k", "ha", "ji", "ha ji", "ji ha", "ji haan", "that's me", "thats me", "that is me",
              "that's right", "thats right", "that is right", "it is", "its me", "it's me"}
_NO_FIRST = {"no", "nope", "nah", "nahi", "na", "wrong", "incorrect", "not"}
_NO_WHOLE = {"n"}


def _plain_words(text) -> list:
    return re.findall(r"[a-z']+", str(text or "").lower())


def typed_yes(text) -> bool:
    """'yes', 'ok', 'y', 'yes that's me', 'correct', 'ha', 'haan' ..."""
    words = _plain_words(text)
    return bool(words) and (" ".join(words) in _YES_WHOLE or words[0] in _YES_FIRST)


def typed_no(text) -> bool:
    words = _plain_words(text)
    return bool(words) and (" ".join(words) in _NO_WHOLE or words[0] in _NO_FIRST)


def _name_trouble(text) -> str:
    """'' when the typed text could be a name; 'long' or 'bad' when not."""
    raw = str(text or "").strip()
    if not raw or raw.startswith("/") or any(ch.isdigit() for ch in raw):
        return "bad"
    cleaned = _clean_name(raw)
    if not cleaned:
        return "bad"
    if len(cleaned) > NAME_MAX:
        return "long"
    if typed_yes(raw) or typed_no(raw):
        return "bad"
    return ""


def _too_short(part: str) -> bool:
    """A name part with fewer than two letters ('H') is not a name."""
    return sum(1 for ch in str(part or "") if ch.isalpha()) < 2


def split_full_name(text: str):
    """'Himani Patel' -> ('Himani', 'Patel'); one word -> (word, '');
    'Patel, Himani' (comma) -> ('Himani', 'Patel')."""
    raw = str(text or "")
    if raw.count(",") == 1:
        left, right = (_clean_name(p) for p in raw.split(","))
        if left and right:
            return right, left
    words = _clean_name(text).split()
    if not words:
        return "", ""
    if len(words) == 1:
        return words[0], ""
    return " ".join(words[:-1]), words[-1]


def last_name_from(text: str, first: str) -> str:
    """Last name out of whatever was typed at 'your last name?'. Someone who
    types their full name again ('Himani Patel', 'Patel Himani' or
    'Patel, Himani') still ends up as 'Patel'."""
    words = _clean_name(text).split()
    first_words = _clean_name(first).casefold().split()
    n = len(first_words)
    if n and len(words) > n and [w.casefold() for w in words[:n]] == first_words:
        words = words[n:]
    elif n and len(words) > n and [w.casefold() for w in words[-n:]] == first_words:
        words = words[:-n]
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


NAME_TOO_LONG = "That looks too long. Please type just your first and last name."
SIGNUP_STEPS = ("phone", "phone_check", "side", "name_confirm", "last_name_only", "name_check",
                "full_name", "first_name_typed", "last_name_typed")
_NAME_STEPS = ("name_confirm", "last_name_only", "name_check", "full_name", "first_name_typed", "last_name_typed")


def _draft(u: dict) -> dict:
    """Where sign-up answers (phone, side) are written. During a /profile
    change that is a separate draft, so the saved profile stays untouched
    (and keeps matching form results) until the new one is complete."""
    np = u.get("_np")
    return np if isinstance(np, dict) else u


def _signup_kb(u: dict, rows: list):
    """Inline buttons for a sign-up question; a profile change adds Cancel."""
    rows = list(rows)
    if "_np" in u:
        rows.append([("✖️ Cancel", "profile:cancel")])
    return kb(rows) if rows else None


def _with_note(note: str, text: str) -> str:
    return f"{note}\n{text}" if note else text


def ask_full_name(chat_id, u: dict, note: str = "") -> None:
    u["step"] = "full_name"
    send_message(chat_id, _with_note(note, "Please type your <b>full name</b> (first and last) in one message.\n"
                                           "Example: <i>Himani Patel</i>"), _signup_kb(u, []))


def ask_last_name_typed(chat_id, u: dict, first: str, note: str = "") -> None:
    """Re-ask only the last name (what they typed was not one)."""
    u["_guess_first"] = first
    if u.get("step") != "last_name_only":
        u["step"] = "last_name_typed"
    send_message(chat_id, _with_note(note, "Please type just your <b>last name</b>.\nExample: <i>Patel</i>"),
                 _signup_kb(u, [[("Let me type my full name", "name:no")]]))


def ask_name_check(chat_id, u: dict, first: str, last: str, note: str = "") -> None:
    """Show the name back before saving it, with a one-tap way to redo it."""
    u["_guess_first"], u["_guess_last"] = first, last
    u["step"] = "name_check"
    send_message(
        chat_id,
        _with_note(note, f"First name: <b>{html.escape(first, quote=False)}</b>\n"
                         f"Last name: <b>{html.escape(last, quote=False)}</b>\n\nIs that right?"),
        _signup_kb(u, [[("✅ Yes", "name:yes")], [("✏️ No, type it again", "name:no")]]),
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


_next_lead: dict = {}  # chat id -> one line put on top of the next message to that chat


def send_message(chat_id, text, reply_markup=None):
    lead = _next_lead.pop(chat_id, "")
    if lead:
        text = lead + text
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
            [b if isinstance(b, dict) else {"text": b[0], "callback_data": b[1]} for b in row] for row in rows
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


def _as_date(d):
    return _parse_mdy(d) if isinstance(d, str) else d


def _nice_y(d) -> str:
    """Like _nice, but always with the year ('Tue, Dec 1, 2027')."""
    d = _as_date(d)
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}, {d.year}" if d else ""


def _nice_range(first, last) -> str:
    """'Wed, Dec 30 to Thu, Dec 31'. When the two ends are in different
    years, BOTH show the year ('Wed, Dec 30, 2026 to Sun, Jan 3, 2027')."""
    a, b = _as_date(first), _as_date(last)
    if a and b and a.year != b.year:
        return f"{_nice_y(a)} to {_nice_y(b)}"
    return f"{_nice(first)} to {_nice(last)}"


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
            ("›", f"cal:nav:{next_y}-{next_m:02d}") if (next_y, next_m) <= _shift_month(today.year, today.month, 12)
            else (" ", "cal:noop"),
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
                row.append((f"·{day}", f"cal:past:{d.isoformat()}"))  # tapping it says why it is greyed out
            else:
                row.append((str(day), f"cal:pick:{d.isoformat()}"))
        rows.append(row)
    return kb(rows)


# --------------------------------------------------------------------------
# Conversation
# --------------------------------------------------------------------------

GREETING = "Jai Swaminarayan! 🙏\nTap the button below to share your phone number."
PHONE_HELP = "Please tap the <b>📱 Share my phone number</b> button, or type your 10-digit number."
SIDE_NAMES = {"e": "Bhaiyo (E-Side)", "i": "Bheno (I-Side)"}
SIDE_SHORT = {"e": "Bhaiyo", "i": "Bheno"}
CANCEL_TEXT = "✖️ Cancel"
_SIDE_TYPED = {
    "e": {"bhaiyo", "bhaio", "bhaiyao", "bhai", "men", "man", "male", "gents", "gent", "e", "eside",
          "bhaiyoeside", "esidebhaiyo"},
    "i": {"bheno", "bhen", "behno", "baheno", "ben", "women", "woman", "female", "ladies", "lady", "mahila",
          "i", "iside", "bhenoiside", "isidebheno"},
}


def _phone_kb(u: dict):
    """The share-my-number keyboard; a profile change adds a Cancel key."""
    markup = contact_kb()
    if "_np" in u:
        markup["keyboard"].append([{"text": CANCEL_TEXT}])
    return markup


def start_profile(chat_id, note=""):
    u = get_user(chat_id)
    if "_np" in u:
        text = "Let's update your details.\nTap the button below to share your phone number."
    else:
        text = GREETING
        pending = u.get("_pending_trade")
        if pending and SWAP_ENABLED:
            found = _find_trade(pending)
            who = html.escape(_full_name(found[1]), quote=False) if found else ""
            text = f"{who or 'Someone'} asked you to swap a shift. First, a quick one-time sign-up.\n\n" + text
    send_message(chat_id, _with_note(note, text), _phone_kb(u))


def _typed_phone(text) -> str:
    """A typed US number as '1XXXXXXXXXX', or '' when it is not clearly one.
    10 digits, or 11 starting with 1. In a sentence ('I am 75, call
    9295550100') only when exactly one run of 10-11 digits is in it."""
    raw = str(text or "")

    def ok(d):
        return "1" + d if len(d) == 10 else (d if len(d) == 11 and d.startswith("1") else "")

    digits = "".join(ch for ch in raw if ch in "0123456789")
    runs = ["".join(ch for ch in r if ch in "0123456789") for r in re.findall(r"[0-9][0-9 ().\-]*[0-9]", raw)]
    runs = [r for r in runs if 10 <= len(r) <= 11]
    if len(runs) != 1:
        return ""
    if not any(ch.isalpha() for ch in raw) and runs[0] != digits:
        return ""  # just digits, but more of them than one phone number
    return ok(runs[0])


def _pretty_phone(phone) -> str:
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(d) == 11 and d.startswith("1"):
        return f"({d[1:4]}) {d[4:7]}-{d[7:]}"
    return "+" + d if d else ""


def ask_phone_check(chat_id, u: dict, note: str = "") -> None:
    """A typed number can have a typo: show it back before saving it."""
    u["step"] = "phone_check"
    send_message(chat_id, _with_note(note, f"Is this your number? <b>{_pretty_phone(u.get('_guess_phone'))}</b>"),
                 _signup_kb(u, [[("✅ Yes", "phone:yes")], [("✏️ No, type it again", "phone:no")]]))


def save_phone(chat_id, u: dict, phone: str, from_user=None) -> None:
    """Phone is known: go on to the first piece still missing."""
    _draft(u)["phone"] = phone
    u.pop("_guess_phone", None)
    if u.get("step") in ("phone", "phone_check", None, "entry"):
        u["step"] = "side"
    # A message carries either inline buttons or the keyboard removal, never
    # both, so the share-my-number keyboard is taken away with its own line.
    send_message(chat_id, "Thanks! 🙏", remove_kb())
    resume_signup(chat_id, u, from_user)


def ask_side(chat_id, note=""):
    send_message(
        chat_id,
        _with_note(note, "Are you Bhaiyo or Bheno?"),
        _signup_kb(get_user(chat_id), [[(SIDE_NAMES["e"], "side:e"), (SIDE_NAMES["i"], "side:i")]]),
    )


def typed_side(text) -> str:
    key = "".join(ch for ch in str(text or "").lower() if ch.isalnum())
    for side, words in _SIDE_TYPED.items():
        if key in words:
            return side
    return ""


def ask_name_confirm(chat_id, guess_first, guess_last, note=""):
    if guess_first:
        name = html.escape(f"{guess_first} {guess_last}".strip(), quote=False)
        send_message(
            chat_id,
            _with_note(note, f"Is your name <b>{name}</b>?"),
            _signup_kb(get_user(chat_id), [[("✅ Yes", "name:yes")], [("✏️ No, type it again", "name:no")]]),
        )
    else:
        send_message(chat_id, "What's your first name?")


def ask_last_name_only(chat_id, guess_first, note=""):
    # Telegram profiles often carry only a first name (reported 8/28/2026:
    # "Sanjiv", no last name). The old flow showed "We have you as Sanjiv --
    # right?", the volunteer tapped Yes, and an EMPTY last name was saved --
    # which left the form's required Last Name field blank, forcing them to
    # type it there. Now a first-name-only profile lands here instead: keep
    # the first name, ask just for the last name.
    send_message(
        chat_id,
        _with_note(note, f"Hi {html.escape(guess_first, quote=False)}. What is your <b>last name</b>?"),
        _signup_kb(get_user(chat_id), [[("Let me type my full name", "name:no")]]),
    )


def ask_name_step(chat_id, u: dict, from_user=None) -> None:
    """Phone and side are known: ask the name, offering Telegram's as a guess."""
    from_user = from_user or {}
    first = _clean_name(from_user.get("first_name"))
    last = _clean_name(from_user.get("last_name"))
    words = first.split()
    if last and len(words) >= 2 and words[-1].casefold() == last.casefold():
        first = " ".join(words[:-1])  # 'Himani Patel' + 'Patel'
    if _too_short(first) or len(f"{first} {last}") > NAME_MAX or typed_yes(first) or typed_no(first):
        first = last = ""
    if _too_short(last) or last.casefold() == first.casefold():
        last = ""
    u.pop("_guess_first", None)
    u.pop("_guess_last", None)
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


def resume_signup(chat_id, u: dict, from_user=None, note: str = "") -> None:
    """(Re-)ask the first piece of sign-up that is still missing: phone, then
    side, then name. Never re-asks something already answered."""
    d = _draft(u)
    step = u.get("step")
    gf, gl = u.get("_guess_first") or "", u.get("_guess_last") or ""
    if not d.get("phone"):
        if step == "phone_check" and u.get("_guess_phone"):
            ask_phone_check(chat_id, u, note)
        elif step == "phone" and note:
            send_message(chat_id, _with_note(note, PHONE_HELP), _phone_kb(u))
        else:
            u["step"] = "phone"
            start_profile(chat_id, note)
    elif d.get("side") not in SIDE_NAMES:
        u["step"] = "side"
        ask_side(chat_id, note)
    elif step == "name_check" and gf and gl:
        ask_name_check(chat_id, u, gf, gl, note)
    elif step == "name_confirm" and gf and gl:
        ask_name_confirm(chat_id, gf, gl, note)
    elif step == "last_name_only" and gf:
        ask_last_name_only(chat_id, gf, note)
    elif step == "last_name_typed" and (gf or u.get("first_name")):
        ask_last_name_typed(chat_id, u, gf or u.get("first_name"), note)
    elif step in ("full_name", "first_name_typed"):
        ask_full_name(chat_id, u, note)
    else:
        if note:
            send_message(chat_id, note)
        ask_name_step(chat_id, u, from_user)


def show_profile(chat_id, u: dict) -> None:
    if u.get("step") in (None, "", "entry"):
        u["step"] = "profile_view"  # so a typed "yes" / "no" works like the buttons
    name = html.escape(_full_name(u), quote=False)
    send_message(
        chat_id,
        f"Name: <b>{name}</b>\nPhone: …{_phone4(u.get('phone'))}\n"
        f"Side: {SIDE_NAMES.get(u.get('side'), '')}\n\nDo you want to change these?",
        kb([[("Yes, change them", "profile:reset")], [("No, go back", "latest:menu:")]]),
    )


def cancel_profile_change(chat_id, u: dict) -> None:
    """Drop a half-done profile change: the saved profile was never touched."""
    keyboard_up = u.get("step") in ("phone", "phone_check")
    for key in ("_np", "_guess_first", "_guess_last", "_guess_phone"):
        u.pop(key, None)
    reset_answers(u)
    if keyboard_up:
        send_message(chat_id, "Nothing was changed.", remove_kb())
    else:
        u["_hello"] = "Nothing was changed.\n"
    ask_entry_choice(chat_id)


def stale_button(chat_id, u: dict, from_user=None) -> None:
    """A sign-up button tapped when it no longer applies: change nothing."""
    msg = "That button is from an earlier step."
    step = u.get("step")
    if not has_profile(u) or step in SIGNUP_STEPS:
        resume_signup(chat_id, u, from_user, msg)
    elif step in (None, "entry"):
        reset_answers(u)
        u["_hello"] = msg + "\n"
        ask_entry_choice(chat_id)
    else:
        send_message(chat_id, msg, kb([[("☰ Menu", "latest:menu:")]]))


_SERVICE_KEYS = ("pinned_message", "new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo",
                 "delete_chat_photo", "message_auto_delete_timer_changed", "successful_payment")


def handle_other(chat_id, u: dict, message: dict, from_user=None) -> None:
    """A photo, voice note, sticker ... : nothing the bot can read."""
    if any(k in message for k in _SERVICE_KEYS):
        return
    msg = "Please use the buttons, or type your answer."
    step = u.get("step")
    if not has_profile(u) or step in SIGNUP_STEPS:
        resume_signup(chat_id, u, from_user, msg)
    elif step in (None, "entry"):
        reset_answers(u)
        u["_hello"] = msg + "\n"
        ask_entry_choice(chat_id)
    else:
        send_message(chat_id, msg, kb([[("☰ Menu", "latest:menu:")]]))


def cancel_enabled() -> bool:
    return bool(FIELD_IDS.get("request_type"))


MENU_SICK = "🤒 I can't come today or tomorrow"
MENU_PLANNED = "📅 I'll be away on a later date"
MENU_CANCEL = "↩️ I can come after all"
MENU_CANCEL_OTHER = "↩️ I can come after all · another day"
MENU_MINE = "🗓 My absences"
MENU_SWAP = "🔁 Swap my shift"
LATEST_CHANGE = "✏️ Change dates"
LATEST_CANCEL = "↩️ I can come after all"
LATEST_UNDO = "🤒 Undo: I can't come"
BACK_IN_LABELS = {
    "sent": "Sent",
    "applied": "You're back on the schedule",
    "pending": "Cancel requested · Waiting for that month's schedule",
    "review": "Cancel requested · A coordinator is checking",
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
    ref is a cancel request, or an absence that shows as Cancelled / Cancel
    requested. Only when it really is cancelled and not already undone."""
    reqs = u.get("requests") or []
    rec = next((r for r in reqs if r.get("ref") == ref), None)
    if not rec:
        _menu_with_note(chat_id, u, NOTE_STALE)
        return
    if rec.get("kind") == "absence":
        absence = rec
        back = next((r for r in reversed(reqs) if r.get("kind") == "back_in"
                     and r.get("cancels") == ref and r.get("status") in BACK_IN_LABELS), None)
    else:
        back = rec if rec.get("status") in BACK_IN_LABELS else None
        absence = next((r for r in reqs if r.get("ref") == rec.get("cancels") and r.get("kind") == "absence"), None)
    key = absence["ref"] if absence else rec["ref"]
    cancelled = back is not None or (absence is not None and absence.get("status") == "cancelled")
    done = any(r.get("kind") == "absence" and r.get("undoes") == key
               and r.get("status") in ("sent", "applied", "pending", "review") for r in reqs)
    if not cancelled or done:
        _menu_with_note(chat_id, u, "That absence is not cancelled.")
        return
    src = back or absence
    try:
        first = datetime.date.fromisoformat(src["first"])
        last = datetime.date.fromisoformat(src["last"])
    except (KeyError, TypeError, ValueError):
        _menu_with_note(chat_id, u, NOTE_STALE)
        return
    first = max(first, _today())
    if last < first:
        _menu_with_note(chat_id, u, NOTE_PASSED)
        return
    reset_answers(u)
    u["_undo"] = key
    if first != last:
        u["answers"] = {"one_or_multiple": "Multiple days", "first_day": _fmt_date(first),
                        "last_day": _fmt_date(last), "part_of_day": "", "reason": ""}
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
        return
    # The ORIGINAL part of day, never a guess.
    part, time_text = (absence or {}).get("part_of_day") or "", (absence or {}).get("time_text") or ""
    if absence is None and (back or {}).get("part_of_day") in (PART_LABELS["am"], PART_LABELS["pm"]):
        part = back["part_of_day"]
    u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(first), "reason": ""}
    if part not in PART_LABELS.values() or (part == PART_LABELS["after"] and not time_text.strip()):
        u["step"] = "sickpart"
        ask_today_part(chat_id)
        return
    u["answers"]["part_of_day"] = part
    if part == PART_LABELS["after"]:
        u["answers"]["time_text"] = time_text
    u["step"] = "confirm"
    ask_confirm(chat_id, u)


def latest_absence(u: dict) -> "dict | None":
    """Newest upcoming absence reported through the bot (same data as My
    absences), not cancelled. None when there is none."""
    recs = [r for r in upcoming_absences(u, limit=None) if r.get("status") != "cancelled"]
    if not recs:
        return None
    # Newest = later in the list (a request moves to the end when its form
    # result arrives; timestamps only go down to the second).
    reqs = u.get("requests") or []
    return max(recs, key=lambda r: next((i for i, x in enumerate(reqs) if x is r), -1))


def ask_entry_choice(chat_id):
    u = get_user(chat_id)
    hello = u.pop("_hello", "")
    pending = u.pop("_pending_trade", None)
    if pending and SWAP_ENABLED:
        # Came in through a trade link before having a profile.
        show_trade_offer(chat_id, u, pending)
        return
    rows = []
    latest_line = ""
    waiting_line = ""
    if SWAP_ENABLED:
        waiting_line, rows = _swap_menu(chat_id, u)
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
            # Same order as under a result message.
            rows.append([(LATEST_CANCEL, f"latest:cancel:{latest['ref']}"),
                         (LATEST_CHANGE, f"latest:change:{latest['ref']}")])
    latest_line, rows = _menu_absence_extras(u, latest_line, rows)
    rows += [
        [(MENU_SICK, "entry:sick")],
        [(MENU_PLANNED, "entry:planned")],
    ]
    if SWAP_ENABLED:
        rows.append([(MENU_SWAP, "entry:swap")])
    if cancel_enabled():
        if latest is None:
            rows.append([(MENU_CANCEL, "entry:cancel")])
        elif any(r is not latest and r.get("status") != "cancelled" and not cancel_waiting(u, r)
                 for r in upcoming_absences(u, limit=None)):
            # The row above already cancels the latest one: never the same
            # button twice. This one is for the other absences.
            rows.append([(MENU_CANCEL_OTHER, "entry:cancel")])
    if SHOW_MY_ABSENCES:
        rows.append([(MENU_MINE, "mine:list")])
    who = ""
    if u.get("first_name") and u.get("side") in SIDE_LABELS:
        name = html.escape(f"{u['first_name']} {u.get('last_name', '')}".strip(), quote=False)
        who = f"\n<i>{name} · {SIDE_SHORT[u['side']]}</i>"
    rows.append([("👤 My details", "profile:show")])
    note = f"\n<i>Test mode: today is treated as {_TEST_TODAY.strftime('%a %b %d, %Y')}.</i>" if _TEST_TODAY else ""
    send_message(chat_id, hello + waiting_line + latest_line + "What do you need to do?" + who + note, kb(rows))


def ask_cancel_start(chat_id):
    send_message(
        chat_id,
        "Glad you can make it! Is it one day, or multiple days?",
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


PART_BUTTONS = {"full": "Whole day", "am": "Morning (AM) only", "pm": "Afternoon (PM) only"}


def ask_today_part(chat_id):
    send_message(
        chat_id,
        "Which part of the day?",
        kb([[(PART_BUTTONS[k], f"sickpart:{k}")] for k in ("full", "am", "pm")]),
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
    "can't come", "cant come", "cannot come", "won't come", "wont come",
    "not coming", "absent",
)
# Negations and other meanings: never an absence, show the menu instead.
_QUICK_NOT_ANYWHERE = ("not sick", "no longer", "feeling better", "yesterday", "was absent", "?")
_QUICK_NOT_OUTSIDE_TRIGGER = ("coming", "can come", "will come")


_MONTH_RE = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_OTHER_DAY_RE = re.compile(
    r"\b(?:after|next|till|until|through|thru|week|weekend|"
    r"mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)\b"
    r"|\b(?:today|tomorrow)\s+to\b"
    r"|\b\d{1,2}\s*[/\-.]\s*\d{1,2}\b|\b\d{1,2}(?:st|nd|rd|th)\b"
    r"|\b" + _MONTH_RE + r"\.?\s+\d|\b\d{1,2}\s+(?:of\s+)?" + _MONTH_RE + r"\b")
_CANT_COME_RE = re.compile(r"\b(?:i\s+)?(?:can't|cant|cannot|can not|won't|wont)\s+(?:come|make it)\b")
_DAY_FILLER = {"please", "pls", "plz", "ok", "okay", "yes", "yeah", "ji", "i", "i'm", "im", "am", "sick", "just", "only"}
WHEN_TAP = ("Please tap <b>Today</b> or <b>Tomorrow</b>. For another day, tap ☰ Menu and choose "
            "'I'll be away on a later date'.")
NOTE_OTHER_DAY = "For a day other than today or tomorrow, tap 📅 I'll be away on a later date."


def _other_day(t: str) -> bool:
    """The (lower-cased) message names a day that is not simply today or
    tomorrow: a weekday, a date, 'day after', 'next', 'till', or both words."""
    return bool(_OTHER_DAY_RE.search(t)) or ("today" in t and "tomorrow" in t)


def _just_day(t: str) -> "str | None":
    """'today' / 'tomorrow' when the message is essentially just that word
    (please / ok / yes / "I can't come" allowed around it), else None."""
    rest = _CANT_COME_RE.sub(" ", t)
    if _other_day(rest) or re.search(r"\bnot\b|\d", rest):
        return None
    words = [w for w in re.findall(r"[a-z']+", rest) if w not in _DAY_FILLER]
    if words == ["today"]:
        return "today"
    if words in (["tomorrow"], ["tmrw"]):
        return "tomorrow"
    return None


def parse_quick_absence(text: str):
    """Free-typed call-out ("sick today", "can't come tomorrow", "calling out").
    Returns None (not a call-out), ("day", date), ("when",) when no day was
    named, or ("other",) when it names any day that is not simply today or
    tomorrow (never guessed: the volunteer is sent to the calendar)."""
    t = " ".join(str(text or "").lower().replace("\u2019", "'").replace("\u2018", "'").split())
    if not any(k in t for k in _QUICK_ABSENCE_TRIGGERS) or any(k in t for k in _QUICK_NOT_ANYWHERE):
        return None
    rest = t
    for k in _QUICK_ABSENCE_TRIGGERS:
        rest = rest.replace(k, " ")
    if any(k in rest for k in _QUICK_NOT_OUTSIDE_TRIGGER):
        return None
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    if _other_day(t) or re.search(r"\bnot\b", rest):
        return ("other",)
    if "tomorrow" in t:
        return ("day", tomorrow)
    if "today" in t:
        return ("day", today)
    return ("when",)


def try_quick_absence(text: str) -> "datetime.date | None":
    """The single day named in a free-typed call-out, else None. Only ever
    consulted when no step is in progress (see _absence_typed)."""
    hit = parse_quick_absence(text)
    return hit[1] if hit and hit[0] == "day" else None


def ask_absence_start(chat_id, lead: str = ""):
    get_user(chat_id)["step"] = "days"  # so typed text here is understood, not thrown to the menu
    send_message(
        chat_id,
        lead + "One day, or multiple days?",
        kb([[("Just one day", "days:one"), ("Multiple days", "days:multi")]]),
    )


def ask_single_day(chat_id, u):
    today = _today()
    u["cal_year"], u["cal_month"] = today.year, today.month
    send_message(
        chat_id,
        ("Which day can you come after all? Tap a date:" if u.get("_cancel") else "Which day will you be away? Tap a date:"),
        build_calendar_kb(today.year, today.month),
    )


def ask_first_day(chat_id, u):
    today = _today()
    u["cal_year"], u["cal_month"] = today.year, today.month
    u.pop("_range_start", None)
    send_message(
        chat_id,
        ("What's the first day you can come after all? Tap a date:" if u.get("_cancel") else "What's the first day you'll be away? Tap a date:"),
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
        "Which part of the day?",
        kb([[(PART_BUTTONS[k], f"part:{k}")] for k in ("full", "am", "pm")]
           + [[("Available after a time", "part:after")]]),
    )


def ask_time_text(chat_id):
    send_message(chat_id, "From what time can you come? (e.g. 6pm)", kb([[("☰ Menu", "latest:menu:")]]))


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
    dates = _nice(a["single_day"]) if one else _nice_range(a["first_day"], a["last_day"])
    who = f"{html.escape(u['first_name'], quote=False)} {html.escape(u['last_name'], quote=False)} · {side_label}"
    if u.get("_cancel"):
        return (
            f"<b>Cancelling your absence</b>\n"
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
    if not _answers_ok(u):
        # Never store or show a blank request (old button after a reset).
        _menu_with_note(chat_id, u, NOTE_STALE)
        return
    dup = _duplicate_absence(u)
    if dup is not None:
        rows = [[(LATEST_CANCEL, f"latest:cancel:{dup['ref']}")]] if cancel_enabled() else []
        reset_answers(u)
        send_message(chat_id, f"You already reported {html.escape(dup.get('summary', ''), quote=False)}.",
                     kb(rows + [[("☰ Menu", "latest:menu:")]]))
        return
    ref = new_request(chat_id, u)
    u["_last_ref"] = ref  # the one request "/start sent" may mark as sent
    rows = [[{"text": "👉 Open form and press Submit", "url": build_prefill_url(u, ref)}]]
    tail = "\n\n⚠️ <b>Not sent yet.</b> Tap the button, then press <b>Submit</b> on the form."
    when = html.escape(request_summary(u), quote=False)
    if u.get("_swap", {}).get("instead"):
        body = summary_text(u)
    elif u.get("_cancel"):
        head = "<b>Cancelling your absence</b>"
        if u.get("_change"):
            # "Change dates": step 1 cancels the old request, step 2 reports new dates.
            head = "<b>Step 1 of 2:</b> cancelling your absence"
            tail += " Then tap <b>Report the new dates</b>."
            rows.append([{"text": "Report the new dates", "callback_data": "change:new"}])
        body = f"{head}\nYou'll be back on the schedule for {when}."
    else:
        reason = (u["answers"].get("reason") or "").strip()
        if reason:
            when += " · " + html.escape(reason, quote=False)
        body = ("<b>Marking you off again</b>" if u.get("_undo") else "<b>Reporting an absence</b>") + f"\n{when}"
    rows.append([{"text": "☰ Menu", "callback_data": "confirm:no"}])
    markup = {"inline_keyboard": rows}
    hint = ""
    if RECEIPT_LINK_HINT and ref:
        # Telegram cannot show text below a button, so this is the message's
        # last line, which sits right above the button.
        hint = "\n<i>After Submit, tap Back to Telegram on the thank-you page to get a receipt.</i>"
    send_message(chat_id, body + tail + hint, markup)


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
    PART_LABELS["full"]: "Whole day",
    PART_LABELS["am"]: "AM",
    PART_LABELS["pm"]: "PM",
}
MY_STATUS_LABELS = {
    "sent": "Sent",
    "applied": "Done, you're marked off",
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
        part = a.get("part_of_day") or ""
        if u.get("_cancel"):
            # A cancel names the part only when it is half a day (AM or PM).
            short = _PART_SHORT.get(part, "") if part in (PART_LABELS["am"], PART_LABELS["pm"]) else ""
        elif part == PART_LABELS["after"]:
            short = f"From {a.get('time_text', '').strip()}".strip()
        else:
            short = _PART_SHORT.get(part, part)
        if short:
            text = f"{text} · {short}"
        return text
    return _nice_range(a.get("first_day", ""), a.get("last_day", ""))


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
            if u.get("_change"):
                rec["change"] = True
        if not u.get("_cancel") and isinstance(u.get("_undo"), str):
            rec["undoes"] = u["_undo"]
        if not u.get("_cancel") and a.get("_replaces"):
            rec["replaces"] = a["_replaces"]
        if not u.get("_cancel") and u.get("_swap", {}).get("instead"):
            rec["swap"] = u["_swap"]["instead"]
            rec["swap_who"] = f"{_full_name(u)} · {SIDE_NAMES.get(u.get('side'), '')}"
            if u["_swap"].get("group"):
                rec["swap_group"] = u["_swap"]["group"]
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
    """/start sent: only the request from the most recent last-step screen
    becomes 'sent', and only once (never an older, abandoned one)."""
    ref = u.pop("_last_ref", None)
    if not ref:
        return None
    now = _utcnow()
    with _req_lock:
        rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
        created = _created(rec) if rec else None
        if rec and rec.get("status") == "opened" and created and now - created <= RECEIPT_WINDOW:
            rec["status"] = "sent"
            return rec
    return None


def receipt_text(rec) -> str:
    if rec.get("kind") == "back_in":
        return (
            f"Got it. Your request to come in on {html.escape(rec.get('summary', ''), quote=False)} "
            "was sent to the seva coordinators. I'll message you here when the "
            "schedule is updated."
        )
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
        if status == "Pending":
            return f"📌 Saved. You'll be put back on the schedule for {s} when that month's schedule is ready."
        return f"👀 We got your request to come in on {s}. A coordinator will confirm."
    if status == "Applied":
        return f"✅ You're marked off for {s}. Thank you for letting us know."
    if status == "Pending":
        return f"📌 Saved for {s}. You'll be marked off when that month's schedule is ready."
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
        if rec.get("change") and not rec.get("step2_started"):
            # Step 1 of "Change dates" is in: lead straight to step 2.
            rows = [[("Report the new dates", "change:new")]]
        else:
            rows = [[(LATEST_UNDO, f"latest:undo:{ref}")]]
    elif rec.get("status") in ("applied", "pending", "review", "sent"):
        rows = [[(LATEST_CANCEL, f"latest:cancel:{ref}"), (LATEST_CHANGE, f"latest:change:{ref}")]]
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
    if RESULT_MATCH_PHONE and not payload.get("ref") and (payload.get("phone4") or payload.get("phone")):
        try:
            return apply_phone_result(payload)
        finally:
            _flush_group_outbox()  # "could not be matched" note for the coordinators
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


def _swap_partner_req(rec: dict) -> "dict | None":
    """The other volunteer's request for the same approved swap, if any."""
    other = users.get(rec.get("partner_chat")) or {}
    for r in other.get("requests") or []:
        if r.get("ref") == rec.get("partner_ref"):
            return r
    return None


def _queue_group_note(reqs: list, rec: dict, kind: str, status: str) -> None:
    """Tell the coordinators' group what actually happened to an approved
    swap (caller holds _req_lock; sent later by _flush_group_outbox). When
    one half of a two-person swap is cancelled, the other volunteer is told."""
    esc = lambda v: html.escape(str(v or ""), quote=False)  # noqa: E731
    if kind == "absence" and rec.get("swap_group") and not rec.get("group_told"):
        rec["group_told"] = True
        who, shift, want = esc(rec.get("swap_who")), esc(_req_shift(rec)), esc(rec.get("swap"))
        if status == "Applied":
            text = f"📝 <b>{who}</b> submitted the form: marked off {shift}.\n➕ Please add them to: {want}"
        elif status == "Pending":
            text = (f"📝 <b>{who}</b> submitted the form for {shift}. That month's schedule isn't loaded yet, "
                    f"so they'll be marked off when it is.\n➕ Please add them to: {want}")
        else:
            text = (f"📝 <b>{who}</b> submitted the form for {shift}, "
                    f"but the schedule was <b>not updated automatically</b>. Please check it by hand.\n➕ They want: {want}")
        approved = rec.get("swap_shift")
        if approved and rec.get("picked_summary") and _req_shift(rec) != approved:
            text += f"\n⚠️ The form says {shift}; the approved swap was {esc(approved)}."
        if rec.get("partner_chat") is not None:
            other = _swap_partner_req(rec)
            if other is not None and other.get("group_told"):
                text += "\n✅ Both forms are in."  # the other note is delivered or queued
            elif other is not None and (other.get("rid") or other.get("status") not in ("opened",)):
                text += f"\n⚠️ {esc(rec.get('partner_name'))}'s form has not arrived yet."
            else:
                text += f"\n⚠️ {esc(rec.get('partner_name'))} has not submitted their form yet."
        _group_outbox.append((rec["swap_group"], text))
    elif kind == "back_in" and rec.get("cancels") and not rec.get("group_told"):
        target = next((r for r in reqs if r.get("ref") == rec["cancels"]), None)
        if target is not None and target.get("swap_group"):
            rec["group_told"] = True
            sure = "is back on" if status == "Applied" else "asked to come back on"
            text = (f"↩️ <b>{esc(target.get('swap_who'))}</b> cancelled their swap and {sure} {esc(_req_shift(target))}.\n"
                    f"If you already added them to {esc(target.get('swap'))}, please remove them.")
            if target.get("partner_chat") is not None:
                text += _queue_partner_cancel(target)
            _group_outbox.append((target["swap_group"], text))
        elif target is not None and target.get("partner_chat") is not None and not rec.get("partner_told"):
            # Two-person swap with no coordinators' group: still tell the other volunteer.
            rec["partner_told"] = True
            _queue_partner_cancel(target)


def _queue_partner_cancel(target: dict) -> str:
    """One volunteer cancelled their half of a two-person swap: queue a
    message to the other one and return the extra line for the group note.
    Caller holds _req_lock."""
    esc = lambda v: html.escape(str(v or ""), quote=False)  # noqa: E731
    name, p_shift = esc(target.get("partner_name")), esc(target.get("partner_shift"))
    other = _swap_partner_req(target)
    if other is not None and other.get("status") == "cancelled":
        return f"\n{name} already cancelled their half ({p_shift})."
    submitted = other is not None and (other.get("rid") or other.get("status") != "opened")
    rows = []
    if other is not None and not submitted:
        other["swap_off"] = True  # the menu stops offering their form
    if submitted and cancel_enabled():
        rows.append([("↩️ I can come after all", f"latest:cancel:{other['ref']}")])
    rows.append([("☰ Menu", "latest:menu:")])
    owner = users.get(_ref_index.get(target.get("ref"))) or {}
    first = esc(owner.get("first_name") or str(target.get("swap_who") or "").split(" ")[0]) or "The other volunteer"
    _group_outbox.append((target["partner_chat"],
        f"{first} cancelled the swap. Your shift {p_shift} is unchanged if you have not submitted your form; "
        "if you already did, tap ↩️ I can come after all.", kb(rows)))
    if submitted:
        return f"\n⚠️ {name} is still marked off {p_shift}."
    return f"\n⚠️ {name} still has {p_shift} (form not submitted)."


def _deliver_note(item: dict) -> bool:
    """One queued note. True only when Telegram accepted it."""
    chat = item.get("chat")
    for _ in range(2):
        payload = {"chat_id": chat, "text": _tag(item.get("text", "")), "parse_mode": "HTML"}
        if item.get("markup"):
            payload["reply_markup"] = item["markup"]
        result = call("sendMessage", payload) or {}
        if result.get("ok"):
            return True
        new_id = (result.get("parameters") or {}).get("migrate_to_chat_id")
        if not new_id:
            return False
        for side, gid in list(SWAP_APPROVAL_CHATS.items()):
            if gid == chat:
                SWAP_APPROVAL_CHATS[side] = new_id
        chat = item["chat"] = new_id
    return False


def _flush_group_outbox() -> None:
    """Send what is queued, oldest first. A note that cannot be delivered is
    kept (and saved) and tried again on the next flow result or the next
    contact with the group, for up to a week."""
    now = _utcnow()
    with _req_lock:
        items = list(_group_pending) + [
            {"chat": i[0], "text": i[1], "markup": i[2] if len(i) > 2 else None,
             "at": now.isoformat(timespec="seconds")} for i in _group_outbox]
        _group_outbox.clear()
        _group_pending.clear()
    failed, down = [], set()
    for item in items:
        try:
            age = now - datetime.datetime.fromisoformat(item.get("at", ""))
        except (TypeError, ValueError):
            age = datetime.timedelta(0)
        if age > OUTBOX_KEEP:
            continue
        if item.get("chat") in down or not _deliver_note(item):
            down.add(item.get("chat"))  # keep the order within one chat
            failed.append(item)
    if failed:
        logger.warning("%d note(s) could not be delivered; kept for a retry", len(failed))
        with _req_lock:
            _group_pending[:0] = failed[-OUTBOX_MAX:]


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
    _absence_after_result(reqs, rec)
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
# kind, not yet matched to a form response (status opened/sent), whose
# volunteer's saved phone ends in phone4.
#  (a) Same dates, request made in the last 7 days: that request (if exactly
#      one volunteer has one).
#  (b) No request with those dates: accepted only as "the volunteer changed the
#      date on the form", i.e. exactly ONE volunteer has that phone4, they have
#      exactly ONE candidate, and it was made in the last 2 hours.
# Anything else -> nobody is messaged (logged only). The Forms response id
# (rid) is saved on the request, so the same response never produces a second
# message. A cancel only marks an absence Cancelled when the dates overlap.


def _phone4(phone) -> str:
    digits = re.sub(r"[^0-9]", "", str(phone or ""))
    return digits[-4:] if len(digits) >= 4 else ""


def _digits(value) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def _phone_match(payload: dict):
    """How a flow result finds its volunteer: the form's full phone number
    when the flow sends it (last 10 digits must equal the saved phone's last
    10), else the last 4 digits. Returns a function(user) -> bool, or None
    when neither is usable."""
    full = _digits(payload.get("phone"))
    if 10 <= len(full) <= 15:
        return lambda u: _digits(u.get("phone"))[-10:] == full[-10:]
    phone4 = str(payload.get("phone4") or "").strip()
    if _RSS_PHONE4_RE.fullmatch(phone4):
        return lambda u: _phone4(u.get("phone")) == phone4
    return None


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
    is_owner = _phone_match(payload)
    rid = str(payload.get("rid") or "").strip()
    kind = str(payload.get("kind") or "").strip()
    status = _normalize_status(payload.get("status"))
    first = _parse_form_date(payload.get("first"))
    last = _parse_form_date(payload.get("last")) or first
    if (is_owner is None or not _RSS_RID_RE.fullmatch(rid)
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
            owners = []
            for chat_id, u in users.items():
                if not is_owner(u):
                    continue
                owners.append(chat_id)
                for r in u.get("requests") or []:
                    created = _created(r)
                    if (r.get("kind") != kind or r.get("rid") or r.get("status") not in ("opened", "sent")
                            or created is None or abs(when - created) > MATCH_WINDOW):
                        continue
                    by_user.setdefault(chat_id, []).append(r)
            _swap_late_candidates(by_user, is_owner, kind, first, last, when)  # approved swaps: 7 days, exact date
            same = {c: [r for r in rs if r.get("first") == first.isoformat() and r.get("last") == last.isoformat()]
                    for c, rs in by_user.items()}
            same = {c: rs for c, rs in same.items() if rs}
            if same:
                pool = same
            elif (len(owners) == 1 and len(by_user.get(owners[0], [])) == 1
                  and abs(when - _created(by_user[owners[0]][0])) <= EDITED_FORM_WINDOW):
                pool = by_user  # the volunteer changed the date on the form
            else:
                pool = {}
            pool = _swap_narrow(pool, rid, first, last, part)  # same last 4 digits on both sides of a swap
            if len(pool) != 1:
                logger.info("Phone-matched result: %d possible volunteers, nobody messaged", len(pool))
                return False
            chat_id, recs = next(iter(pool.items()))
            u = users[chat_id]
            # Two requests for the same day (AM and PM): the form's part decides.
            recs = [r for r in recs if part and r.get("part_of_day") == part] or recs
            rec = max(recs, key=lambda r: r.get("created", ""))
            rec["rid"] = rid
            picked = rec.get("summary", "")
            # A blank part/time from the flow means "not reported", not "changed".
            form = _form_summary(kind, first, last, part or rec.get("part_of_day", ""),
                                 time_text or rec.get("time_text", ""))
            note = ""
            if form != picked:
                note = f"\n<i>(You changed it on the form. You first picked {html.escape(picked, quote=False)}.)</i>"
                rec["picked_summary"] = picked
            # Word everything (here and in My absences) from the form's answers.
            rec["summary"] = form
            rec["first"], rec["last"] = first.isoformat(), last.isoformat()
            if part:
                rec["part_of_day"] = part
            _absence_before_result(u.get("requests") or [], rec)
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
    if sent or _group_pending:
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
    if RESULT_MATCH_PHONE and not get("ref") and (get("phone4") or get("phone")):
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
    """GET /flow-result-rss?phone4=&phone=&rid=&kind=&status=&rows=&first=&last=&part=&time=[&k=]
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
            "phone4": get("phone4"), "phone": _digits(get("phone"))[:15], "rid": rid, "kind": get("kind"), "status": get("status"),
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
        if r.get("kind") != "absence" or r.get("status") not in MY_STATUS_LABELS or r.get("superseded"):
            continue
        try:
            last = datetime.date.fromisoformat(r.get("last", ""))
        except ValueError:
            continue  # typed, unparseable date: can't tell if it's upcoming
        if last >= today:
            out.append(r)
    out.sort(key=lambda r: (r.get("first", ""), r.get("created", "")))
    return out if limit is None else out[:limit]


MY_ABSENCES_MAX = 8
SHOW_MORE = "Show more ›"


def cancel_waiting(u: dict, rec: dict) -> bool:
    """A cancel for this absence was submitted and is not applied yet."""
    return rec.get("status") != "cancelled" and any(
        r.get("kind") == "back_in" and r.get("cancels") == rec.get("ref") and r.get("status") in ("pending", "review")
        for r in u.get("requests") or [])


def _short_label(rec) -> str:
    """'Dec 30 · AM' for buttons: dates, plus the part when it is not the whole day."""
    text = _short_dates(rec)
    if rec.get("first") == rec.get("last"):
        part = rec.get("part_of_day") or ""
        if part == PART_LABELS["after"] and rec.get("time_text"):
            text += f" · From {rec['time_text']}"
        elif part in (PART_LABELS["am"], PART_LABELS["pm"]):
            text += f" · {_PART_SHORT[part]}"
    return text


def show_my_absences(chat_id, u: dict, start: int = 0) -> None:
    u["step"] = "mine"
    recs = upcoming_absences(u, limit=None)
    total = len(recs)
    if total > MY_ABSENCES_MAX:
        # Too many for one message: active ones first (never hidden behind
        # cancelled ones), 8 at a time, "Show more" for the next 8.
        recs = ([r for r in recs if r.get("status") != "cancelled"]
                + [r for r in recs if r.get("status") == "cancelled"])
        start = start if 0 <= start < total else 0
        recs = recs[start:start + MY_ABSENCES_MAX]
    else:
        start = 0
    more = total - start - len(recs)
    rows = []
    lines = []
    for r in recs:
        waiting = cancel_waiting(u, r)
        label = "Cancel requested" if waiting else MY_STATUS_LABELS[r["status"]]
        if SWAP_ENABLED and r.get("swap"):
            lines.append(f"{_esc(_req_shift(r))} · swap → {_esc(r['swap'])} · {label}")
        else:
            lines.append(f"{html.escape(r.get('summary', ''), quote=False)} · {label}")
        if not cancel_enabled():
            continue
        if waiting or r["status"] == "cancelled":
            rows.append([(f"{LATEST_UNDO} · {_short_label(r)}", f"mine:undo:{r['ref']}")])
        else:
            rows.append([(f"↩️ I can come · {_short_label(r)}", f"mine:in:{r['ref']}")])
    if more:
        lines.append(f"…and {more} more")
    if SWAP_ENABLED:
        for r in _approved_unsent(u) if start == 0 else []:
            head = "✅ Swap approved" if r.get("swap_group") else "🔁 Swap ready"
            lines.append(f"{head}, not sent yet: {_shift_text(r['single_day'], _PART_KEY[r['part_of_day']])}"
                         f" → {_esc(r.get('swap'))}")
            rows.append([{"text": _FORM_BTN, "url": _unsent_url(u, r)}])
        for _aid, sw in pending_swaps(u):
            lines.append(f"⏳ Swap waiting for a coordinator: {_shift_text(sw['give_day'], sw['give_part'])}"
                         f" → {html.escape(sw.get('instead', ''), quote=False)}")
    text = "\n".join(lines) if lines else "You have no upcoming absences."
    text += "\n\n<i>Only shows what you reported through this bot.</i>"
    if more:
        rows.append([(SHOW_MORE, f"mine:more:{start + MY_ABSENCES_MAX}")])
    rows.append([("☰ Menu", "mine:back")])
    send_message(chat_id, text, kb(rows))


def _back_to_menu(chat_id, u: dict) -> None:
    reset_answers(u)
    ask_entry_choice(chat_id)


def start_back_in_from(chat_id, u: dict, ref: str, change: bool = False, fallback=None) -> None:
    """'I can come after all' on a listed absence: the cancel form with that
    absence's dates and part of day already filled in (past days dropped).
    change=True is step 1 of "Change dates" (the last-step screen then offers
    Report the new dates). A button that no longer applies gets one plain
    sentence and the menu."""
    rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
    if not rec or rec.get("kind") != "absence" or not cancel_enabled():
        _menu_with_note(chat_id, u, NOTE_STALE)
        return
    if rec.get("status") == "cancelled":
        _menu_with_note(chat_id, u, "That absence is already cancelled.")
        return
    try:
        first = datetime.date.fromisoformat(rec["first"])
        last = datetime.date.fromisoformat(rec["last"])
    except (KeyError, TypeError, ValueError):
        _menu_with_note(chat_id, u, NOTE_STALE)
        return
    first = max(first, _today())
    if last < first:
        _menu_with_note(chat_id, u, NOTE_PASSED)
        return
    reset_answers(u)
    u["_cancel"] = True
    u["_cancels"] = ref
    if change:
        u["_change"] = True
        u["_change_summary"] = rec.get("summary", "")
    if first == last:
        part = rec.get("part_of_day")
        u["answers"] = {
            "one_or_multiple": "Just one day",
            "single_day": _fmt_date(first),
            # Cancel THAT half of the day when the absence was AM or PM only.
            "part_of_day": part if part in (PART_LABELS["am"], PART_LABELS["pm"]) else PART_LABELS["full"],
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
# Absence / cancel / undo screens: typed text and old buttons
# --------------------------------------------------------------------------
#
# _absence_typed and _absence_callback run first for every absence, cancel,
# change, undo and My absences screen (one call each from handle_text and
# handle_callback). Rules:
#   - typed text where a tap is expected is understood when it can be
#     ("tomorrow", "am", "12/30", "skip"), otherwise the volunteer is asked to
#     tap and the conversation state is KEPT;
#   - a button whose answers are no longer there gets one plain sentence and
#     the menu, and never leaves a blank request behind.

NOTE_STALE = "That button is from an earlier step."
NOTE_PASSED = "That day has passed."
NOTE_NEWEST = "Please use the newest message."
TAP_BUTTONS = "Please <b>tap one of the buttons</b> above."
TAP_CALENDAR = "Please <b>tap a date</b> on the calendar above."
_CAL_STEPS = ("single_day", "first_day", "last_day")
_ABSENCE_STEPS = _CAL_STEPS + ("days", "sickday", "sickpart", "part_of_day", "time_text", "reason",
                               "confirm", "mine", "cancel_pick")
_ABSENCE_KINDS = ("entry", "sickday", "sickpart", "reasonquick", "days", "cal", "part", "reason",
                  "latest", "change", "mine", "confirm", "far")
_MONTH_WORDS = {name[:3].lower(): i + 1 for i, name in enumerate(_MONTH_NAMES)}
MAX_REASON = 300
FAR_AHEAD = datetime.timedelta(days=183)  # a typed date further away than this is asked back
REASON_AGAIN = "Type the reason in a few words, or tap Skip."
_REASON_MENU_WORDS = ("menu", "cancel", "back", "stop")
_REASON_NOT_WORDS = ("ok", "okay", "yes", "y", "?", "help", "hi", "hello")


def _menu_kb():
    return kb([[("☰ Menu", "latest:menu:")]])


def _menu_with_note(chat_id, u: dict, note: str) -> None:
    """Back to the menu with one plain sentence above it (same message)."""
    reset_answers(u)
    u["_menu_note"] = note
    try:
        ask_entry_choice(chat_id)
    finally:
        u.pop("_menu_note", None)


def _half_changed(u: dict) -> list:
    """Old absences of a "Change dates" where only the NEW dates went through:
    the volunteer is still marked off for the old one."""
    reqs = u.get("requests") or []
    active = {r["ref"]: r for r in upcoming_absences(u, limit=None) if r.get("status") != "cancelled"}
    out = []
    for r in reqs:
        old = active.get(r.get("replaces"))
        if (old is None or old in out or r.get("ref") not in active
                or r.get("status") not in ("applied", "pending", "review")):
            continue
        if any(b.get("kind") == "back_in" and b.get("cancels") == old["ref"]
               and b.get("status") in ("applied", "pending", "review") for b in reqs):
            continue
        out.append(old)
    return out


def _menu_absence_extras(u: dict, latest_line: str, rows: list):
    """Menu lines and buttons owned by the absence flows: a one-off note
    ("That button is from an earlier step.") and the half-done change warning."""
    note = u.pop("_menu_note", "")
    head = f"{note}\n" if note else ""
    extra, extra_rows = "", []
    if cancel_enabled():
        for old in _half_changed(u):
            extra += f"⚠️ Your old absence {html.escape(old.get('summary', ''), quote=False)} is still active.\n"
            extra_rows.append([(f"{LATEST_CANCEL} · {_short_label(old)}", f"latest:cancel:{old['ref']}")])
    return head + latest_line + extra, rows + extra_rows


def _absence_before_result(reqs: list, rec: dict) -> None:
    """A newly matched form response (caller holds _req_lock). A cancel may
    only mark an absence Cancelled when its dates overlap that absence; the
    matched request becomes the newest thing the volunteer did."""
    if rec.get("kind") == "back_in" and rec.get("cancels"):
        target = next((r for r in reqs if r.get("ref") == rec["cancels"]), None)
        if target is not None and not (rec.get("first", "") <= target.get("last", "")
                                       and target.get("first", "") <= rec.get("last", "")):
            rec.pop("cancels", None)
    if rec in reqs and reqs[-1] is not rec:
        reqs.remove(rec)
        reqs.append(rec)


def _absence_after_result(reqs: list, rec: dict) -> None:
    """An undo that went through replaces the record it undid, so the same
    shift is listed once (caller holds _req_lock)."""
    if rec.get("kind") == "absence" and rec.get("undoes"):
        old = next((r for r in reqs if r.get("ref") == rec["undoes"] and r.get("kind") == "absence"), None)
        if old is not None and old is not rec:
            old["superseded"] = True
            old["status"] = "cancelled"


def _duplicate_absence(u: dict) -> "dict | None":
    """The absence being reported is already there: same dates, overlapping
    part of day, not cancelled, and its form already went through. None for a
    cancel, an undo, a swap, or when a cancel for it is on its way."""
    if u.get("_cancel") or u.get("_undo") or u.get("_swap"):
        return None
    a = u.get("answers") or {}
    one = a.get("one_or_multiple") == "Just one day"
    first = _parse_mdy(a.get("single_day") if one else a.get("first_day"))
    last = _parse_mdy(a.get("single_day") if one else a.get("last_day"))
    if not first or not last:
        return None
    part = _PART_KEY.get(a.get("part_of_day") or "", "full")
    for r in u.get("requests") or []:
        if (r.get("kind") != "absence" or r.get("status") not in ("applied", "pending", "review")
                or r.get("superseded") or r.get("ref") == a.get("_replaces") or cancel_waiting(u, r)
                or r.get("first") != first.isoformat() or r.get("last") != last.isoformat()):
            continue
        if first != last or _overlap(0, part, 0, _PART_KEY.get(r.get("part_of_day") or "", "full")):
            return r
    return None


def _answers_ok(u: dict) -> bool:
    """The answers hold real dates (never build a form or a request without)."""
    a = u.get("answers") or {}
    if a.get("one_or_multiple") == "Just one day":
        return _parse_mdy(a.get("single_day")) is not None
    if a.get("one_or_multiple") == "Multiple days":
        first, last = _parse_mdy(a.get("first_day")), _parse_mdy(a.get("last_day"))
        return bool(first and last and last >= first)
    return False


def _one_day_ok(u: dict) -> bool:
    a = u.get("answers") or {}
    return a.get("one_or_multiple") == "Just one day" and _parse_mdy(a.get("single_day")) is not None


def _norm(text) -> str:
    return " ".join(str(text or "").lower().replace("\u2019", "'").replace("\u2018", "'").split())


def _part_word(t: str, sentence: bool = False) -> "str | None":
    """'am' / 'pm' / 'full' from typed words, None when unclear. sentence=True
    is for a whole typed message ("I am sick today" must not mean AM)."""
    t = re.sub(r"\b(i am|i'm|am i)\b", " ", t)
    if sentence:
        am = re.search(r"\bmornings?\b|\bam only\b|\bonly am\b|\b(today|tomorrow|the) am\b|\bam$", t)
    else:
        am = re.search(r"(?<![a-z0-9])(am|a\.m\.?|mornings?)(?![a-z])", t)
    pm = re.search(r"(?<![a-z0-9])(pm|p\.m\.?|afternoons?)(?![a-z])", t)
    if am and pm:
        return "full"
    if am:
        return "am"
    if pm:
        return "pm"
    if re.search(r"\b(whole|full|all day|entire|both)\b", t):
        return "full"
    return None


def _parse_typed_date(text) -> "datetime.date | None":
    """today, tomorrow, 12/30, 12/30/26, 12/30/2026, 12-30-2026, Dec 30,
    December 30. Without a year: the next such day on or after today."""
    t = _norm(text).rstrip(".")
    today = _today()
    if t == "today":
        return today
    if t in ("tomorrow", "tmrw"):
        return today + datetime.timedelta(days=1)
    year = None
    m = re.fullmatch(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})(?:\s*[/\-.]\s*(\d{4}|\d{2}))?", t)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if m.group(3):
            year = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
    else:
        m = (re.fullmatch(r"([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", t)
             or re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})\.?(?:,?\s+(\d{4}))?", t))
        if not m:
            return None
        word, day = (m.group(1), m.group(2)) if m.group(1).isalpha() else (m.group(2), m.group(1))
        month = _MONTH_WORDS.get(word[:3]) if _MONTH_NAMES[_MONTH_WORDS.get(word[:3], 1) - 1].lower().startswith(word) else None
        if not month:
            return None
        day = int(day)
        year = int(m.group(3)) if m.group(3) else None
    for y in ([year] if year else [today.year, today.year + 1]):
        try:
            d = datetime.date(y, month, day)
        except ValueError:
            continue
        if year or d >= today:
            return d
    return None


def _cal_limit() -> tuple:
    today = _today()
    return _shift_month(today.year, today.month, 12)


def _sickday_chosen(chat_id, u: dict, day) -> None:
    u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(day)}
    u.pop("_range_start", None)
    if TODAY_ASK_PART:
        u["step"] = "sickpart"
        ask_today_part(chat_id)
        return
    u["answers"]["part_of_day"] = PART_LABELS["full"]
    u["step"] = "reason"
    ask_reason_quick(chat_id)


def _part_chosen(chat_id, u: dict, step: str, key: str, time_text: str = "") -> None:
    a = u["answers"]
    a["part_of_day"] = PART_LABELS[key]
    a.pop("time_text", None)
    if key == "after" and not time_text:
        u["step"] = "time_text"
        ask_time_text(chat_id)
        return
    if key == "after":
        a["time_text"] = time_text
    if step == "sickpart" and (a.get("_quick") or u.get("_undo")):
        # Typed shortcut ("sick today") or an undo: nothing else to ask.
        a.setdefault("reason", "")
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
        return
    u["step"] = "reason"
    if step == "sickpart":
        ask_reason_quick(chat_id)
    else:
        ask_reason(chat_id)


def _date_chosen(chat_id, u: dict, step: str, picked, message_id=None) -> None:
    """A calendar day, tapped (message_id set) or typed."""
    a = u["answers"]
    verb = "Coming" if u.get("_cancel") else "Away"
    if not message_id and not (step == "last_day" and (_range_start(u) is None or picked < _range_start(u))):
        # Typed: show how it was understood (so "12/1" becoming next year is seen).
        _next_lead[chat_id] = f"📅 {_nice_y(picked)}\n"
    if step == "single_day":
        a["single_day"] = _fmt_date(picked)
        if message_id:
            edit_message(chat_id, message_id, f"📅 {verb} on <b>{_nice(picked)}</b>")
        after_single_day(chat_id, u)
        return
    if step == "first_day":
        # Stored as text, not a date object (the user table is saved as JSON).
        u["_range_start"] = picked.isoformat()
        a["first_day"] = _fmt_date(picked)
        u["step"] = "last_day"
        u["cal_year"], u["cal_month"] = picked.year, picked.month
        if message_id:
            edit_message(chat_id, message_id, f"First day: <b>{_nice(picked)}</b>\nNow tap your last day:",
                         build_calendar_kb(picked.year, picked.month, min_date=picked))
        else:
            ask_last_day(chat_id, u, min_date=picked)
        return
    start = _range_start(u)
    if start is None or not a.get("first_day"):
        raise KeyError("first_day")
    if picked < start:
        send_message(chat_id, f"The last day must be {_nice(start)} or later.", _menu_kb())
        return
    u.pop("_range_start", None)
    if picked == start:
        # First day = last day: that is "Just one day" (and has a part of day).
        a["one_or_multiple"] = "Just one day"
        a["single_day"] = _fmt_date(picked)
        a.pop("first_day", None)
        if message_id:
            edit_message(chat_id, message_id, f"📅 {verb} on <b>{_nice(picked)}</b>")
        after_single_day(chat_id, u)
        return
    a["last_day"] = _fmt_date(picked)
    a["part_of_day"] = ""
    if message_id:
        edit_message(chat_id, message_id, f"📅 {verb} <b>{_nice_range(start, picked)}</b>")
    after_dates(chat_id, u)


def ask_cancel_pick(chat_id, u: dict, start: int = 0) -> None:
    """Menu 'I can come after all': the volunteer's own upcoming absences as
    buttons (the bot already knows the dates, so no calendar)."""
    recs = [r for r in upcoming_absences(u, limit=None)
            if r.get("status") != "cancelled" and not cancel_waiting(u, r)]
    if not recs:
        send_message(chat_id, "You have no absences to cancel.", _menu_kb())
        return
    if len(recs) == 1:
        start_back_in_from(chat_id, u, recs[0]["ref"])
        return
    u["step"] = "cancel_pick"
    start = start if 0 <= start < len(recs) else 0
    rows = [[(r.get("summary", ""), f"latest:cancel:{r['ref']}")] for r in recs[start:start + MY_ABSENCES_MAX]]
    left = len(recs) - start - MY_ABSENCES_MAX
    if left > 0:
        rows.append([(SHOW_MORE, f"latest:more:{start + MY_ABSENCES_MAX}")])
    rows.append([("☰ Menu", "latest:menu:")])
    more = f"\n…and {left} more: tap {SHOW_MORE}" if left > 0 else ""
    send_message(chat_id, "Which day can you come after all?" + more, kb(rows))


def _absence_typed(chat_id, u: dict, text: str, step) -> bool:
    """Typed text on an absence / cancel / undo screen. True when handled."""
    if not has_profile(u) or needs_last_name(u):
        return False
    t = _norm(text)
    if step == "confirm":
        last = next((r for r in u.get("requests") or [] if r.get("ref") == u.get("_last_ref")), None)
        if last is None or last.get("status") != "opened":
            # That form already went through (or is gone): nothing is in progress.
            reset_answers(u)
            step = "entry"
    if step in (None, "entry"):
        # Nothing in progress: a free-typed call-out ("sick today").
        hit = parse_quick_absence(text)
        if hit is None:
            return False
        reset_answers(u)  # a stale cancel / change / swap flag must never leak in
        reason = "Sick" if "sick" in t else ""
        if hit[0] == "other":
            _menu_with_note(chat_id, u, NOTE_OTHER_DAY)
        elif hit[0] == "when":
            ask_sick_day(chat_id, u)
        elif hit[0] == "range":
            u["answers"] = {"one_or_multiple": "Multiple days", "first_day": _fmt_date(hit[1]),
                            "last_day": _fmt_date(hit[2]), "part_of_day": "", "reason": reason}
            u["step"] = "confirm"
            ask_confirm(chat_id, u)
        else:
            u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(hit[1]),
                            "reason": reason, "_quick": True}
            part = _part_word(t, sentence=True) if TODAY_ASK_PART else "full"
            if part:
                _part_chosen(chat_id, u, "sickpart", part)
            else:
                u["step"] = "sickpart"
                ask_today_part(chat_id)
        return True
    if step not in _ABSENCE_STEPS:
        return False
    a = u.get("answers")
    if not isinstance(a, dict):
        a = u["answers"] = {}
    if ((step in ("sickpart", "part_of_day", "time_text") and not _one_day_ok(u))
            or (step == "last_day" and (_range_start(u) is None or not a.get("first_day")))
            or (step in ("reason", "confirm") and not _answers_ok(u))):
        _back_to_menu(chat_id, u)  # state without its answers: start clean
        return True
    words = len(t.split())
    if step == "days":
        if words <= 5 and re.search(r"\b(one|1|single)\b", t):
            _days_chosen(chat_id, u, "one")
        elif words <= 5 and re.search(r"\b(multiple|many|several|few|more)\b|\b[2-9] days\b", t):
            _days_chosen(chat_id, u, "multi")
        else:
            send_message(chat_id, TAP_BUTTONS, _menu_kb())
    elif step == "sickday":
        word = _just_day(t)
        if word:
            _sickday_chosen(chat_id, u, _today() + datetime.timedelta(days=1 if word == "tomorrow" else 0))
        elif _other_day(t) or re.search(r"\b(today|tomorrow|tmrw|not|day|date)\b|\d", t):
            # Names some other day ("day after tomorrow", "12/30"): never guessed.
            send_message(chat_id, WHEN_TAP, _menu_kb())
        else:
            send_message(chat_id, TAP_BUTTONS, _menu_kb())
    elif step in ("sickpart", "part_of_day"):
        after = re.fullmatch(r"(?:available |i can come )?(?:after|from)\s+(.*\d.*)", t) if step == "part_of_day" else None
        part = _part_word(t) if words <= 6 else None
        if after:
            _part_chosen(chat_id, u, step, "after", text.strip()[-len(after.group(1)):][:40])
        elif part:
            _part_chosen(chat_id, u, step, part)
        else:
            send_message(chat_id, TAP_BUTTONS, _menu_kb())
    elif step in _CAL_STEPS:
        day = _parse_typed_date(text)
        u.pop("_far", None)
        if day is None or (day.year, day.month) > _cal_limit():
            send_message(chat_id, TAP_CALENDAR, _menu_kb())
        elif day < _today():
            send_message(chat_id, f"{NOTE_PASSED} Please tap a date on the calendar.", _menu_kb())
        elif day > _today() + FAR_AHEAD:
            u["_far"] = day.isoformat()
            send_message(chat_id, f"Did you mean <b>{_nice_y(day)}</b>?",
                         kb([[("✅ Yes", "far:yes")], [("✏️ No, pick again", "far:no")]]))
        else:
            _date_chosen(chat_id, u, step, day)
    elif step == "time_text":
        if re.search(r"\d", t):
            a["time_text"] = text.strip()[:40]
            u["step"] = "reason"
            ask_reason(chat_id)
        else:
            ask_time_text(chat_id)
    elif step == "reason":
        reason = text.strip()[:MAX_REASON]
        word = t.strip(" .!")
        if word in _REASON_MENU_WORDS:
            _menu_with_note(chat_id, u, "Nothing was sent.")
        elif word in _REASON_NOT_WORDS or sum(1 for ch in t if ch.isalpha()) < 2:
            # "ok", "?", "x": not a reason, and never sent to the form as one.
            send_message(chat_id, REASON_AGAIN, kb([[("Skip", "reason:skip")], [("☰ Menu", "latest:menu:")]]))
        else:
            a["reason"] = "" if word in ("skip", "no", "none", "nothing", "no reason", "n/a", "na") else reason
            u["step"] = "confirm"
            ask_confirm(chat_id, u)
    elif step == "confirm":
        send_message(chat_id, "⚠️ <b>Not sent yet.</b> Tap the 👉 button above, then press <b>Submit</b> on the form.\n"
                              "Already pressed Submit? Then you are done. I'll message you here.", _menu_kb())
    else:  # My absences, pick an absence to cancel
        send_message(chat_id, TAP_BUTTONS, _menu_kb())
    return True


def _days_chosen(chat_id, u: dict, value: str) -> None:
    keep = {k: v for k, v in (u.get("answers") or {}).items() if k.startswith("_")}
    u["answers"] = dict(keep, one_or_multiple="Just one day" if value == "one" else "Multiple days")
    u.pop("_range_start", None)
    if value == "one":
        u["step"] = "single_day"
        ask_single_day(chat_id, u)
    else:
        u["step"] = "first_day"
        ask_first_day(chat_id, u)


def _absence_callback(chat_id, u: dict, kind: str, value: str, message_id=None) -> bool:
    """Buttons of the absence / cancel / change / undo / My absences screens.
    True when handled. A button whose answers are gone -> one sentence + menu."""
    if kind not in _ABSENCE_KINDS or not has_profile(u):
        return False
    if kind == "entry" and (value != "cancel" or not cancel_enabled()):
        return False
    if kind == "mine" and not SHOW_MY_ABSENCES:
        return False
    try:
        return _absence_button(chat_id, u, kind, value, message_id)
    except (KeyError, ValueError, TypeError):
        logger.exception("Stale or unexpected absence button; back to the menu")
        _menu_with_note(chat_id, u, NOTE_STALE)
        return True


def _absence_button(chat_id, u: dict, kind: str, value: str, message_id) -> bool:
    step = u.get("step")
    a = u.get("answers")
    if not isinstance(a, dict):
        a = u["answers"] = {}

    def stale():
        _menu_with_note(chat_id, u, NOTE_STALE)
        return True

    if kind == "entry":  # "I can come after all" in the menu
        reset_answers(u)
        ask_cancel_pick(chat_id, u)
        return True

    if kind == "sickday":
        if value not in ("today", "tomorrow") or step not in ("sickday", "sickpart"):
            return stale()
        _sickday_chosen(chat_id, u, _today() + datetime.timedelta(days=1 if value == "tomorrow" else 0))
        return True

    if kind == "sickpart":
        if value not in ("full", "am", "pm") or step != "sickpart" or not _one_day_ok(u):
            return stale()
        _part_chosen(chat_id, u, "sickpart", value)
        return True

    if kind == "part":
        if value not in PART_LABELS or step != "part_of_day" or not _one_day_ok(u):
            return stale()
        _part_chosen(chat_id, u, "part_of_day", value)
        return True

    if kind in ("reasonquick", "reason"):
        if step == "confirm" and _answers_ok(u):
            return True  # second tap on an answered question: one report only
        if step != "reason" or not _answers_ok(u):
            return stale()
        if kind == "reasonquick" and value == "other":
            ask_reason(chat_id)
            return True
        a["reason"] = value[:MAX_REASON] if kind == "reasonquick" else ""
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
        return True

    if kind == "far":  # "Did you mean <date>?" after a typed date far ahead
        raw = u.pop("_far", None)
        if step not in _CAL_STEPS or not raw or value not in ("yes", "no"):
            return stale()
        if value == "yes":
            _date_chosen(chat_id, u, step, datetime.date.fromisoformat(raw))
        elif step == "single_day":
            ask_single_day(chat_id, u)
        elif step == "first_day":
            ask_first_day(chat_id, u)
        else:
            ask_last_day(chat_id, u, min_date=_range_start(u))
        return True

    if kind == "days":
        if value not in ("one", "multi") or step not in ("days", "single_day", "first_day"):
            return stale()
        _days_chosen(chat_id, u, value)
        return True

    if kind == "cal":
        sub, _, val = value.partition(":")
        if sub == "noop":
            return True
        today = _today()
        swap = SWAP_ENABLED and step in ("swap_give_day", "swap_want_day")
        if sub == "nav":
            y_str, m_str = val.split("-")
            year, month = int(y_str), int(m_str)
            if not 1 <= month <= 12 or (year, month) < (today.year, today.month):
                send_message(chat_id, f"{NOTE_PASSED} Please tap a date on the calendar.")
                return True
            if (year, month) > _cal_limit():
                send_message(chat_id, "That is too far ahead. Please tap a date on the calendar.")
                return True
            if swap:
                return False
            if step not in _CAL_STEPS:
                send_message(chat_id, NOTE_NEWEST, _menu_kb())
                return True
            u["cal_year"], u["cal_month"] = year, month
            min_date = _range_start(u) if step == "last_day" else None
            if message_id:
                edit_markup(chat_id, message_id, build_calendar_kb(year, month, min_date=min_date))
            return True
        if sub not in ("pick", "past"):
            return True
        picked = datetime.date.fromisoformat(val)
        if picked < today:
            send_message(chat_id, f"{NOTE_PASSED} Please tap a date on the calendar.")
            return True
        if (picked.year, picked.month) > _cal_limit():
            send_message(chat_id, "That is too far ahead. Please tap a date on the calendar.")
            return True
        if swap and sub == "past":
            send_message(chat_id, TAP_CALENDAR, _menu_kb())  # a greyed-out day on an older calendar
            return True
        if swap:
            return False
        if step not in _CAL_STEPS:
            # A calendar from an earlier step: say so, keep what is in progress.
            send_message(chat_id, NOTE_NEWEST, _menu_kb())
            return True
        if sub == "past":
            # A greyed-out day that is not in the past: before the first day of the range.
            start = _range_start(u)
            send_message(chat_id, f"The last day must be {_nice(start)} or later." if step == "last_day" and start
                         else TAP_CALENDAR, _menu_kb())
            return True
        _date_chosen(chat_id, u, step, picked, message_id)
        return True

    if kind == "latest":
        sub, _, ref = value.partition(":")
        if sub == "undo":
            start_undo_cancel(chat_id, u, ref)
        elif sub in ("cancel", "change"):
            start_back_in_from(chat_id, u, ref, change=(sub == "change"))
        elif sub == "more":
            reset_answers(u)
            ask_cancel_pick(chat_id, u, int(ref))
        else:
            _back_to_menu(chat_id, u)
        return True

    if kind == "change":
        if value != "new":
            return stale()
        if a.get("_step2") and step in _CAL_STEPS + ("days", "part_of_day", "time_text", "reason"):
            # Old "Report the new dates" button mid-way: keep what they chose.
            send_message(chat_id, "You are already reporting your new dates. " + TAP_BUTTONS, _menu_kb())
            return True
        old_ref = u.get("_cancels") if u.get("_change") and u.get("_cancel") and step == "confirm" else None
        if old_ref:
            step1 = next((r for r in u.get("requests") or [] if r.get("ref") == u.get("_last_ref")), None)
            if step1 is not None and step1.get("change"):
                step1["step2_started"] = True
        reset_answers(u)
        u["answers"] = {"_step2": True}
        if old_ref:
            u["answers"]["_replaces"] = old_ref
        ask_absence_start(chat_id, "<b>Step 2 of 2:</b> report your new dates.\n")
        return True

    if kind == "mine":
        sub, _, ref = value.partition(":")
        if sub == "in":
            start_back_in_from(chat_id, u, ref)
        elif sub == "undo":
            start_undo_cancel(chat_id, u, ref)
        elif sub == "back":
            _back_to_menu(chat_id, u)
        elif sub == "more":
            reset_answers(u)
            show_my_absences(chat_id, u, int(ref))
        else:
            reset_answers(u)
            show_my_absences(chat_id, u)
        return True

    if kind == "confirm":
        if value == "yes":
            if step != "confirm" or not _answers_ok(u):
                return stale()
            u["step"] = None
            if u.get("mode") == "B":
                submit_mode_b(chat_id, u)
            else:
                submit_mode_a(chat_id, u)
            return True
        # ☰ Menu on the last-step screen.
        last = next((r for r in u.get("requests") or [] if r.get("ref") == u.pop("_last_ref", None)), None)
        if step == "confirm" and last is not None and last.get("status") == "opened":
            _menu_with_note(chat_id, u, "Nothing was sent unless you pressed Submit on the form.")
        else:
            _back_to_menu(chat_id, u)
        return True
    return False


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
_PART_KEY = {PART_LABELS[k]: k for k in ("am", "pm", "full")}
# An approved swap's form result is matched on its exact date for this long.
SWAP_MATCH_WINDOW = datetime.timedelta(days=7)
_YES_WORDS = ("yes", "y", "ok", "okay", "haan", "ha", "haa")
_NO_WORDS = ("no", "n", "na", "nahi")
_MENU_BTN = ("☰ Menu", "latest:menu:")
_FORM_BTN = "👉 Open form and press Submit"
_LAST_STEP = "Last step: tap the button, then press <b>Submit</b> on the form."
_STALE_BUTTON = "That button is from an earlier step."
_STEP1_TEXT = "<b>Step 1 of 3.</b> Which day is the shift you <b>can't do</b>? Tap the date:"
_STEP2_TEXT = "<b>Step 2 of 3.</b> Which day do you want <b>instead</b>? Tap the date:"
_bot_username_cache = {}
_unmatched_rids: list = []


def bot_username() -> str:
    if BOT_USERNAME:
        return BOT_USERNAME
    if "name" not in _bot_username_cache:
        try:
            _bot_username_cache["name"] = ((call("getMe", {}) or {}).get("result") or {}).get("username", "") or ""
        except Exception:  # noqa: BLE001
            _bot_username_cache["name"] = ""
    return _bot_username_cache["name"]


def _esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def _shift_text(day_text: str, part: str) -> str:
    """'Sat, Jan 9 · AM' from M/D/YYYY text and am/pm/full."""
    return f"{_nice(day_text)} · {_SWAP_PART.get(part, part)}"


def _full_name(u: dict) -> str:
    return f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()


def _overlap(day1, part1, day2, part2) -> bool:
    """Two shifts on the same day that share at least one half."""
    return day1 == day2 and (part1 == part2 or "full" in (part1, part2))


def _dates_ok(*days) -> bool:
    """Every M/D/YYYY day is today or later."""
    today = _today()
    for day in days:
        parsed = _parse_mdy(day)
        if parsed is None or parsed < today:
            return False
    return True


def _req_shift(rec: dict) -> str:
    """A request record's shift in swap wording ('Wed, Dec 30 · Whole day')."""
    key = _PART_KEY.get(rec.get("part_of_day") or "")
    if key and rec.get("first") and rec.get("first") == rec.get("last"):
        try:
            return _shift_text(_fmt_date(datetime.date.fromisoformat(rec["first"])), key)
        except ValueError:
            pass
    return rec.get("summary", "")


def _say_then_menu(chat_id, u, text) -> None:
    """A button that no longer applies: say why, then the menu. Whatever the
    volunteer is in the middle of is kept (they get a Menu button instead)."""
    if u.get("step") in (None, "", "entry"):
        send_message(chat_id, text)
        _back_to_menu(chat_id, u)
    else:
        send_message(chat_id, text, kb([[_MENU_BTN]]))


def _busy_elsewhere(u: dict, code=None) -> bool:
    """The volunteer is in the middle of something other than answering this
    swap link: their step and answers must be left alone."""
    step = u.get("step")
    if step in (None, "", "entry", "profile_view"):
        return False
    return not (step == "trade_answer" and (code is None or u.get("_trade") == code))


def _swap_calendar(chat_id, u, text, around=None, top=None):
    today = _today()
    day = around if around and around > today else today
    u["cal_year"], u["cal_month"] = day.year, day.month
    markup = build_calendar_kb(day.year, day.month)
    if top:
        markup = {"inline_keyboard": [[{"text": top[0], "callback_data": top[1]}]] + markup["inline_keyboard"]}
    send_message(chat_id, text, markup)


def _part_rows(prefix: str, whole: bool = True):
    rows = [[("☀️ AM", f"{prefix}:am"), ("🌙 PM", f"{prefix}:pm")]]
    if whole:
        rows.append([("Whole day", f"{prefix}:full")])
    return rows


def ask_swap_give_day(chat_id, u):
    reset_answers(u)
    u["_swap"] = {}
    u["step"] = "swap_give_day"
    _swap_calendar(chat_id, u, _STEP1_TEXT)


def _ask_swap_give_part(chat_id, u):
    day = u["_swap"]["give_day"]
    send_message(chat_id, f"Is your shift on {_nice(day)} in the <b>morning (AM)</b> or the <b>afternoon (PM)</b>?",
                 kb(_part_rows("swgive")))


def _ask_swap_want_part(chat_id, u):
    day = u["_swap"]["want_day"]
    send_message(chat_id, f"On {_nice(day)}, do you want the <b>morning (AM)</b> or the <b>afternoon (PM)</b>?",
                 kb(_part_rows("swwant")))


def swap_day_picked(chat_id, u, step, picked, message_id):
    if picked < _today():
        # An old calendar: the swap in progress is kept.
        send_message(chat_id, "That day has passed. Please tap another date.", kb([[_MENU_BTN]]))
        return
    day = _fmt_date(picked)
    sw = u.get("_swap")
    if step == "swap_give_day":
        sw = u.setdefault("_swap", {})
        sw["give_day"] = day
        u["step"] = "swap_give_part"
        if message_id:
            edit_message(chat_id, message_id, f"Shift I can't do: <b>{_nice(picked)}</b>")
        _ask_swap_give_part(chat_id, u)
        return
    if step == "swap_want_day":
        if not sw or not sw.get("give_day") or sw.get("give_part") not in _SWAP_PART:
            _back_to_menu(chat_id, u)
            return
        if day == sw["give_day"] and sw["give_part"] == "full":
            send_message(chat_id, "That's the same day you can't do. Please pick a different day.")
            ask_swap_want_day(chat_id, u)
            return
        sw["want_day"] = day
        if message_id:
            edit_message(chat_id, message_id, f"Day I want instead: <b>{_nice(picked)}</b>")
        if day == sw["give_day"]:
            # Same day: it can only be the other half, so don't ask.
            sw["want_part"] = "pm" if sw["give_part"] == "am" else "am"
            ask_swap_how(chat_id, u)
            return
        u["step"] = "swap_want_part"
        _ask_swap_want_part(chat_id, u)
        return
    _back_to_menu(chat_id, u)


def ask_swap_want_day(chat_id, u):
    sw = u["_swap"]
    u["step"] = "swap_want_day"
    top = None
    if sw["give_part"] in ("am", "pm"):
        other = "PM" if sw["give_part"] == "am" else "AM"
        top = (f"Same day, {other} instead", "swwant:same")
    _swap_calendar(chat_id, u, _STEP2_TEXT, around=_parse_mdy(sw["give_day"]), top=top)


def _swap_ready(sw: dict) -> bool:
    return bool(sw.get("give_day") and sw.get("want_day") and sw.get("give_part") in _SWAP_PART
                and sw.get("want_part") in _SWAP_PART)


def ask_swap_how(chat_id, u):
    """Both shifts are chosen. One question left: is another volunteer taking
    the shift, or not."""
    sw = u["_swap"]
    u["step"] = "swap_how"
    send_message(
        chat_id,
        "<b>Step 3 of 3.</b>\n"
        f"➖ You give up: <b>{_shift_text(sw['give_day'], sw['give_part'])}</b>\n"
        f"➕ You take: <b>{_shift_text(sw['want_day'], sw['want_part'])}</b>\n\n"
        "Is another volunteer swapping shifts with you?",
        kb([[("👥 Yes, I'm swapping with someone", "swhow:person")],
            [("🙋 No, it's just me", "swhow:solo")],
            [("✏️ Change my choices", "entry:swap")]]),
    )


def _swap_reask(chat_id, u) -> bool:
    """Show the current question of the swap in progress again."""
    sw = u.get("_swap") or {}
    step = u.get("step")
    if step == "swap_give_day":
        _swap_calendar(chat_id, u, _STEP1_TEXT)
    elif step == "swap_give_part" and sw.get("give_day"):
        _ask_swap_give_part(chat_id, u)
    elif step == "swap_want_day" and sw.get("give_day") and sw.get("give_part") in _SWAP_PART:
        ask_swap_want_day(chat_id, u)
    elif step == "swap_want_part" and sw.get("want_day"):
        _ask_swap_want_part(chat_id, u)
    elif step == "swap_how" and _swap_ready(sw):
        ask_swap_how(chat_id, u)
    else:
        return False
    return True


def _swap_stale(chat_id, u) -> None:
    """A swap button from an earlier attempt: the swap in progress (if any)
    is kept and its current question is shown again."""
    if str(u.get("step") or "").startswith("swap_"):
        send_message(chat_id, _STALE_BUTTON)
        if not _swap_reask(chat_id, u):
            _back_to_menu(chat_id, u)
        return
    _say_then_menu(chat_id, u, _STALE_BUTTON)


def swap_typed(chat_id, u, text) -> None:
    """Typed text where a swap button is expected. Nothing is thrown away."""
    step = u.get("step")
    if step == "trade_answer":
        word = text.strip().lower().strip(".! ")
        code = u.get("_trade")
        found = _find_trade(code) if code else None
        closed = _trade_closed_text(chat_id, found) if code else None
        if closed and not (found and found[2].get("status") == "agreed"):
            # The link is gone (cancelled, expired ...): there is nothing to answer.
            reset_answers(u)
            send_message(chat_id, closed, kb([[_MENU_BTN]]))
            return
        if code and word in _YES_WORDS:
            handle_swap_callback(chat_id, u, "trade", f"yes:{code}")
        elif code and word in _NO_WORDS:
            handle_swap_callback(chat_id, u, "trade", f"no:{code}")
        else:
            send_message(chat_id, "Please tap ✅ Yes or ❌ No above.", kb([[_MENU_BTN]]))
        return
    if step in ("swap_give_day", "swap_want_day"):
        send_message(chat_id, "Please <b>tap a date</b> on the calendar above.", kb([[_MENU_BTN]]))
        return
    send_message(chat_id, "Please tap one of the buttons above.", kb([[_MENU_BTN]]))


def approval_chat(u: dict):
    return SWAP_APPROVAL_CHATS.get(u.get("side")) if SWAP_ENABLED else None


def _person_line(u: dict) -> str:
    return f"{html.escape(_full_name(u), quote=False)} · {SIDE_NAMES.get(u.get('side'), '')}"


def pending_swaps(u: dict) -> list:
    """(id, record) of this volunteer's swap requests still waiting, upcoming only."""
    today = _today()
    out = []
    for aid, rec in (u.get("approvals") or {}).items():
        day = _parse_mdy(rec.get("give_day"))
        if rec.get("status") == "pending" and day is not None and day >= today:
            out.append((aid, rec))
    return out


def _partner_swaps(chat_id) -> list:
    """(asker chat, asker, approval id, record) of the swaps this volunteer
    said Yes to (they are the other half)."""
    out = []
    with _req_lock:
        for a_chat, a in list(users.items()):
            for aid, rec in (a.get("approvals") or {}).items():
                if (rec.get("partner") or {}).get("chat") == chat_id:
                    out.append((a_chat, a, aid, rec))
    return out


def _swap_conflict(chat_id, u, day, part, links=True):
    """This volunteer's request already in progress for an overlapping shift:
    (cancel callback, that shift's text), else None. links=False ignores
    links nobody has answered (a new link replaces those)."""
    for aid, rec in pending_swaps(u):
        if _overlap(rec.get("give_day"), rec.get("give_part"), day, part):
            return f"swdrop:{aid}", _shift_text(rec["give_day"], rec["give_part"])
    for _a_chat, _a, _aid, rec in _partner_swaps(chat_id):
        p = rec["partner"]
        if rec.get("status") == "pending" and rec.get("trade") and _overlap(p.get("day"), p.get("part"), day, part):
            return f"trade:out:{rec['trade']}", _shift_text(p["day"], p["part"])
    if links:
        for code, t in (u.get("trades") or {}).items():
            if _trade_open(t) and _overlap(t.get("give_day"), t.get("give_part"), day, part):
                return f"trade:cancel:{code}", _shift_text(t["give_day"], t["give_part"])
    return None


def _reshow_offer(chat_id, u, closed_code=None) -> None:
    """The volunteer was answering a swap link and just cancelled their own
    older request that was in the way: ask the Yes / No question again."""
    code = u.get("_trade")
    if u.get("step") == "trade_answer" and code and code != closed_code:
        show_trade_offer(chat_id, u, code)


def _swap_dup_screen(chat_id, hit) -> None:
    cancel_cb, shift = hit
    send_message(chat_id, f"You already have a swap request for {shift}.",
                 kb([[("✖️ Cancel that request", cancel_cb)], [_MENU_BTN]]))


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


def _swap_submit(chat_id, u, give_day, give_part, kind, instead, reason, partner=None, trade=None):
    """Make the swap's record and post it to the coordinators' group.
    partner (trade only) is (chat id, user, day, part, instead, reason) for
    the other volunteer. Returns (id, record). With no group set the record
    is 'approved' straight away. (None, None) when the group could not be
    reached: nothing is stored and nobody is messaged (the caller does that)."""
    group = approval_chat(u)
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
    if trade:
        rec["trade"] = trade
    if group is None:
        rec["status"] = "approved"
    else:
        used, msg_id = _post_to_group(group, text, kb([[("✅ Approve", f"appr:yes:{aid}"), ("❌ Decline", f"appr:no:{aid}")]]))
        if used is None:
            logger.error("Swap approval post failed; nothing sent")
            return None, None
        rec["group"], rec["msg"] = used, msg_id
        if _group_pending:
            _flush_group_outbox()  # the group is reachable again
    with _req_lock:
        appr = u.setdefault("approvals", {})
        appr[aid] = rec
        _appr_index[aid] = chat_id
        while len(appr) > MAX_APPROVALS_PER_USER:
            # Drop the oldest settled request first, else the oldest.
            old = next((k for k, r in appr.items() if r.get("status") != "pending" and k != aid), next(iter(appr)))
            appr.pop(old)
            _appr_index.pop(old, None)
    return aid, rec


def _swap_view(u: dict, day, part, reason) -> dict:
    """A copy of the volunteer with the swap's absence as its answers, so the
    form link can be built without touching what they are doing."""
    tmp = dict(u)
    for key in ("_cancel", "_cancels", "_change", "_change_summary", "_undo", "_swap"):
        tmp.pop(key, None)
    tmp["answers"] = {"one_or_multiple": "Just one day", "single_day": day,
                      "part_of_day": PART_LABELS[part], "reason": reason}
    return tmp


def _swap_form(chat_id, u, day, part, kind, instead, reason, by=None, group=None, extra=None):
    """Remember the request for the shift given up and build its pre-filled
    form link. The volunteer's conversation (answers, step) is not touched.
    Returns (request record or None, url)."""
    u.setdefault("requests", [])
    tmp = _swap_view(u, day, part, reason)
    tmp["_swap"] = {"kind": kind, "instead": instead, "give_day": day, "give_part": part}
    if by:
        tmp["_swap"]["by"] = by
    if group:
        tmp["_swap"]["group"] = group
    ref = new_request(chat_id, tmp)
    req = None
    if ref:
        with _req_lock:
            req = next((r for r in u["requests"] if r.get("ref") == ref), None)
            if req is not None:
                req.update({"swap_reason": reason, "swap_shift": _shift_text(day, part)})
                req.update(extra or {})
    return req, build_prefill_url(tmp, ref)


SWAP_CANCEL = "✖️ Cancel this swap"


def _form_markup(url: str, aid=None) -> dict:
    rows = [[{"text": _FORM_BTN, "url": url}]]
    if aid:
        rows.append([{"text": SWAP_CANCEL, "callback_data": f"swcancel:{aid}"}])
    rows.append([{"text": _MENU_BTN[0], "callback_data": _MENU_BTN[1]}])
    return {"inline_keyboard": rows}


def _unsent_url(u: dict, r: dict) -> str:
    """The form link of an approved swap request that was not submitted yet."""
    return build_prefill_url(_swap_view(u, r["single_day"], _PART_KEY[r["part_of_day"]], r.get("swap_reason", "")),
                             r.get("ref"))


def _approved_hit(u: dict, day, part) -> "dict | None":
    """This volunteer's approved-but-not-submitted swap for an overlapping shift."""
    for r in _approved_unsent(u):
        if _overlap(r["single_day"], _PART_KEY[r["part_of_day"]], day, part):
            return r
    return None


def _approved_screen(chat_id, u, r) -> None:
    """Asking again for a swap that is already approved: one step is left."""
    word = "approved" if r.get("swap_group") else "ready"
    send_message(chat_id, f"This swap is already {word}. One step left:", _form_markup(_unsent_url(u, r), r["swap_aid"]))


def _group_mark(group, msg_id, text: str, line: str) -> None:
    """Put a closing line under a swap's post in the coordinators' group
    (a new message there when the post cannot be edited)."""
    if not group:
        return
    done = False
    if msg_id:
        result = call("editMessageText", {"chat_id": group, "message_id": msg_id, "parse_mode": "HTML",
                                          "text": _tag(f"{text}\n\n<b>{line}</b>"),
                                          "reply_markup": {"inline_keyboard": []}}) or {}
        done = bool(result.get("ok"))
    if not done:
        with _req_lock:
            _group_outbox.append((group, line))
        _flush_group_outbox()


def cancel_approved_swap(chat_id, u, aid) -> None:
    """'Cancel this swap' on a swap that may go ahead but whose form was not
    submitted: nothing was changed on the schedule, so it is simply dropped.
    The other volunteer and the coordinators are told."""
    with _req_lock:
        mine = next((r for r in u.get("requests") or [] if r.get("swap_aid") == aid and r.get("kind") == "absence"
                     and r.get("status") == "opened" and not r.get("rid") and not r.get("swap_off")), None)
        appr, other, other_sent = None, None, False
        if mine is not None:
            mine["swap_off"] = True
            owner = users.get(mine.get("swap_owner")) or {}
            appr = (owner.get("approvals") or {}).get(aid)
            if appr is not None and appr.get("status") == "approved":
                appr["status"] = "cancelled"
                appr["cancelled_by"] = _full_name(u)
            if mine.get("partner_chat") is not None:
                other = _swap_partner_req(mine)
                other_sent = other is not None and bool(other.get("rid") or other.get("status") != "opened")
                if other is not None and not other_sent:
                    other["swap_off"] = True
    if mine is None:
        _say_then_menu(chat_id, u, "That swap was already sent or cancelled.")
        return
    name = _esc(_full_name(u))
    send_message(chat_id, f"✖️ Swap cancelled. Your shift {_esc(_req_shift(mine))} is unchanged.", kb([[_MENU_BTN]]))
    line = f"✖️ {name} cancelled this swap before submitting the form."
    extra = ""
    if mine.get("partner_chat") is not None and mine.get("partner_chat") in users:
        p_shift = _esc(mine.get("partner_shift"))
        if other_sent and other.get("status") != "cancelled":
            rows = [[(LATEST_CANCEL, f"latest:cancel:{other['ref']}")]] if cancel_enabled() else []
            send_message(mine["partner_chat"], f"{line}\nYou are still marked off {p_shift}. "
                                               "If you can come, tap ↩️ I can come after all.", kb(rows + [[_MENU_BTN]]))
            extra = f" ⚠️ {_esc(mine.get('partner_name'))} is still marked off {p_shift}."
        else:
            send_message(mine["partner_chat"], f"{line}\nYour shift {p_shift} is unchanged.", kb([[_MENU_BTN]]))
    group = (appr or {}).get("group") or mine.get("swap_group")
    _group_mark(group, (appr or {}).get("msg"), (appr or {}).get("text", ""), line + extra)


def _swap_deliver(a_chat, a, aid, rec, lead_a, lead_b=None) -> None:
    """The swap may go ahead (a coordinator approved it, or there is no
    coordinators' group): each volunteer gets one message with their own form
    button. Nobody's conversation is reset."""
    by = rec.get("by")
    group = rec.get("group") if by else None
    tail = f" Approved by {by} in Telegram." if by else ""
    marker = {"swap_aid": aid, "swap_owner": a_chat}
    give = _shift_text(rec["give_day"], rec["give_part"])
    req_a, url_a = _swap_form(a_chat, a, rec["give_day"], rec["give_part"], rec["kind"], rec["instead"],
                              rec["reason"] + tail, by, group, marker)
    partner = rec.get("partner")
    p_user = users.get(partner["chat"]) if partner else None
    out = [(a_chat, lead_a, give, rec["instead"], url_a)]
    with _req_lock:
        if req_a is not None:
            rec["ref"] = req_a["ref"]
    if partner and p_user is not None and has_profile(p_user):
        p_shift = _shift_text(partner["day"], partner["part"])
        req_b, url_b = _swap_form(partner["chat"], p_user, partner["day"], partner["part"], rec["kind"],
                                  partner["instead"], partner["reason"] + tail, by, group, marker)
        with _req_lock:
            if req_b is not None:
                partner["ref"] = req_b["ref"]
                req_b.update({"partner_chat": a_chat, "partner_name": _full_name(a), "partner_shift": give,
                              "partner_ref": (req_a or {}).get("ref", "")})
            if req_a is not None:
                req_a.update({"partner_chat": partner["chat"], "partner_name": _full_name(p_user),
                              "partner_shift": p_shift, "partner_ref": (req_b or {}).get("ref", "")})
        out.append((partner["chat"], lead_b or lead_a, p_shift, partner["instead"], url_b))
    for c, lead, mine, take, url in out:
        send_message(c, f"{lead} {_LAST_STEP}\n🔁 {mine} → {_esc(take)}", _form_markup(url, aid))


def _approved_unsent(u: dict) -> list:
    """Request records of swaps that may go ahead but whose form has not
    come back yet (upcoming only, newest per swap)."""
    today = _today()
    out = {}
    for r in u.get("requests") or []:
        if (not r.get("swap_aid") or r.get("kind") != "absence" or r.get("status") != "opened"
                or r.get("rid") or r.get("swap_off")):
            continue
        day = _parse_mdy(r.get("single_day"))
        if day is None or day < today or r.get("part_of_day") not in _PART_KEY:
            continue
        if any(x is not r and x.get("swap_aid") == r["swap_aid"] and x.get("kind") == "absence"
               and not x.get("superseded") and x.get("status") in ("sent", "applied", "pending", "review")
               for x in u.get("requests") or []):
            continue  # this shift's form already went through: never "not sent yet" next to "Done"
        out[r["swap_aid"]] = r
    return list(out.values())


def _swap_menu(chat_id, u: dict):
    """Lines and button rows the menu shows for swaps in progress."""
    lines, rows = "", []
    unsent = _approved_unsent(u)
    for r in unsent:
        part = _PART_KEY[r["part_of_day"]]
        shift = _shift_text(r["single_day"], part)
        # "approved" only when a coordinator really approved it (no group: "ready").
        head = "✅ Swap approved" if r.get("swap_group") else "🔁 Swap ready"
        lines += f"{head}: {shift} → {_esc(r.get('swap'))}. ⚠️ <b>Not sent yet.</b>\n"
        rows.append([{"text": _FORM_BTN, "url": _unsent_url(u, r)}])
        rows.append([(SWAP_CANCEL + (f" · {shift}" if len(unsent) > 1 else ""), f"swcancel:{r['swap_aid']}")])
    for aid, rec in pending_swaps(u):
        lines += (f"⏳ Waiting for a coordinator: swap {_shift_text(rec['give_day'], rec['give_part'])}"
                  f" → {html.escape(rec.get('instead', ''), quote=False)}\n")
        rows.append([(f"✖️ Withdraw swap · {_shift_text(rec['give_day'], rec['give_part'])}", f"swdrop:{aid}")])
    links = [(code, t) for code, t in (u.get("trades") or {}).items() if _trade_open(t)]
    for code, t in links:
        give = _shift_text(t["give_day"], t["give_part"])
        lines += f"⏳ Waiting for the other volunteer: {give} ↔ {_shift_text(t['want_day'], t['want_part'])}\n"
        label = "✖️ Cancel this request" + (f" · {give}" if len(links) > 1 else "")
        rows.append([(label, f"trade:cancel:{code}")])
    for _a_chat, a, _aid, rec in _partner_swaps(chat_id):
        p = rec["partner"]
        if rec.get("status") != "pending" or not rec.get("trade") or not _dates_ok(rec.get("give_day"), p.get("day")):
            continue
        mine = _shift_text(p["day"], p["part"])
        lines += (f"⏳ Waiting for a coordinator: your swap with {_esc(_full_name(a))} "
                  f"(you give {mine}, take {_shift_text(rec['give_day'], rec['give_part'])})\n")
        rows.append([(f"✖️ Withdraw swap · {mine}", f"trade:out:{rec['trade']}")])
    return lines, rows


def _swap_solo(chat_id, u) -> None:
    """Step 3, 'just me': to the coordinators (or straight to the form when
    there is no coordinators' group)."""
    sw = u["_swap"]
    give_day, give_part = sw["give_day"], sw["give_part"]
    ready = _approved_hit(u, give_day, give_part)
    if ready is not None:
        reset_answers(u)
        _approved_screen(chat_id, u, ready)
        return
    hit = _swap_conflict(chat_id, u, give_day, give_part)
    if hit:
        _swap_dup_screen(chat_id, hit)
        return
    give = _shift_text(give_day, give_part)
    instead = _shift_text(sw["want_day"], sw["want_part"])
    if sw["want_day"] == give_day:
        part = _SWAP_PART[sw["want_part"]]
        kind, reason = "same", f"SWAP: wants {part} the same day instead. Please add to {part}."
    else:
        kind, reason = "day", f"SWAP: wants {instead} instead. Please add to that shift."
    aid, rec = _swap_submit(chat_id, u, give_day, give_part, kind, instead, reason)
    if rec is None:
        # Step 3 again, one tap to retry; the swap in progress is kept.
        send_message(chat_id, "⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b>\n"
                              f"➖ You give up: {give}\n➕ You take: {instead}\n"
                              "Please try again in a few minutes.",
                     kb([[("🔁 Try again", "swhow:solo")], [_MENU_BTN]]))
        return
    reset_answers(u)
    if rec["status"] == "approved":
        _swap_deliver(chat_id, u, aid, rec, "⚠️ <b>Not sent yet.</b>")
        return
    send_message(chat_id, f"<b>Swap request</b>\n➖ Giving up: {give}\n➕ Instead: {html.escape(instead, quote=False)}\n\n"
                          "📨 Sent to the coordinators for approval. I'll message you here when they answer. "
                          "<b>Nothing has changed yet.</b>",
                 kb([[("✖️ Withdraw request", f"swdrop:{aid}")], [_MENU_BTN]]))


def withdraw_swap(chat_id, u, aid) -> None:
    with _req_lock:
        rec = (u.get("approvals") or {}).get(aid)
        if not rec or rec.get("status") != "pending":
            rec = None
        else:
            rec["status"] = "withdrawn"
            rec["withdrawn_by"] = _full_name(u)
            t = (u.get("trades") or {}).get(rec.get("trade") or "")
            if t is not None:
                t["status"] = "withdrawn"
    if rec is None:
        send_message(chat_id, "That request was already answered or withdrawn.", kb([[_MENU_BTN]]))
        return
    if rec.get("group") and rec.get("msg"):
        edit_message(rec["group"], rec["msg"], f"{rec.get('text', '')}\n\n<b>✖️ Withdrawn by {_esc(_full_name(u))}</b>")
    send_message(chat_id, f"Withdrawn. Your shift on {_shift_text(rec['give_day'], rec['give_part'])} is unchanged.",
                 kb([[_MENU_BTN]]))
    partner = rec.get("partner")
    if partner and partner.get("chat") in users:
        send_message(partner["chat"], f"{html.escape(_full_name(u), quote=False)} withdrew the trade. "
                                      "Your shift is unchanged.", kb([[_MENU_BTN]]))
    if u.get("step") == "swap_how" and _swap_ready(u.get("_swap") or {}):
        # Came from "You already have a swap request": back to Step 3.
        ask_swap_how(chat_id, u)
    _reshow_offer(chat_id, u, rec.get("trade"))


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
            gone = _esc(rec.get("withdrawn_by") or "the volunteer")
            label = {"approved": f"✅ Approved by {by}", "declined": f"❌ Declined by {by}",
                     "withdrawn": f"✖️ Withdrawn by {gone}",
                     "cancelled": f"✖️ {_esc(rec.get('cancelled_by') or 'The volunteer')} cancelled this swap "
                                  "before submitting the form.",
                     "expired": "⌛ Expired: that date has passed"}.get(rec.get("status"), "Closed")
            stale_text = f"{rec.get('text', '')}\n\n<b>{label}</b>"
        else:
            stale_text = None
    if stale_text is not None:
        if message_id:
            edit_message(group_chat, message_id, stale_text)
        return
    partner = rec.get("partner")
    with _req_lock:
        if rec.get("status") != "pending":
            return
        days = [rec.get("give_day")] + ([partner.get("day")] if partner else [])
        if not _dates_ok(*days):
            rec["status"] = "expired"
            expired_text = rec.get("text", "")
        else:
            expired_text = None
            who = f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip() or "a coordinator"
            rec["status"] = "approved" if verdict == "yes" else "declined"
            rec["by"] = who
    people = [(v_chat, rec["give_day"], rec["give_part"])]
    if partner and partner.get("chat") in users:
        people.append((partner["chat"], partner["day"], partner["part"]))
    if expired_text is not None:
        if message_id:
            edit_message(group_chat, message_id, f"{expired_text}\n\n<b>⌛ Expired: that date has passed</b>")
        for c, day, part in people:
            send_message(c, f"Your swap request for {_shift_text(day, part)} expired because nobody answered in time.",
                         kb([[_MENU_BTN]]))
        return
    safe_who = html.escape(who, quote=False)
    mark = f"✅ Approved by {safe_who}" if verdict == "yes" else f"❌ Declined by {safe_who}"
    if message_id:
        edit_message(group_chat, message_id, f"{rec.get('text', '')}\n\n<b>{mark}</b>")
    if verdict == "no":
        for c, day, part in people:
            send_message(c, f"❌ Your swap for {_shift_text(day, part)} was not approved ({safe_who}). "
                            "Your shift stays the same.", kb([[_MENU_BTN]]))
        return
    _swap_deliver(v_chat, u, aid, rec, f"✅ Approved by {safe_who}.")


def _expire_swaps(chat_id, u) -> None:
    """Called on every update from a volunteer: a swap of theirs (asked or
    agreed to) that is still waiting, or approved but never submitted, and
    whose day has passed is closed once. Both volunteers are told and the
    group's post is marked."""
    if not SWAP_ENABLED:
        return
    todo = [(chat_id, u, aid, rec) for aid, rec in list((u.get("approvals") or {}).items())] + _partner_swaps(chat_id)
    for a_chat, a, aid, rec in todo:
        partner = rec.get("partner")
        days = [rec.get("give_day")] + ([partner.get("day")] if partner else [])
        if rec.get("status") not in ("pending", "approved") or _dates_ok(*days):
            continue
        with _req_lock:
            was = rec.get("status")
            if was == "approved":
                p_user = users.get(partner.get("chat")) if partner else None
                forms = [next((r for r in a.get("requests") or [] if r.get("ref") == rec.get("ref")), None)]
                if p_user is not None:
                    forms.append(next((r for r in p_user.get("requests") or [] if r.get("ref") == partner.get("ref")), None))
                forms = [r for r in forms if r is not None]
                if not forms or any(r.get("rid") or r.get("status") != "opened" or r.get("swap_off") for r in forms):
                    continue  # a form went through (or it was cancelled): not ours to close
                for r in forms:
                    r["swap_off"] = True
            elif was != "pending":
                continue
            rec["status"] = "expired"
        people = [(a_chat, rec["give_day"], rec["give_part"])]
        if partner and partner.get("chat") in users:
            people.append((partner["chat"], partner["day"], partner["part"]))
        for c, day, part in people:
            send_message(c, f"Your swap request for {_shift_text(day, part)} expired.",
                         None if c == chat_id else kb([[_MENU_BTN]]))
        line = "⌛ Expired"
        if was == "approved":
            line += f": approved by {_esc(rec.get('by') or 'a coordinator')}, but the form was not submitted"
        if rec.get("group"):
            _group_mark(rec["group"], rec.get("msg"), rec.get("text", ""), line)


def _find_trade(code: str):
    """(offering chat id, offering user, trade record) or None."""
    with _req_lock:
        a_chat = _trade_index.get(code)
        if a_chat is None or a_chat not in users:
            return None
        t = (users[a_chat].get("trades") or {}).get(code)
        return (a_chat, users[a_chat], t) if t else None


def _trade_fresh(t: dict) -> bool:
    try:
        created = datetime.datetime.fromisoformat(t.get("created", ""))
    except (TypeError, ValueError):
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=datetime.timezone.utc)
    return _utcnow() - created <= TRADE_WINDOW


def _trade_open(t: dict) -> bool:
    """Still waiting for an answer: not answered, not cancelled, under a week
    old, and neither of the two shifts has passed."""
    return (t.get("status") == "open" and _trade_fresh(t)
            and _dates_ok(t.get("give_day"), t.get("want_day")))


def _trade_closed_text(chat_id, found) -> "str | None":
    """Why this volunteer can't answer the offer (None when they can, or when
    they are the one who already said Yes)."""
    if not found or not found[2].get("want_day") or not found[2].get("give_day"):
        return "That swap request is no longer open."
    _a_chat, a, t = found
    first = _esc(a.get("first_name") or "They")
    full = _esc(_full_name(a)) or "This volunteer"
    status = t.get("status")
    if status == "agreed":
        if t.get("with") == chat_id:
            return None
        return f"{first} already arranged this swap with someone else, so it is no longer open."
    if status != "open":
        return "This swap request was cancelled."
    if not _dates_ok(t.get("give_day"), t.get("want_day")):
        return f"{full}'s swap request is no longer open: that day has passed."
    if not _trade_fresh(t):
        return (f"{full}'s swap request is no longer open: nobody answered within 7 days. "
                f"Please ask {first} to send it again.")
    return None


def _trade_said_yes(chat_id, found, code) -> None:
    """This volunteer already said Yes: tell them where it stands."""
    _a_chat, a, t = found
    status = ((a.get("approvals") or {}).get(t.get("aid") or "") or {}).get("status")
    if status == "pending":
        send_message(chat_id, "You already said Yes. Waiting for a coordinator.",
                     kb([[("✖️ Withdraw", f"trade:out:{code}")], [("☰ Menu", "trade:menu")]]))
    elif status == "approved":
        send_message(chat_id, "You already said Yes. The swap is approved.", kb([[("☰ Menu", "trade:menu")]]))
    elif status == "declined":
        send_message(chat_id, "A coordinator did not approve this swap. Your shift stays the same.",
                     kb([[("☰ Menu", "trade:menu")]]))
    else:
        send_message(chat_id, "This swap request was cancelled.", kb([[("☰ Menu", "trade:menu")]]))


def start_trade_offer(chat_id, u, shifts=None):
    """Make the link the volunteer sends to the person they swap with.
    shifts: reuse these two shifts ("Ask someone else") instead of the swap
    being built."""
    sw = shifts or u["_swap"]
    ready = _approved_hit(u, sw["give_day"], sw["give_part"])
    if ready is not None:
        if shifts is None:
            reset_answers(u)
        _approved_screen(chat_id, u, ready)
        return
    hit = _swap_conflict(chat_id, u, sw["give_day"], sw["give_part"], links=False)
    if hit:
        _swap_dup_screen(chat_id, hit)
        return
    with _req_lock:
        trades = u.setdefault("trades", {})
        for t in trades.values():
            # A second link for the same shift replaces the first.
            if t.get("status") == "open" and _overlap(t.get("give_day"), t.get("give_part"),
                                                      sw["give_day"], sw["give_part"]):
                t["status"] = "replaced"
        while True:
            code = secrets.token_urlsafe(8)[:10].replace("-", "x").replace("_", "y")
            if code not in _trade_index:
                break
        trades[code] = {
            "give_day": sw["give_day"], "give_part": sw["give_part"],
            "want_day": sw["want_day"], "want_part": sw["want_part"],
            "created": _utcnow().isoformat(timespec="seconds"), "status": "open",
        }
        _trade_index[code] = chat_id
        while len(trades) > MAX_TRADES_PER_USER:
            old = next(iter(trades))
            trades.pop(old)
            _trade_index.pop(old, None)
    give = _shift_text(sw["give_day"], sw["give_part"])
    want = _shift_text(sw["want_day"], sw["want_part"])
    name = bot_username()
    rows = []
    if name:
        link = f"https://t.me/{name}?start=trade_{code}"
        share = "https://t.me/share/url?" + urllib.parse.urlencode(
            {"url": link, "text": f"Jai Swaminarayan. {_full_name(u)} asks: can you swap shifts? "
                                  f"You take my {give}. I take your {want}. "
                                  "Tap the link and answer Yes or No."},
            quote_via=urllib.parse.quote,
        )
        rows.append([{"text": "📤 Send the question to them", "url": share}])
        how = ("Tap the button below and choose the volunteer you're swapping with. "
               "They only have to answer <b>Yes</b> or <b>No</b>.")
    else:
        how = f"Ask the other volunteer to send this to this bot:\n<code>/trade {code}</code>"
    rows.append([{"text": "☰ Menu", "callback_data": "trade:menu"}])
    if shifts is None:
        reset_answers(u)
    send_message(
        chat_id,
        f"<b>Almost done.</b>\n➖ You give up: {give}\n➕ You take: {want}\n\n{how}\n\n"
        "I'll message you when they answer. <b>Nothing changes until then.</b>",
        {"inline_keyboard": rows},
    )


def show_trade_offer(chat_id, u, code):
    """The other volunteer opened the link: the whole swap is already decided,
    so the only thing asked is Yes or No."""
    found = _find_trade(code)
    menu = kb([[("☰ Menu", "trade:menu")]])
    if not found or not found[2].get("want_day"):
        send_message(chat_id, "That swap request is no longer open.", menu)
        return
    a_chat, a, t = found
    if a_chat == chat_id:
        send_message(chat_id, "That's your own swap request. Send it to the volunteer you're swapping with.", menu)
        return
    if a.get("side") != u.get("side"):
        send_message(chat_id, f"That swap is for {SIDE_NAMES.get(a.get('side'), 'another side')} volunteers.", menu)
        return
    closed = _trade_closed_text(chat_id, found)
    if closed:
        send_message(chat_id, closed, menu)
        return
    if t.get("status") == "agreed":
        _trade_said_yes(chat_id, found, code)
        return
    if chat_id in (t.get("no") or []):
        send_message(chat_id, "You already said No to this swap.", menu)
        return
    who = html.escape(_full_name(a), quote=False)
    first = html.escape(a.get("first_name") or "They", quote=False)
    u["step"] = "trade_answer"
    u["_trade"] = code
    send_message(
        chat_id,
        f"<b>{who} asks: can you swap shifts?</b>\n\n"
        f"➕ You take {first}'s shift: <b>{_shift_text(t['give_day'], t['give_part'])}</b>\n"
        f"➖ {first} takes your shift: <b>{_shift_text(t['want_day'], t['want_part'])}</b>\n\n"
        "Is that OK?",
        kb([[("✅ Yes", f"trade:yes:{code}"), ("❌ No", f"trade:no:{code}")]]),
    )


def _trade_reason(me: dict, other: dict, their_shift: str) -> str:
    o = _full_name(other)
    return (f"TRADE with {o} (both agreed in Telegram): {o} covers this shift; "
            f"{_full_name(me)} covers {their_shift} instead.")


def _trade_withdraw(chat_id, u, found, code) -> None:
    """The volunteer who said Yes takes it back (No after Yes, or Withdraw)."""
    a_chat, a, t = found
    a_shift = _shift_text(t["give_day"], t["give_part"])
    b_shift = _shift_text(t["want_day"], t["want_part"])
    with _req_lock:
        rec = (a.get("approvals") or {}).get(t.get("aid") or "")
        status = rec.get("status") if rec else None
        if status == "pending":
            rec["status"] = "withdrawn"
            rec["withdrawn_by"] = _full_name(u)
            t["status"] = "withdrawn"
    menu = kb([[("☰ Menu", "trade:menu")]])
    if status == "approved":
        first = _esc(a.get("first_name") or "the other volunteer")
        send_message(chat_id, f"This swap is already approved. If you can't do it, do not submit your form, "
                              f"and tell {first}.", menu)
        return
    if status != "pending":
        _trade_said_yes(chat_id, found, code)
        return
    if rec.get("group") and rec.get("msg"):
        edit_message(rec["group"], rec["msg"], f"{rec.get('text', '')}\n\n<b>✖️ Withdrawn by {_esc(_full_name(u))}</b>")
    if u.get("step") == "trade_answer" and u.get("_trade") == code:
        reset_answers(u)
    send_message(chat_id, f"Withdrawn. Your shift on {b_shift} is unchanged.", menu)
    send_message(a_chat, f"{_esc(_full_name(u))} withdrew the swap. Your shift on {a_shift} is unchanged.",
                 kb([[("🔁 Ask someone else", f"trade:again:{code}")], [("☰ Menu", "trade:menu")]]))
    _reshow_offer(chat_id, u, code)


def _trade_yes(chat_id, u, found, code) -> None:
    """Yes: the whole swap was set by the volunteer who asked."""
    a_chat, a, t = found
    menu = kb([[("☰ Menu", "trade:menu")]])
    a_shift = _shift_text(t["give_day"], t["give_part"])
    b_shift = _shift_text(t["want_day"], t["want_part"])
    first = _esc(a.get("first_name") or "They")
    if (_swap_conflict(a_chat, a, t["give_day"], t["give_part"], links=False)
            or _approved_hit(a, t["give_day"], t["give_part"]) is not None):
        with _req_lock:
            t["status"] = "cancelled"
        send_message(chat_id, f"{first} already has a swap request for that shift, so this one is no longer open.", menu)
        return
    ready = _approved_hit(u, t["want_day"], t["want_part"])
    if ready is not None:
        _approved_screen(chat_id, u, ready)
        return
    mine = _swap_conflict(chat_id, u, t["want_day"], t["want_part"])
    if mine:
        _swap_dup_screen(chat_id, mine)
        return
    with _req_lock:
        claimed = t.get("status") == "open"
        if claimed:
            t.update({"status": "agreed", "with": chat_id, "b_day": t["want_day"], "b_part": t["want_part"]})
    if not claimed:
        send_message(chat_id, _trade_closed_text(chat_id, found) or "That swap request is no longer open.", menu)
        return
    b_name = _esc(_full_name(u))
    aid, rec = _swap_submit(
        a_chat, a, t["give_day"], t["give_part"], "trade",
        f"{b_shift} (swap with {_full_name(u)})", _trade_reason(a, u, b_shift),
        partner=(chat_id, u, t["want_day"], t["want_part"],
                 f"{a_shift} (swap with {_full_name(a)})", _trade_reason(u, a, a_shift)),
        trade=code)
    if rec is None:
        # Coordinators unreachable: the offer stays open so Yes works again.
        with _req_lock:
            t["status"] = "open"
            t.pop("with", None)
            tell_asker = not t.get("told_unreachable")
            t["told_unreachable"] = True
        if not _busy_elsewhere(u, code):
            u["step"], u["_trade"] = "trade_answer", code
        send_message(chat_id, "⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b> "
                              "Please tap Yes again in a few minutes.",
                     kb([[("✅ Yes", f"trade:yes:{code}"), ("❌ No", f"trade:no:{code}")]]))
        if tell_asker:
            send_message(a_chat, f"⚠️ {b_name} said Yes to your swap, but I couldn't reach the coordinators. "
                                 "<b>Nothing was sent.</b> They will tap Yes again in a few minutes.",
                         kb([[("☰ Menu", "trade:menu")]]))
        return
    with _req_lock:
        t["aid"] = aid
    if not _busy_elsewhere(u, code):
        reset_answers(u)
    if rec["status"] == "approved":
        # No coordinators' group: both go straight to their own form.
        _swap_deliver(a_chat, a, aid, rec, f"🤝 {b_name} said <b>Yes</b>.", "⚠️ <b>Not sent yet.</b>")
        return
    waiting = ("📨 Sent to the coordinators for approval. I'll message you here when they answer. "
               "<b>Nothing has changed yet.</b>")
    send_message(a_chat, f"🤝 {b_name} said <b>Yes</b> to the swap.\n{waiting}",
                 kb([[("✖️ Withdraw request", f"swdrop:{aid}")], [_MENU_BTN]]))
    send_message(chat_id, f"<b>Swap request</b>\n➖ Giving up: {b_shift}\n"
                          f"➕ Instead: {_esc(rec['partner']['instead'])}\n\n{waiting}",
                 kb([[_MENU_BTN]]))


def handle_swap_callback(chat_id, u, kind, value, message_id=None):
    sw = u.get("_swap") or {}
    step = u.get("step")
    if kind == "swgive":
        if step != "swap_give_part" or value not in _SWAP_PART or not sw.get("give_day"):
            _swap_stale(chat_id, u)
            return
        sw["give_part"] = value
        ask_swap_want_day(chat_id, u)
        return
    if kind == "swwant":
        if (value == "same" and step == "swap_want_day" and sw.get("give_day")
                and sw.get("give_part") in ("am", "pm")):
            # One tap: the other half of the same day.
            sw["want_day"] = sw["give_day"]
            sw["want_part"] = "pm" if sw["give_part"] == "am" else "am"
            if message_id:
                edit_message(chat_id, message_id, f"Day I want instead: <b>{_nice(sw['give_day'])}</b>")
            ask_swap_how(chat_id, u)
            return
        if step != "swap_want_part" or value not in _SWAP_PART or not sw.get("give_day") or not sw.get("want_day"):
            _swap_stale(chat_id, u)
            return
        sw["want_part"] = value
        ask_swap_how(chat_id, u)
        return
    if kind == "swhow":
        if step != "swap_how" or not _swap_ready(sw) or value not in ("person", "solo"):
            _swap_stale(chat_id, u)
            return
        if not _dates_ok(sw["give_day"], sw["want_day"]):
            _say_then_menu(chat_id, u, "That day has passed.")
            return
        if value == "person":
            start_trade_offer(chat_id, u)
        else:
            _swap_solo(chat_id, u)
        return
    if kind == "swto":
        # A button from the older swap screens.
        if str(step or "").startswith("swap_"):
            _swap_stale(chat_id, u)
        else:
            ask_swap_give_day(chat_id, u)
        return

    # kind == "trade"
    sub, _, code = value.partition(":")
    code = code.partition(":")[0]
    if sub == "menu":
        _back_to_menu(chat_id, u)
        return
    found = _find_trade(code)
    menu = kb([[("☰ Menu", "trade:menu")]])
    if sub in ("cancel", "again"):
        # The volunteer who asked: take the link back / make a new one.
        if not found or found[0] != chat_id:
            _say_then_menu(chat_id, u, _STALE_BUTTON)
            return
        t = found[2]
        if sub == "again":
            if not _dates_ok(t.get("give_day"), t.get("want_day")):
                _say_then_menu(chat_id, u, "That day has passed.")
                return
            start_trade_offer(chat_id, u, shifts=t)
            return
        if t.get("status") == "agreed" and t.get("aid"):
            withdraw_swap(chat_id, u, t["aid"])
            return
        with _req_lock:
            was_open = t.get("status") == "open"
            if was_open:
                t["status"] = "cancelled"
        if not was_open:
            send_message(chat_id, "That request was already answered or cancelled.", kb([[_MENU_BTN]]))
            return
        send_message(chat_id, f"Cancelled. Your shift on {_shift_text(t['give_day'], t['give_part'])} is unchanged.",
                     kb([[_MENU_BTN]]))
        if u.get("step") == "swap_how" and _swap_ready(u.get("_swap") or {}):
            ask_swap_how(chat_id, u)
        _reshow_offer(chat_id, u, code)
        return
    if sub not in ("yes", "no", "out") or not found or found[0] == chat_id or not found[2].get("want_day"):
        send_message(chat_id, "That swap request is no longer open.", menu)
        return
    a_chat, a, t = found
    if a.get("side") != u.get("side") or not has_profile(u):
        send_message(chat_id, "That swap request is no longer open.", menu)
        return
    closed = _trade_closed_text(chat_id, found)
    if closed:
        send_message(chat_id, closed, menu)
        return
    if t.get("status") == "agreed":
        # This volunteer is the one who said Yes.
        if sub == "yes":
            _trade_said_yes(chat_id, found, code)
        else:
            _trade_withdraw(chat_id, u, found, code)
        return
    if sub == "out":
        send_message(chat_id, "That swap request is no longer open.", menu)
        return
    if sub == "no":
        # One person's No never closes the link for anyone else.
        with _req_lock:
            said = t.setdefault("no", [])
            first_no = chat_id not in said
            if first_no:
                said.append(chat_id)
        if not _busy_elsewhere(u, code):
            reset_answers(u)
        send_message(chat_id, "OK, no swap. Nothing was changed.", menu)
        if first_no:
            send_message(a_chat, f"❌ {html.escape(_full_name(u), quote=False)} can't swap for "
                                 f"{_shift_text(t['give_day'], t['give_part'])}. Your shift is unchanged.",
                         kb([[("🔁 Ask someone else", f"trade:again:{code}")], [("☰ Menu", "trade:menu")]]))
        return
    _trade_yes(chat_id, u, found, code)


def swap_undo(chat_id, u, ref) -> bool:
    """'Undo: I can't come' on a cancelled swap: the swap's reason and its
    links are kept on the new request. False when ref is not a swap (the
    normal undo then runs)."""
    reqs = u.get("requests") or []
    rec = next((r for r in reqs if r.get("ref") == ref), None)
    if rec is None:
        return False
    old = rec if rec.get("kind") == "absence" else next((r for r in reqs if r.get("ref") == rec.get("cancels")), None)
    if not old or not old.get("swap"):
        return False
    part = _PART_KEY.get(old.get("part_of_day") or "")
    try:
        day = datetime.date.fromisoformat(old.get("first", ""))
    except ValueError:
        return False
    if part is None or old.get("first") != old.get("last") or day < _today():
        return False
    # Same checks as the ordinary undo: only when that absence really is
    # cancelled (or a cancel was submitted) and the undo was not done already.
    key = old["ref"]
    back = next((r for r in reversed(reqs) if r.get("kind") == "back_in" and r.get("cancels") == key
                 and r.get("status") in BACK_IN_LABELS), None)
    done = any(r.get("kind") == "absence" and r.get("undoes") == key
               and r.get("status") in ("sent", "applied", "pending", "review") for r in reqs)
    if (back is None and old.get("status") != "cancelled") or done:
        _menu_with_note(chat_id, u, "That absence is not cancelled.")
        return True
    reason = old.get("swap_reason") or f"SWAP: wants {old['swap']} instead."
    keep = {k: old[k] for k in ("swap_aid", "swap_owner", "partner_chat", "partner_name", "partner_shift",
                                "partner_ref", "swap_who") if k in old}
    keep["undoes"] = key
    # A second tap shows the same form again: never one more request per tap.
    again = next((r for r in reqs if r.get("kind") == "absence" and r.get("undoes") == key
                  and r.get("status") == "opened" and not r.get("rid") and r.get("part_of_day") in _PART_KEY
                  and r.get("single_day")), None)
    if again is not None:
        req, url = None, _unsent_url(u, again)
    else:
        req, url = _swap_form(chat_id, u, _fmt_date(day), part,
                              "trade" if old.get("partner_chat") is not None else "day",
                              old["swap"], reason, group=old.get("swap_group"), extra=keep)
    if req is not None:
        with _req_lock:
            # Both sides' pointers follow the new request.
            other = users.get(old.get("partner_chat")) or {}
            for r in other.get("requests") or []:
                if r.get("partner_ref") == old.get("ref") and r.get("swap_aid") == old.get("swap_aid"):
                    r["partner_ref"] = req["ref"]
            owner = users.get(old.get("swap_owner")) or {}
            appr = (owner.get("approvals") or {}).get(old.get("swap_aid") or "")
            if appr:
                if old.get("swap_owner") == chat_id:
                    appr["ref"] = req["ref"]
                elif (appr.get("partner") or {}).get("chat") == chat_id:
                    appr["partner"]["ref"] = req["ref"]
    send_message(chat_id, f"<b>Undoing your cancel:</b> this puts your swap back. {_LAST_STEP}\n"
                          f"🔁 {_req_shift(old)} → {_esc(old['swap'])}", _form_markup(url))
    return True


def _swap_late_candidates(by_user: dict, is_owner, kind, first, last, when) -> None:
    """Approved swaps keep matching on their exact date for 7 days (the form
    is often submitted the day after the coordinator approves). Adds those
    requests to apply_phone_result's candidates; caller holds _req_lock."""
    if kind != "absence":
        return
    for chat_id, u in users.items():
        if not is_owner(u):
            continue
        for r in u.get("requests") or []:
            created = _created(r)
            if (not r.get("swap_aid") or r.get("kind") != "absence" or r.get("rid")
                    or r.get("status") not in ("opened", "sent") or created is None
                    or not (MATCH_WINDOW < abs(when - created) <= SWAP_MATCH_WINDOW)
                    or r.get("first") != first.isoformat() or r.get("last") != last.isoformat()):
                continue
            by_user.setdefault(chat_id, []).append(r)


def _swap_narrow(pool: dict, rid, first, last, part) -> dict:
    """Several volunteers share the last 4 digits and a swap is among the
    candidates (two people trading halves of the same day). Tell them apart
    by exact date + part of day. Still unclear: nobody is messaged (as
    before) and the coordinators are told once. Caller holds _req_lock."""
    if len(pool) < 2 or not any(r.get("swap_aid") for rs in pool.values() for r in rs):
        return pool
    if part:
        exact = {c: [r for r in rs if r.get("part_of_day") == part and r.get("first") == first.isoformat()
                     and r.get("last") == last.isoformat()] for c, rs in pool.items()}
        exact = {c: rs for c, rs in exact.items() if rs}
        if len(exact) == 1:
            return exact
    if rid not in _unmatched_rids:
        _unmatched_rids.append(rid)
        del _unmatched_rids[:-200]
        names = ", ".join(sorted(_esc(_full_name(users[c])) for c in pool if c in users))
        for group in {r["swap_group"] for rs in pool.values() for r in rs if r.get("swap_group")}:
            _group_outbox.append((group, f"⚠️ {names}: forms received but could not be matched automatically."))
    return pool


# --------------------------------------------------------------------------
# Update handling
# --------------------------------------------------------------------------


def handle_command(chat_id, u, text, from_user):
    parts = text.split()
    cmd = parts[0].lower().split("@")[0]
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
        found = _find_trade(trade_code)
        if not has_profile(u) and (not found or not _trade_open(found[2]) or not found[2].get("want_day")):
            # A dead link: say so now, not after phone, side and name.
            u.pop("_pending_trade", None)
            resume_signup(chat_id, u, from_user, "That swap request is no longer open.\n")
            return True
    if cmd in ("/start", "/absence", "/trade", "/switch"):  # /switch (direct submit) is retired: just the menu
        if "_np" in u:
            cancel_profile_change(chat_id, u)
        elif has_profile(u):
            if needs_last_name(u):
                prompt_last_name_heal(chat_id, u)
                return True
            reset_answers(u)
            ask_entry_choice(chat_id)
        else:
            resume_signup(chat_id, u, from_user)
        return True
    if cmd == "/profile":
        if not has_profile(u):
            resume_signup(chat_id, u, from_user)
            return True
        if "_np" in u:
            cancel_profile_change(chat_id, u)
            return True
        show_profile(chat_id, u)
        return True
    return False


def handle_text(chat_id, u, text, from_user):
    if text.strip().lower() == "profile":
        text = "/profile"
    if text.startswith("/"):
        if handle_command(chat_id, u, text, from_user):
            return
    step = u.get("step")

    if "_np" in u and "".join(ch for ch in text.lower() if ch.isalpha()) == "cancel":
        cancel_profile_change(chat_id, u)
        return
    if step in ("full_name", "first_name_typed"):
        trouble = _name_trouble(text)
        first, last = ("", "") if trouble else split_full_name(text)
        if trouble == "long":
            ask_full_name(chat_id, u, NAME_TOO_LONG)
        elif not first or _too_short(first) or (last and _too_short(last)):
            ask_full_name(chat_id, u)
        elif last:
            ask_name_check(chat_id, u, first, last)
        else:
            u["_guess_first"] = first
            u["step"] = "last_name_typed"
            send_message(chat_id, f"Thanks, {html.escape(first, quote=False)}. And your <b>last name</b>?",
                         _signup_kb(u, []))
        return
    if step in ("last_name_typed", "last_name_only"):
        first = _clean_name(u.get("_guess_first") or u.get("first_name", ""))
        trouble = _name_trouble(text)
        last = "" if trouble else last_name_from(text, first)
        if not first:
            ask_full_name(chat_id, u)
        elif trouble == "long":
            ask_last_name_typed(chat_id, u, first, NAME_TOO_LONG)
        elif not last or _too_short(last) or last.casefold() == first.casefold():
            # 'yes', 'H', '123', or the first name again: not a last name.
            ask_last_name_typed(chat_id, u, first)
        else:
            ask_name_check(chat_id, u, first, last)
        return
    if step in ("name_check", "name_confirm"):
        # They typed instead of tapping. Yes / No words do what the buttons
        # do; a different full name is taken as the correction; anything
        # else keeps the name on screen (never thrown away silently).
        gf, gl = u.get("_guess_first") or "", u.get("_guess_last") or ""
        if typed_yes(text):
            handle_callback(chat_id, u, "name:yes", from_user)
            return
        if typed_no(text):
            handle_callback(chat_id, u, "name:no", from_user)
            return
        trouble = _name_trouble(text)
        first, last = ("", "") if trouble else split_full_name(text)
        typed = _clean_name(text).casefold()
        same = (typed in (gf.casefold(), gl.casefold(), f"{gf} {gl}".casefold(), f"{gl} {gf}".casefold())
                or (first.casefold(), last.casefold()) == (gf.casefold(), gl.casefold()))
        if first and last and not same and not _too_short(first) and not _too_short(last):
            ask_name_check(chat_id, u, first, last)
        else:
            hint = NAME_TOO_LONG if trouble == "long" else "Please tap ✅ Yes or ✏️ No."
            resume_signup(chat_id, u, from_user, hint)
        return
    if step == "phone":
        phone = _typed_phone(text)
        if phone:
            # Typed the number instead of tapping the share button: show it
            # back first, a typed number can have a typo.
            u["_guess_phone"] = phone
            ask_phone_check(chat_id, u)
        else:
            send_message(chat_id, PHONE_HELP, _phone_kb(u))
        return
    if step == "phone_check":
        phone = _typed_phone(text)
        if typed_yes(text):
            handle_callback(chat_id, u, "phone:yes", from_user)
        elif typed_no(text):
            handle_callback(chat_id, u, "phone:no", from_user)
        elif phone:
            u["_guess_phone"] = phone
            ask_phone_check(chat_id, u)
        else:
            resume_signup(chat_id, u, from_user, "Please tap ✅ Yes or ✏️ No.")
        return
    if step == "profile_view":
        if typed_yes(text):
            handle_callback(chat_id, u, "profile:reset", from_user)
            return
        if typed_no(text):
            _back_to_menu(chat_id, u)
            return
        u["step"] = step = "entry"
    if _absence_typed(chat_id, u, text, step):  # absence / cancel / undo screens
        return
    if step in ("single_day", "first_day", "last_day"):
        typed = _parse_mdy(text.strip())
        if typed is None or typed < _today() or (step == "last_day" and _range_start(u) and typed < _range_start(u)):
            # "ok", "saturday", a past date: don't save it as the date.
            send_message(chat_id, "Please <b>tap a date</b> on the calendar above.", kb([[("☰ Menu", "latest:menu:")]]))
            return
        text = _fmt_date(typed)
    if step == "single_day":
        u["answers"]["single_day"] = text.strip()
        after_single_day(chat_id, u)
        return
    if step == "first_day":
        u["_range_start"] = _parse_mdy(text).isoformat()
        u["answers"]["first_day"] = text.strip()
        u["step"] = "last_day"
        ask_last_day(chat_id, u, min_date=_parse_mdy(text))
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
        swap_typed(chat_id, u, text)
        return
    if step == "side":
        side = typed_side(text)
        if side:
            handle_callback(chat_id, u, "side:" + side, from_user)
        else:
            ask_side(chat_id, "Please tap one of the two buttons.")
        return
    if step in ("sickday", "sickpart", "part_of_day"):
        send_message(chat_id, "Please <b>tap one of the buttons</b> above.", kb([[("☰ Menu", "latest:menu:")]]))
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
        resume_signup(chat_id, u, from_user)


_contact_at: dict = {}
_prev_contact: dict = {}
CONTACT_REPEAT_SECONDS = 60


def handle_contact(chat_id, u, contact, from_user=None, repeat=False):
    from_user = from_user or {}
    if has_profile(u) and "_np" not in u:
        # Already signed in: a contact card never overwrites the saved phone.
        handle_other(chat_id, u, {}, from_user)
        return
    owner = contact.get("user_id")
    if owner and str(owner) != str(from_user.get("id") or chat_id):
        # Somebody else's contact card (in a private chat the chat id is the
        # sender's own id).
        if u.get("step") not in SIGNUP_STEPS:
            u["step"] = "phone"
        send_message(chat_id, "Please share your own number with the button below.", _phone_kb(u))
        return
    phone = "".join(ch for ch in str(contact.get("phone_number") or "") if ch.isdigit())
    if len(phone) < 7:
        resume_signup(chat_id, u, from_user, "Please use the buttons, or type your answer.")
        return
    now = time.monotonic()
    again = (repeat and _draft(u).get("phone") == phone and u.get("step") == "side"
             and now - _contact_at.get(chat_id, -1e9) < CONTACT_REPEAT_SECONDS)
    _contact_at[chat_id] = now
    if again:
        return  # the same contact shared twice in a row: the side question is already on screen
    save_phone(chat_id, u, phone, from_user)


def handle_callback(chat_id, u, data, from_user, message_id=None):
    kind, _, value = data.partition(":")

    # ONE guard for every old button: nothing but sign-up works without a
    # complete profile, and nothing is stored.
    if kind == "appr":
        send_message(chat_id, "Only the coordinators' group can answer this.",
                     _menu_kb() if has_profile(u) else None)
        if not has_profile(u):
            resume_signup(chat_id, u, from_user)
        return
    if kind not in ("side", "name", "phone", "profile"):
        if not has_profile(u):
            resume_signup(chat_id, u, from_user)
            return
        if needs_last_name(u):
            prompt_last_name_heal(chat_id, u)
            return

    if "_np" in u and kind not in ("side", "name", "phone", "profile"):
        # Some other (older) button during a profile change: the change is
        # dropped, nothing was saved, back to the menu.
        cancel_profile_change(chat_id, u)
        return

    if kind == "side":
        if (value not in SIDE_NAMES or u.get("step") not in ("side",) + _NAME_STEPS
                or (has_profile(u) and "_np" not in u) or not _draft(u).get("phone")):
            stale_button(chat_id, u, from_user)
            return
        _draft(u)["side"] = value
        ask_name_step(chat_id, u, from_user)
        return

    if kind == "phone":
        phone = u.get("_guess_phone")
        if u.get("step") != "phone_check" or not phone or value not in ("yes", "no"):
            stale_button(chat_id, u, from_user)
        elif value == "yes":
            save_phone(chat_id, u, phone, from_user)
        else:
            u.pop("_guess_phone", None)
            u["step"] = "phone"
            send_message(chat_id, PHONE_HELP, _phone_kb(u))
        return

    if kind == "name":
        if u.get("step") not in (("name_confirm", "name_check") if value == "yes" else _NAME_STEPS):
            # Sign-up is over (or this Yes was already used): change nothing.
            stale_button(chat_id, u, from_user)
            return
        if value == "yes":
            first = u.pop("_guess_first", "")
            last = u.pop("_guess_last", "")
            if first and last:
                np = u.pop("_np", None)
                was_new = not has_profile(u)
                if np is not None:
                    # Profile change finished: only now replace the old one.
                    u["phone"] = np.get("phone") or u.get("phone")
                    u["side"] = np.get("side") or u.get("side")
                u["first_name"] = first
                u["last_name"] = last
                reset_answers(u)
                if was_new:
                    u["_hello"] = f"You're all set, {html.escape(first, quote=False)}. 🙏\n"
                elif np is not None:
                    u["_hello"] = "Your details are updated. 🙏\n"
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

    if kind == "profile":
        if not has_profile(u):
            resume_signup(chat_id, u, from_user)
        elif value == "reset":
            # Change the profile: the saved one stays in place (and keeps
            # matching form results) until the new one is complete.
            reset_answers(u)
            for key in ("_guess_first", "_guess_last", "_guess_phone"):
                u.pop(key, None)
            u["_np"] = {}
            u["step"] = "phone"
            start_profile(chat_id)
        elif "_np" in u:
            cancel_profile_change(chat_id, u)
        elif value == "show":
            show_profile(chat_id, u)
        else:
            stale_button(chat_id, u, from_user)
        return
    if kind == "swdrop" and SWAP_ENABLED:
        withdraw_swap(chat_id, u, value)
        return
    if kind == "swcancel" and SWAP_ENABLED:
        cancel_approved_swap(chat_id, u, value)
        return
    if SWAP_ENABLED and kind in ("latest", "mine") and value.startswith("undo:") and swap_undo(chat_id, u, value[5:]):
        return
    if kind in ("swgive", "swto", "swwant", "swhow", "trade") and SWAP_ENABLED:
        handle_swap_callback(chat_id, u, kind, value, message_id)
        return

    if _absence_callback(chat_id, u, kind, value, message_id):  # absence / cancel / undo buttons
        return
    if kind == "entry":
        reset_answers(u)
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
            if step in ("swap_give_day", "swap_want_day") and SWAP_ENABLED:
                swap_day_picked(chat_id, u, step, picked, message_id)
                return
            if step == "single_day":
                u["answers"]["single_day"] = _fmt_date(picked)
                if message_id:
                    edit_message(chat_id, message_id, f"📅 {'Coming' if u.get('_cancel') else 'Away'} on <b>{_nice(picked)}</b>")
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
                    label = _nice_range(start, picked) if start else _nice(picked)
                    edit_message(chat_id, message_id, f"📅 {'Coming' if u.get('_cancel') else 'Away'} <b>{label}</b>")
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
    step = (users.get(chat_id) or {}).get("step")
    if str(data).startswith("cal:pick") and step in ("first_day", "last_day"):
        # Only a range is picked twice on the SAME message (first day, then
        # the last day, which may be the same date). Everywhere else a second
        # identical tap is a double tap and gets no second answer.
        key += (step,)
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
                _flush_group_outbox()  # the group is reachable: send notes that were kept
            else:
                answer_callback(cq["id"], "Please message the bot directly.")
            return
        u = get_user(chat_id)
        answer_callback(cq["id"])
        if is_double_tap(chat_id, message_id, cq.get("data", "")):
            return
        _prev_contact.pop(chat_id, None)
        _expire_swaps(chat_id, u)
        _collapse_tapped(chat_id, cq)
        try:
            handle_callback(chat_id, u, cq.get("data", ""), cq.get("from", {}), message_id)
        except (KeyError, ValueError, TypeError):
            logger.exception("Stale or unexpected button; back to the menu")
            if has_profile(u):
                reset_answers(u)
                send_message(chat_id, "That button is from an earlier step.")
                ask_entry_choice(chat_id)
            else:
                u["step"] = "phone"
                start_profile(chat_id)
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
    _expire_swaps(chat_id, u)
    repeat = _prev_contact.pop(chat_id, False)  # the update just before this one was a contact too

    if "contact" in message:
        _prev_contact[chat_id] = True
        handle_contact(chat_id, u, message["contact"], message.get("from", {}), repeat)
        return

    text = message.get("text", "")
    if text:
        handle_text(chat_id, u, text, message.get("from", {}))
    else:
        handle_other(chat_id, u, message, message.get("from", {}))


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
