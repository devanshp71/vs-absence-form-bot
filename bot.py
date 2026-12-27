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
     One message, one tap ("Open form and submit") and it's submitted.
"""

import calendar
import collections
import csv
import datetime
import difflib
import email.utils
import hashlib
import hmac
import html
import http.client
import ssl
import json
import logging
import io
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# r5 ops (O8): the host shows everything written to stderr as an error (red).
# INFO and WARNING go to stdout, ERROR and above to stderr, and every event is
# ONE line (a traceback is joined with " | ").
import sys


class _OneLine(logging.Formatter):
    def format(self, record):
        return " | ".join(part.strip() for part in super().format(record).splitlines() if part.strip())


def _setup_logging() -> None:
    fmt = _OneLine("%(asctime)s - %(levelname)s - %(message)s")
    out = logging.StreamHandler(sys.stdout)
    out.setLevel(logging.INFO)
    out.addFilter(lambda record: record.levelno < logging.ERROR)
    err = logging.StreamHandler(sys.stderr)
    err.setLevel(logging.ERROR)
    for handler in (out, err):
        handler.setFormatter(fmt)
    root = logging.getLogger()
    if not root.handlers:  # (as basicConfig: an embedding program's own handlers are left alone)
        root.addHandler(out)
        root.addHandler(err)
    root.setLevel(logging.INFO)


_setup_logging()
logger = logging.getLogger("vs-absence-bot-v2")

# Second language (Gujarati). T("English text", name=...) answers in the
# language of the volunteer being written to; see i18n.py.
import i18n
from i18n import N, Nb, T, T_dyn, Tb, Tb_dyn, current_lang, english, lang_for, to_latin, use_lang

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
HEALTH_PATH = "/health"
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
# Gujarati (v3). Off unless GUJARATI_ENABLED=1: no language button, the
# /language commands and the typed words "Gujarati" / "English" do nothing
# special, and every volunteer is written to in English, exactly as before.
# Turn it on once lang_gu.py is translated.
GUJARATI_ENABLED = os.environ.get("GUJARATI_ENABLED", "").strip() == "1"
if GUJARATI_ENABLED and not i18n.usable():
    # lang_gu.py is missing, damaged or empty: there is nothing to switch to.
    logger.warning("GUJARATI_ENABLED=1, but there is no usable Gujarati text (%s). The bot runs in ENGLISH ONLY: "
                   "no language button, exactly as with GUJARATI_ENABLED unset.",
                   i18n.load_problem or "lang_gu.py holds no translated text")
    GUJARATI_ENABLED = False
# Rapid double taps on the same button are ignored within this many seconds.
DOUBLE_TAP_SECONDS = 3.0
# v4 simple (owner, Dec 25: "too much to read, too many options ... just click click click, in the end confirm
# everything"). One message that changes as the volunteer taps, a three-button menu, one question at a time, one
# last "Is this right?", and no message that asks nothing of them. SIMPLE_BOT=0 brings the v3.4 screens back.
SIMPLE = os.environ.get("SIMPLE_BOT", "1").strip() != "0"
if SIMPLE:
    SHOW_MY_ABSENCES = True  # it is one of the three buttons
# The message changes under the finger: a second tap that lands on the NEW buttons this soon was meant for the old ones.
EDIT_GUARD_SECONDS = 0.8
# A slow second tap (about a second later) is no harm on a question, but these act at once: 2.5 times as long.
_ACTS_AT_ONCE = ("swstop:", "swundo:", "swdrop:", "swcancel:", "swok:go", "trade:yes:", "trade:nosure:", "trade:cancel:",
                 "trade:out:", "unsent:", "fc:", "change:none:", "appr:", "nf:")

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
i18n.bind(lambda chat_id: users.get(chat_id), lambda: GUJARATI_ENABLED)

# Mount a Railway Volume at this path and the JSON file below survives a
# container restart/sleep-wake cycle. Without a Volume attached, DATA_DIR
# just points at ordinary (ephemeral) container disk -- saving still works
# for as long as that particular container is alive, but a fresh container
# starts from an empty file again, same as the old memory-only behavior.
DATA_DIR = os.environ.get("DATA_DIR", "/data")
STATE_FILE = os.path.join(DATA_DIR, "users.json")


# r3 robust: imports used only by the state/HTTP hardening below (kept here,
# next to their only users).
import atexit
import glob
import signal

META_SUFFIX = ".meta"          # users.json.meta: update ids already handled
RECOVERY_SUFFIX = ".recovery"  # where saves go while users.json must not be touched
SEEN_UPDATES_MAX = 500
SAVE_BG_BYTES = 2_000_000      # a state file bigger than this is written by the writer thread
_state_aside: dict = {}        # top-level entries of the file that are not volunteers
_state_frozen = False          # True: never write STATE_FILE (see load_users)
_seen_updates: list = []
_seen_update_set: set = set()
_save_mutex = threading.Lock()  # one writer at a time
_save_flag = threading.Lock()
_save_dirty = False
_save_slow = False
_save_wake = threading.Event()
_saver_started = False
_meta_written = None
_REQ_TEXT_KEYS = ("kind", "status", "created", "summary", "first", "last", "part_of_day", "time_text",
                  "single_day", "first_day", "last_day", "one_or_multiple")


def _atomic_write(path: str, text: str) -> None:
    """Unique temp file in the same directory, flushed and fsynced, then
    renamed over the target: a reader (or a kill) sees the old file or the
    new one, never half of one."""
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    try:  # make the rename itself durable (not possible on every platform)
        fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _keep_bad_copy(raw: bytes) -> "str | None":
    """Byte-for-byte copy of an unreadable state file as
    users.json.bad-<UTC time>. Returns its path, or None when the copy could
    not be made and verified."""
    try:
        for old in glob.glob(glob.escape(STATE_FILE) + ".bad-*"):
            if os.path.getsize(old) == len(raw):
                with open(old, "rb") as f:
                    if f.read() == raw:
                        return old  # the same damaged file was kept on an earlier start
        stamp = _utcnow().strftime("%Y%m%dT%H%M%SZ")
        path, n = f"{STATE_FILE}.bad-{stamp}", 0
        while os.path.exists(path):
            n += 1
            path = f"{STATE_FILE}.bad-{stamp}-{n}"
        with open(path, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        with open(path, "rb") as f:
            return path if f.read() == raw else None
    except Exception:  # noqa: BLE001
        return None


def _parse_state(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("state is not a JSON object")
    return data


def _salvage_state(raw: bytes) -> "dict | None":
    """A complete JSON object followed by junk (what two writers sharing one
    temp file used to leave): the complete object is still good."""
    try:
        data, _ = json.JSONDecoder().raw_decode(raw.decode("utf-8", errors="replace").lstrip())
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) and data else None


def _heal_user(u: dict) -> None:
    """Make one loaded record safe to use. Nothing is thrown away: what can't
    be used is moved under the record's reserved "_aside" key, which is saved
    back untouched."""
    if not isinstance(u.get("mode"), str):
        u["mode"] = "A"
    if "side" in u and u["side"] not in SIDE_LABELS:
        del u["side"]  # sign-up asks again
    if "lang" in u and u["lang"] not in i18n.LANGS:
        del u["lang"]  # English
    if _is_chat_id(u.get("phone")):
        u["phone"] = str(u["phone"])
    if "answers" in u and not isinstance(u["answers"], dict):
        u["answers"] = {}
    aside = u.get("_aside") if isinstance(u.get("_aside"), dict) else {}
    reqs = u.get("requests")
    if "requests" in u and not isinstance(reqs, list):
        if reqs:
            aside.setdefault("requests_value", []).append(reqs)
        reqs = u["requests"] = []
    if reqs:
        bad = [r for r in reqs if not isinstance(r, dict)]
        if bad:
            aside.setdefault("requests", []).extend(bad)
            reqs[:] = [r for r in reqs if isinstance(r, dict)]
        for r in reqs:
            if not isinstance(r.get("ref"), str) or not r["ref"]:
                r["ref"] = "x" + secrets.token_urlsafe(8)[:9]
            for key in _REQ_TEXT_KEYS:
                if key in r and not isinstance(r[key], str):
                    del r[key]
            if "seen" in r and not isinstance(r["seen"], list):
                del r["seen"]
    for name, keys in (("approvals", ("give_day", "give_part", "instead", "reason", "kind")),
                       ("trades", ("give_day", "give_part", "want_day", "want_part"))):
        box = u.get(name)
        if name in u and not isinstance(box, dict):
            if box:
                aside.setdefault(name + "_value", []).append(box)
            box = u[name] = {}
        for key, rec in list((box or {}).items()):
            if not isinstance(rec, dict):
                aside.setdefault(name, {})[key] = box.pop(key)
                continue
            for k in keys:
                if not isinstance(rec.get(k), str):
                    rec[k] = ""
            if "partner" in rec and not isinstance(rec["partner"], dict):
                aside.setdefault(name + "_partner", {})[key] = rec.pop("partner")
    if aside:
        u["_aside"] = aside


def load_users() -> None:
    """Read users.json (+ users.json.meta).

    Missing file: start empty. A file that cannot be parsed (empty, cut off,
    not JSON, not an object) is never silently destroyed:
      1. its bytes are copied to users.json.bad-<UTC time> and read back;
      2. an ERROR is logged;
      3. the bot starts with whatever can be trusted (a complete object at
         the start of the file, else nothing) and keeps serving;
      4. users.json is overwritten by the next save ONLY IF step 1 succeeded.
         If the copy could not be made, users.json is left alone for the whole
         run and saves go to users.json.recovery, which the next start reads.
    The .bad-* copies are never deleted by the bot.

    Entries that are not volunteers (non-numeric keys, records that are not
    objects) are skipped, kept in _state_aside and written back untouched."""
    global users, _state_frozen, _meta_written
    for stale in glob.glob(glob.escape(STATE_FILE) + "*.tmp"):
        try:
            os.unlink(stale)  # left by a kill in the middle of a save
        except OSError:
            pass
    recovery = STATE_FILE + RECOVERY_SUFFIX
    raw = data = None
    frozen = False
    try:
        with open(STATE_FILE, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        logger.info("No saved state file at %s yet -- starting fresh.", STATE_FILE)
    except Exception as exc:  # noqa: BLE001
        frozen = True
        logger.error("Failed to load saved state from %s: %s. It is left untouched; saving to %s",
                     STATE_FILE, type(exc).__name__, recovery)
    if raw is not None:
        try:
            data = _parse_state(raw)
        except Exception as exc:  # noqa: BLE001
            copy = _keep_bad_copy(raw)
            frozen = copy is None
            data = _salvage_state(raw)
            logger.error("Failed to load saved state from %s: %s. %s; %s",
                         STATE_FILE, type(exc).__name__,
                         f"copy kept as {copy}" if copy else f"NO copy could be made, so it is left untouched and saves go to {recovery}",
                         "the complete part was recovered" if data else "starting empty")
    if raw is None or frozen or data is None:
        try:
            with open(recovery, "rb") as f:
                data = _parse_state(f.read())  # written by a run that could not use users.json
            logger.warning("Loaded state from %s", recovery)
            if not frozen:
                os.replace(recovery, f"{recovery}.used-{_utcnow().strftime('%Y%m%dT%H%M%SZ')}")
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load %s: %s", recovery, type(exc).__name__)
    data = data if isinstance(data, dict) else {}
    _coord_adopt(data.get(_COORD_KEY))  # r5 group: group ids that changed, open TO DOs of the group
    loaded, aside = {}, {}
    for k, v in data.items():
        if k in (_OUTBOX_KEY, _COORD_KEY):
            continue
        try:
            chat_id = int(k)
        except (TypeError, ValueError):
            chat_id = None
        if chat_id is None or str(chat_id) != k or not isinstance(v, dict):
            aside[k] = v
            continue
        try:
            _heal_user(v)
            tidy_name(v)
        except Exception:  # noqa: BLE001 -- one odd record must not stop the rest
            logger.exception("A saved record could not be read; kept aside")
            aside[k] = v
            continue
        loaded[chat_id] = v
    seen = []
    try:
        with open(STATE_FILE + META_SUFFIX, "r", encoding="utf-8") as f:
            meta = json.load(f)
        seen = [i for i in (meta.get("updates") or []) if isinstance(i, int)][-SEEN_UPDATES_MAX:]
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001 -- only costs the resend memory
        logger.error("Failed to load %s: %s", STATE_FILE + META_SUFFIX, type(exc).__name__)
    with _req_lock, _lock:
        box = data.get(_OUTBOX_KEY)
        _group_pending[:] = [i for i in box if isinstance(i, dict)] if isinstance(box, list) else []
        if box is not None and not isinstance(box, list):
            aside[_OUTBOX_KEY] = box
        users = loaded
        _state_aside.clear()
        _state_aside.update(aside)
        _state_frozen = frozen
        _seen_updates[:] = seen
        _seen_update_set.clear()
        _seen_update_set.update(seen)
        _meta_written = None
    rebuild_ref_index()
    _repair_after_load()
    if aside:
        logger.warning("%d entr(ies) in %s are not volunteers; kept aside and saved back untouched", len(aside), STATE_FILE)
    if raw is not None or users:
        logger.info("Loaded %d saved user(s) from %s", len(users), STATE_FILE)


def _write_state() -> bool:
    """One full snapshot to disk. Caller holds _save_mutex. Never raises."""
    global _save_slow, _meta_written
    target = STATE_FILE + RECOVERY_SUFFIX if _state_frozen else STATE_FILE
    try:
        _prune_if_due()
        snapshot = None
        for attempt in range(3):
            try:
                # _req_lock too: flow results can arrive on another thread.
                with _req_lock, _lock:
                    data = {str(k): v for k, v in users.items()}
                    for k, v in _state_aside.items():
                        data.setdefault(k, v)
                    if _group_pending:
                        # Notes that could not be delivered yet. A reserved key of the
                        # FILE only: it is never put into `users`.
                        data[_OUTBOX_KEY] = list(_group_pending)
                    if any(_coord.values()):
                        data[_COORD_KEY] = _coord  # r5 group (a reserved key of the FILE, like the queue)
                    snapshot = json.dumps(data)
                    meta = json.dumps({"updates": list(_seen_updates)})
                break
            except RuntimeError:  # a record changed while it was being copied
                if attempt == 2:
                    raise
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        _atomic_write(target, snapshot)
        _save_slow = len(snapshot) > SAVE_BG_BYTES
        if meta != _meta_written:
            # Kept out of users.json on purpose: older builds refuse a file
            # with keys that are not chat ids (a rollback would start empty).
            _atomic_write(STATE_FILE + META_SUFFIX, meta)
            _meta_written = meta
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to save state to %s: %s", target, exc)
        return False


def _save_drain(block: bool) -> bool:
    global _save_dirty
    ok = True
    while True:
        if not _save_mutex.acquire(blocking=block):
            return ok  # a write is in flight; it writes once more for this request
        try:
            while True:
                with _save_flag:
                    if not _save_dirty:
                        break
                    _save_dirty = False
                ok = _write_state() and ok
        finally:
            _save_mutex.release()
        with _save_flag:
            if not _save_dirty:
                return ok
        block = False


def _saver_loop() -> None:
    while True:
        _save_wake.wait()
        _save_wake.clear()
        started = time.monotonic()
        _save_drain(True)
        time.sleep(min(2.0, 3 * (time.monotonic() - started)))  # leave room for the handlers


def save_users(sync: bool = True) -> bool:
    """Atomic snapshot of `users` to disk. Never raises -- a save failure
    should not take the bot down mid-conversation.

    sync=True (default): when this returns True the state as of the call is
    on disk (fsynced). Use it before sending anything that depends on it.
    sync=False (after every update): never two writers at once; if a write is
    in flight this request is folded into ONE more write after it. When the
    file has grown so big that a write is slow, these writes move to a
    background thread so a volunteer never waits for the disk."""
    global _save_dirty, _saver_started
    with _save_flag:
        _save_dirty = True
    if not sync and _save_slow:
        with _save_flag:
            start, _saver_started = not _saver_started, True
        if start:
            threading.Thread(target=_saver_loop, daemon=True, name="state-writer").start()
        _save_wake.set()
        return True
    return _save_drain(block=sync)


def flush_state() -> None:
    """SIGTERM / interpreter exit: whatever is in memory goes to disk."""
    save_users(sync=True)


# Reference code -> chat id, for matching flow results back to a volunteer.
# Not saved separately: rebuilt from each user's "requests" list on load, so
# the state file keeps its existing shape ({chat_id: user}).
_ref_index: dict = {}
# Notes for the coordinators' group (or a swap partner) that could not be
# delivered: kept, saved with the state file, and sent again later.
_OUTBOX_KEY = "_outbox"
_group_pending: list = []
OUTBOX_MAX = 300  # (was 50 while only swap notices waited here; since the open items a refused result waits here too)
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
    u.pop("_calm", None)
    u.pop("_td", None)  # r3 vol: a typed date that was still being asked back
    for key in ("_hist", "_kept", "_nh"):
        u.pop(key, None)  # (⬅️ Back: the questions answered so far)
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
    """'yes', 'ok', 'y', 'yes that's me', 'correct', 'ha', 'haan' ...; and the
    Gujarati Yes words of lang_gu.py, those only as the whole message."""
    said = i18n.yes_no(text)
    if said:
        return said == "yes"
    words = _plain_words(text)
    return bool(words) and (" ".join(words) in _YES_WHOLE or words[0] in _YES_FIRST)


def typed_no(text) -> bool:
    said = i18n.yes_no(text)
    if said:
        return said == "no"
    words = _plain_words(text)
    return bool(words) and (" ".join(words) in _NO_WHOLE or words[0] in _NO_FIRST)


def _other_script(text) -> bool:
    """Gujarati switched on: the name holds letters that are not English
    (Latin) letters. The schedule is matched on the name in English letters,
    and the name questions say so; a name in Gujarati script would be saved
    and sent to the form, and never found on the schedule."""
    if not GUJARATI_ENABLED:
        return False
    import unicodedata
    return any(ch.isalpha() and "LATIN" not in unicodedata.name(ch, "") for ch in str(text or ""))


def _name_trouble(text) -> str:
    """'' when the typed text could be a name; 'long', 'script' (not in
    English letters; only when Gujarati is switched on) or 'bad' when not."""
    raw = str(text or "").strip()
    if not raw or raw.startswith("/") or any(ch.isdigit() for ch in i18n.gu_digits(raw)):
        return "bad"
    cleaned = _clean_name(raw)
    if not cleaned:
        return "bad"
    if len(cleaned) > NAME_MAX:
        return "long"
    if _other_script(cleaned) and not i18n.yes_no(raw):
        return "script"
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


NAME_TOO_LONG = N("That looks too long. Please type just your first and last name.")
# (final review) a name typed in Gujarati script: asked again, with the reason
NAME_LATIN = N("Sorry, I can only take your name in English letters (A to Z).")
_NAME_NOTES = {"long": NAME_TOO_LONG, "script": NAME_LATIN}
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
    """Inline buttons for a sign-up question: ⬅️ Back when a question came
    before it; a profile change adds Cancel (in the same row)."""
    rows = list(rows)
    _name_mark(u)
    nav = [_back_btn(u)] if _back_to(u) else []
    if "_np" in u:
        nav.append((T("❌ Cancel"), "profile:cancel"))
    if nav:
        rows += [[b] for b in nav] if SIMPLE else [nav]  # (simple: ❌ never beside another button)
    return kb(rows) if rows else None


def _with_note(note: str, text: str) -> str:
    return f"{note}\n{text}" if note else text


def ask_full_name(chat_id, u: dict, note: str = "") -> None:
    u["step"] = "full_name"
    if SIMPLE:
        send_message(chat_id, _with_note(note, T("Type your <b>full name</b>, like: <i>Himani Patel</i>")), _signup_kb(u, []))
        return
    send_message(chat_id, _with_note(note, T("Please type your <b>full name</b> (first and last) in one message.\n"
                                             "Example: <i>Himani Patel</i>") + _name_hint()), _signup_kb(u, []))


def ask_last_name_typed(chat_id, u: dict, first: str, note: str = "") -> None:
    """Re-ask only the last name (what they typed was not one)."""
    u["_guess_first"] = first
    if u.get("step") != "last_name_only":
        u["step"] = "last_name_typed"
    send_message(chat_id, _with_note(note, T("Please type just your <b>last name</b>.\nExample: <i>Patel</i>") + _name_hint()),
                 _signup_kb(u, [[(T("Let me type my full name"), "name:no")]]))


def ask_name_check(chat_id, u: dict, first: str, last: str, note: str = "") -> None:
    """Show the name back before saving it, with a one-tap way to redo it."""
    u["_guess_first"], u["_guess_last"] = first, last
    u["step"] = "name_check"
    send_message(
        chat_id,
        _with_note(note, T("First name: <b>{first}</b>\nLast name: <b>{last}</b>\n\nIs that right?",
                           first=html.escape(first, quote=False), last=html.escape(last, quote=False))),
        _signup_kb(u, [[(T("✅ Yes"), "name:yes")], [(T("✏️ No, type it again"), "name:no")]]),
    )


# Words that make two typed words something else than a name ("sick today", "thank you", "I'm Himani").
_NOT_IN_NAMES = set("""i im am my me name names is the a to not can cant come coming sick today tomorrow hello hi hey thanks thank you your good
    morning afternoon evening night day help what who how why when where please sorry ok okay yes no swap shift absent absence change
    phone number menu back bhaiyo bheno bhai ben side first last full type test and or""".split())


def _name_typed(chat_id, u: dict, first: str, last: str, typed: str, from_user=None) -> None:
    """The name is complete. v4.4 simple: exactly two words, both typed by them, are the first and the last name: saved, no
    "Is that right?" (the next screen says the name, and My details changes it). Everything else is shown back first."""
    words = _clean_name(typed).casefold().split()
    if not (SIMPLE and len(words) == 2 and all(re.fullmatch(r"[a-z][a-z.'\u2019-]+", w) for w in words) and sorted(words) == sorted(f"{first} {last}".casefold().split())
            and not {re.sub(r"[^a-z]", "", w) for w in words} & _NOT_IN_NAMES):
        ask_name_check(chat_id, u, first, last)
        return
    u["_guess_first"], u["_guess_last"] = first, last
    u["step"] = "name_check"
    handle_callback(chat_id, u, "name:yes", from_user)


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
        T("One quick thing first -- we only have your first name "
          "(<b>{first}</b>) on file. What's your <b>last name</b>?", first=u.get('first_name', '')) + _name_hint(),
    )


# --------------------------------------------------------------------------
# Telegram API helpers
# --------------------------------------------------------------------------


# Speed (Dec 26): every call used to open its own secure connection to Telegram (several round trips before the first
# byte), two to four times per tap. Connections are now kept open and used again.
_tg_pool: list = []  # [(connection, when it was last used)], newest last
_tg_pool_lock = threading.Lock()
TG_IDLE_SECONDS = 25  # an idle connection older than this may have been closed at the other end: a new one is opened
TG_POOL_MAX = 12


def _tg_connect(timeout):
    host = urllib.parse.urlsplit(API)
    kind = http.client.HTTPSConnection if host.scheme == "https" else http.client.HTTPConnection
    return kind(host.hostname, host.port, timeout=timeout)


def _tg_take():
    """An open connection, or None."""
    now, old, found = time.monotonic(), [], None
    with _tg_pool_lock:
        while _tg_pool and found is None:
            conn, used = _tg_pool.pop()
            if now - used < TG_IDLE_SECONDS:
                found = conn
            else:
                old.append(conn)
    for conn in old:
        conn.close()
    return found


def _tg_post(method: str, body: bytes, timeout, again: bool = False) -> tuple:
    """(HTTP status, answer). A kept connection that turns out to be closed is replaced by a new one, once."""
    path = urllib.parse.urlsplit(API).path + "/" + method
    conn = _tg_take()
    for kept in ((True, False) if conn is not None else (False,)):
        if not kept:
            conn = _tg_connect(timeout)
        try:
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            conn.request("POST", path, body, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
        except (http.client.RemoteDisconnected, http.client.CannotSendRequest, ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                ssl.SSLEOFError, ssl.SSLZeroReturnError):
            conn.close()
            if kept:
                continue  # closed while it was idle: the request was not taken
            if method != "sendMessage" and not again:
                return _tg_post(method, body, timeout, again=True)  # a blip (Dec 26, 8:05: "Connection reset by peer"); doing these twice does no harm
            raise
        except Exception:
            conn.close()
            raise
        if resp.will_close:
            conn.close()
        else:
            with _tg_pool_lock:
                full = len(_tg_pool) >= TG_POOL_MAX
                if not full:
                    _tg_pool.append((conn, time.monotonic()))
            if full:
                conn.close()
        return resp.status, data
    raise OSError("no connection")


# A message's buttons are exactly as wide as its text, so under a short question ("What do you need?") they were small
# targets for a thumb. A short text gets blanks at its end: the buttons are then nearly as wide as the phone.
WIDE_ENOUGH = 30  # letters
_BLANK, _BLANK_END = "\u2002", "\u2800"  # the second one is not a space for Telegram, which cuts spaces at the end


def _widen(method: str, payload: dict) -> dict:
    markup, text, chat = payload.get("reply_markup"), payload.get("text"), payload.get("chat_id")
    if not (SIMPLE and method in ("sendMessage", "editMessageText") and isinstance(text, str) and isinstance(chat, int) and chat > 0
            and isinstance(markup, dict) and markup.get("inline_keyboard")):
        return payload
    text = text.rstrip(_BLANK + _BLANK_END)
    lines = [html.unescape(re.sub(r"<[^>]+>", "", ln)) for ln in text.split("\n")]
    if max(map(len, lines)) >= WIDE_ENOUGH:
        return payload
    return dict(payload, text=text + _BLANK * (WIDE_ENOUGH - len(lines[-1])) + _BLANK_END)


def call(method: str, payload: dict, timeout: int = 15) -> dict:
    payload = _widen(method, payload)
    try:
        status, body = _tg_post(method, json.dumps(payload).encode(), timeout)
        if 200 <= status < 300:
            return json.loads(body.decode())
        # (a quick double tap, or a message that has nothing to take away: nothing went wrong, nobody is told)
        quiet = status == 400 and any(w in body for w in (b"not modified", b"can't be edited", b"to edit not found", b"to delete not found"))
        logger.log(logging.INFO if quiet else logging.ERROR, "%s failed: HTTP %s %s", method, status, body[:400])
        try:
            parsed = json.loads(body.decode())
            if isinstance(parsed, dict) and parsed.get("ok") is False:
                return parsed
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        # (getMe is only the look every few minutes whether Telegram answers: away for longer than 5 minutes has an alert of its own)
        logger.log(logging.WARNING if method == "getMe" else logging.ERROR, "%s failed: %s", method, exc)
    return {}


WEBHOOK_UPDATES = ["message", "callback_query", "my_chat_member"]  # every update type this build handles
WEBHOOK_MAX_CONNECTIONS = 10
WEBHOOK_SET_TRIES = 6


def _webhook_wanted() -> str:
    return f"https://{PUBLIC_DOMAIN}{URL_PATH}" if (BOT_TOKEN and PUBLIC_DOMAIN) else ""


def set_webhook() -> bool:
    """One setWebhook call with everything this build needs. Pending updates
    are never dropped (drop_pending_updates is not sent)."""
    wanted = _webhook_wanted()
    if not wanted:
        return False
    result = call(
        "setWebhook",
        {
            "url": wanted,
            "secret_token": SECRET_TOKEN,
            "allowed_updates": list(WEBHOOK_UPDATES),
            "max_connections": WEBHOOK_MAX_CONNECTIONS,
            "drop_pending_updates": False,
        },
    )
    ok = bool(isinstance(result, dict) and result.get("ok"))
    logger.info("setWebhook -> %s", ok)
    return ok


def ensure_webhook() -> None:
    """r5 ops (O10, a#12): the webhook is registered on EVERY start, not only
    when the address differs -- allowed_updates and max_connections of an
    older build would otherwise stay for ever -- and tried again when
    Telegram cannot be reached. webhook_check() looks at it every hour."""
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is not set.")
        return
    if not PUBLIC_DOMAIN:
        logger.error("No public domain -- generate one in Railway, then redeploy.")
        globals().get("alert_owner", lambda *a, **k: None)(
            "webhook-no-domain", "The bot has no public address (PUBLIC_DOMAIN / RAILWAY_PUBLIC_DOMAIN is empty), "
            "so Telegram cannot deliver anything to it. Generate a domain in Railway and redeploy.")
        return
    try:
        info = call("getWebhookInfo", {}).get("result") or {}
        _ops_note_webhook_before(info)
    except Exception:  # noqa: BLE001 -- only information; the registration below is what matters
        logger.exception("Reading the webhook before registering it failed")
    for attempt in range(WEBHOOK_SET_TRIES):
        if set_webhook():
            return
        if _ops_stop.wait(min(5 * 2 ** attempt, 60)):
            return
    logger.error("setWebhook failed %d times; it is tried again by the hourly check", WEBHOOK_SET_TRIES)


_CMD_MENU = N("Menu")
_CMD_START = N("Start / show the menu")
_CMD_LANG = N("Language / ભાષા")
_CMD_TODO = N("What is waiting for a coordinator")


def ensure_commands() -> int:
    """r5 vol (reality a #7): the "/" list in the app shows exactly the
    commands this build answers -- private chats: /start, /menu (and
    /language when Gujarati is on), with Gujarati descriptions for phones set
    to Gujarati; groups: /todo. setMyCommands replaces the list, so calling
    it at every start is idempotent. Returns how many calls Telegram accepted."""
    if not BOT_TOKEN:
        return 0
    done = 0
    for lang in ("en", "gu") if GUJARATI_ENABLED else ("en",):
        with use_lang(lang):
            cmds = [{"command": "start", "description": T_dyn(_CMD_START)}, {"command": "menu", "description": T_dyn(_CMD_MENU)}]
            if GUJARATI_ENABLED:
                cmds.append({"command": "language", "description": T_dyn(_CMD_LANG)})
        payload = {"commands": cmds, "scope": {"type": "all_private_chats"}}
        if lang != "en":
            payload["language_code"] = lang
        done += 1 if call("setMyCommands", payload).get("ok") else 0
    if SWAP_ENABLED:
        with use_lang("en"):
            done += 1 if call("setMyCommands", {"commands": [{"command": "todo", "description": T_dyn(_CMD_TODO)}],
                                                "scope": {"type": "all_group_chats"}}).get("ok") else 0
    logger.info("setMyCommands: %d call(s) accepted", done)
    return done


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


# In the middle of a swap there is only ⬅️ Back: a thumb that hits 🏠 Menu next to it would lose every step (Dec 26).
# Back ends at the first question, which has 🏠 Menu; typing "menu" works everywhere.
_SWAP_BACK = {"swgive:back", "swwant:back", "swwant:backday", "swhow:back", "swok:back", "swwho:back"}


def _lang_row(chat_id, markup):
    """Every message with buttons in a volunteer's chat ends with a 🏠 Menu
    row, so no question is a dead end: a message without one gets [🏠 Menu]
    as its last row (not during sign-up, where there is no menu yet; not the
    menu itself and My details, which are the way back already).
    Gujarati switched on: the 🌐 button sits right of the 🏠 Menu button
    ([🏠 Menu] [🌐 …]; during sign-up the 🌐 button alone). The menu, My
    details and /language carry their own. The button names the OTHER
    language of whoever reads this chat. Never in a group."""
    if not (_is_chat_id(chat_id) and chat_id > 0) or not isinstance(markup, dict):
        return markup
    rows = markup.get("inline_keyboard")
    if not rows:
        return markup
    datas = {str(b.get("callback_data") or "") for row in rows for b in row if isinstance(b, dict)}
    if any(d.startswith("lang:") for d in datas) or (not GUJARATI_ENABLED and datas & _OWN_WAY_BACK):
        return markup
    mine = lang_for(chat_id)
    button = None
    if SIMPLE and (datas & _OWN_WAY_BACK or datas & _SWAP_BACK):
        return markup
    if GUJARATI_ENABLED and not (SIMPLE and _signed_up(users.get(chat_id) or {})):  # (simple: 🌐 is on the menu and at sign-up)
        other = "gu" if mine == "en" else "en"
        button = {"text": "🌐 " + i18n.LANG_NAMES[other], "callback_data": f"lang:{other}"}
    out = [list(row) for row in rows]
    for i in range(len(out) - 1, -1, -1):
        row = out[i]
        if SIMPLE and button is None and any(b.get("callback_data") in _MENU_TAPS for b in row if isinstance(b, dict)):
            return markup  # ([⬅️ Back] [🏠 Menu])
        back = len(row) == 2 and str(row[0].get("callback_data") or "").startswith("goback:")
        b = row[-1] if (len(row) == 1 or back) and isinstance(row[-1], dict) else {}
        if b.get("callback_data") in _MENU_TAPS and "🏠" in str(b.get("text") or ""):
            if button is None:
                return markup
            # (three buttons in one row are cut on a narrow phone: [⬅️ Back] goes above [🏠 Menu] [🌐 …])
            out[i:i + 1] = ([[row[0]]] if back else []) + [[b, button]]
            return dict(markup, inline_keyboard=out)
    u = users.get(chat_id) or {}
    if has_profile(u) and not needs_last_name(u) and "_np" not in u and u.get("step") not in SIGNUP_STEPS:
        with use_lang(mine):
            out.append([{"text": T("🏠 Menu"), "callback_data": "latest:menu:"}] + ([button] if button else []))
    elif button is not None:
        out.append([button])
    else:
        return markup
    return dict(markup, inline_keyboard=out)


def _signed_up(u: dict) -> bool:
    return has_profile(u) and not needs_last_name(u) and "_np" not in u and u.get("step") not in SIGNUP_STEPS


# (GUJARATI_ENABLED off) the menu itself and My details: they carry the 🌐 button when it is on
_OWN_WAY_BACK = {"entry:sick", "profile:reset"}


def _name_hint() -> str:
    """Second line of every name question once Gujarati is switched on (the
    schedule is matched on the name in English letters)."""
    if SIMPLE and GUJARATI_ENABLED:
        return "\n" + T("Please type it in English letters.")
    return "\n" + T("Please type it in English letters, as on the schedule.") if GUJARATI_ENABLED else ""


def _send_now(chat_id, text, reply_markup=None, retry=False) -> dict:
    """sendMessage, once, now. Returns Telegram's answer ({} when it could
    not be reached at all)."""
    if getattr(_out, "mute", None) == chat_id:
        _next_lead.pop(chat_id, None)  # (its line goes with the muted message, never on top of the next one)
        return {"ok": True, "result": {}}  # (_hold_do: they were told already)
    lead = _next_lead.pop(chat_id, "")
    if lead:
        text = lead + text
    reply_markup = _who_kb_gone(chat_id, reply_markup)  # swap direct: the "Choose from my contacts" key is taken away
    reply_markup = _lang_row(chat_id, reply_markup)
    payload = {"chat_id": chat_id, "text": _tag(text), "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    result = _tap_edit(chat_id, text, reply_markup)  # v4 simple: the tapped message becomes the answer
    if result is not None:
        _out_note(chat_id, result)
        _note_sent(chat_id, result, reply_markup, text)
        return result
    result = _gcall("sendMessage", payload)  # r5 group: a group that was upgraded is followed
    if retry:
        result = _send_retry(payload, result)  # r5 vol: an interactive reply gets ONE more try
    if isinstance(result, dict) and result.get("ok") and isinstance(reply_markup, dict) and ("keyboard" in reply_markup or "remove_keyboard" in reply_markup):
        u = users.get(chat_id)
        if isinstance(u, dict) and u.get("step") != "swap_who":
            u.pop("_rk", None)  # only now: a message Telegram refused took no key away
    _out_note(chat_id, result)
    _note_sent(chat_id, result, reply_markup, text)  # r3 vol: which message is the newest question
    return result if isinstance(result, dict) else {}


# r5 vol (reality a #4): a tap makes 3-4 calls to one chat within a second, and Telegram answers a burst
# with 429 + retry_after; a network hiccup gives no answer at all. An interactive reply used to be sent
# once: the tapped message already read "You chose: X", the state had advanced, and no next question
# came. Now: ONE more try (after retry_after, at most SEND_RETRY_MAX seconds; after a short pause for a
# network error or a 5xx), and the old buttons are only taken away once the next screen is out.
SEND_RETRY_MAX = 5.0
SEND_RETRY_PAUSE = 1.0


def _pause(seconds: float) -> None:
    """Wait before the second try. Without a bot token nothing real is sent (tests): no waiting."""
    if BOT_TOKEN:
        time.sleep(max(0.0, min(float(seconds), max(float(SEND_RETRY_MAX), float(POST_WAIT_MAX)))))


_out = threading.local()


def _send_retry(payload: dict, result) -> dict:
    why = _refusal(result)
    if why is None or why.get("final") or why.get("blocked"):
        return result
    code = result.get("error_code") if isinstance(result, dict) else None
    if isinstance(result, dict) and result and not isinstance(code, int):
        return result  # (ok false without an error code: not something Telegram sends)
    wait = min(max(float(why.get("delay") or 0), 0.0), SEND_RETRY_MAX) if code == 429 else SEND_RETRY_PAUSE
    try:
        if wait > 0:
            _pause(wait)
        again = _gcall("sendMessage", payload)
    except Exception:  # noqa: BLE001
        logger.exception("The second try of a reply failed")
        return result
    logger.warning("A reply was refused (HTTP %s); tried once more: %s", code, "sent" if isinstance(again, dict) and again.get("ok") else "refused again")
    return again if isinstance(again, dict) else {}


def _out_note(chat_id, result) -> None:
    """While a tap is being handled: did a message to that chat go out?"""
    box = getattr(_out, "box", None)
    if isinstance(box, dict) and box.get("chat") == chat_id:
        box["ok" if isinstance(result, dict) and result.get("ok") else "bad"] += 1


def _out_edit(chat_id, message_id) -> None:
    box = getattr(_out, "box", None)
    if isinstance(box, dict) and box.get("chat") == chat_id:
        box["edited"].add(message_id)


def _tap_begin(chat_id, message_id=None) -> None:
    _out.box = {"chat": chat_id, "ok": 0, "bad": 0, "edited": set()}
    u = users.get(chat_id) or {}
    news = KEEP_MESSAGES and any(e[0] == message_id and e[1] != "me" and e[1] != "idle" and not e[2] for e in u.get("_chat") or [])
    if SIMPLE and message_id and u.get("_last_mid") == message_id and not news:  # (news they were sent stays: the answer goes under it)
        _out.box["mid"] = _out.box["was"] = message_id  # the newest message in the chat: it can become the answer


# ---- v4 simple: one message that changes as they tap ----------------------------
_edited_at: dict = {}  # (chat, message) -> when it was last changed under the finger


def _only_menu(markup) -> bool:
    """No buttons, or nothing but the way back to the menu."""
    rows = (markup or {}).get("inline_keyboard") or []
    return all(str(b.get("callback_data") or "") in _MENU_TAPS for row in rows for b in row)


def _tap_edit(chat_id, text, markup) -> "dict | None":
    """While a tap on the NEWEST message of a chat is handled, the answer replaces that message instead of being
    sent under it. Returns Telegram's answer in the shape of a sendMessage, or None: send it as a new message."""
    box = getattr(_out, "box", None)
    if not isinstance(box, dict) or box.get("chat") != chat_id or not box.get("mid"):
        return None
    mid = box["mid"]
    if box.get("shown") is None and (users.get(chat_id) or {}).get("_last_mid") != mid:
        box["mid"] = None  # something came in below it meanwhile (a form's result): the answer goes under that
        return None
    if isinstance(markup, dict) and ("keyboard" in markup or "remove_keyboard" in markup):
        box["mid"] = None  # Telegram cannot put a keyboard on a message that is already there
        return None
    if box.get("shown") is not None:
        if not _only_menu(box.get("kb")):
            box["mid"] = None  # two real screens in one answer: the second one goes under the first
            return None
        text = box["shown"] + "\n\n" + text  # one sentence, then the question: one message
    result = call("editMessageText", {"chat_id": chat_id, "message_id": mid, "text": _tag(text), "parse_mode": "HTML",
                                      "reply_markup": markup or {"inline_keyboard": []}})
    if not (isinstance(result, dict) and (result.get("ok") or "not modified" in str(result.get("description") or ""))):
        box["mid"] = None
        return None
    box["shown"], box["kb"] = text, markup
    box["edited"].add(mid)
    _changed_under(chat_id, mid)
    _forget_shown(chat_id, mid)
    return {"ok": True, "result": {"message_id": mid}}


def _changed_under(chat_id, mid, guard: bool = True) -> None:
    """The buttons under this message are new ones: the same button may be tapped again at once (Menu, then the
    same choice), but not within the blink of an eye."""
    now = time.monotonic()
    with _tap_lock:
        for key in [k for k in _recent_taps if k[0] == chat_id and k[1] == mid]:
            del _recent_taps[key]
        for key in [k for k, at in _edited_at.items() if now - at > 5]:
            del _edited_at[key]
        if guard:
            _edited_at[(chat_id, mid)] = now


def _too_quick(chat_id, mid, data="") -> bool:
    at = _edited_at.get((chat_id, mid))
    wait = EDIT_GUARD_SECONDS * (2.5 if str(data).startswith(_ACTS_AT_ONCE) and not str(data).startswith("swstop:keep") and not _nf_again(chat_id, data) else 1)
    return SIMPLE and at is not None and time.monotonic() - at < wait


def _forget_shown(chat_id, mid) -> None:
    """This message no longer shows a form button: nothing may take 'its' buttons away later."""
    with _req_lock:
        fm = (users.get(chat_id) or {}).get("_fm")
        if fm:
            fm[:] = [e for e in fm if e[0] != mid]
        for r in (users.get(chat_id) or {}).get("requests") or []:
            if r.get("_msg") == mid:
                r.pop("_msg", None)
            if mid in (r.get("_asks") or []):
                r["_asks"].remove(mid)
        for x in list(users.values()):
            for rec in (x.get("approvals") or {}).values():
                if isinstance(rec, dict) and rec.get("form_msgs"):
                    rec["form_msgs"] = [m for m in rec["form_msgs"] if list(m) != [chat_id, mid]]
        tags = (users.get(chat_id) or {}).get("_tags") or {}
        for key in [k for k, m in tags.items() if m == mid]:
            del tags[key]


def _form_over(u: dict, ref) -> bool:
    """The form behind a button is no longer wanted: its result came in, it was dropped, or its swap is off."""
    reqs = u.get("requests") or []
    at = next((i for i, x in enumerate(reqs) if x.get("ref") == ref), None)
    if at is None:
        return True
    r = reqs[at]
    if r.get("status") not in ("opened", "sent") or r.get("rid") or r.get("gone") or r.get("swap_off") or r.get("superseded"):
        return True
    if _bot_sends(r):
        return True  # an approved swap: its form is the bot's to send, whatever an older message says
    # (a newer form of the same swap came in: a matched request always moves to the end of the list)
    return bool(r.get("swap_aid")) and any(x.get("swap_aid") == r["swap_aid"] and x.get("kind") == "absence" and x.get("rid")
                                           and x.get("status") in ("sent", "applied", "pending", "review") for x in reqs[at + 1:])


_FORM_TAPS = ("fc:", "unsent:", "swstop:swcancel:", "goback:")  # the buttons that go with a form button


def _note_forms(chat_id, u: dict, mid, rows) -> None:
    """v4 simple: which messages show the form button of which request, and the buttons under them that have nothing
    to do with a form ("_fm": [[message, [ref, ...], rows], ...])."""
    urls = [b["url"] for row in rows or [] for b in row if isinstance(b, dict) and b.get("url")]
    refs = [r["ref"] for r in u.get("requests") or [] if urls and not _form_over(u, r.get("ref")) and _form_url_of(u, r) in urls]
    rest = [row for row in rows or [] if not any(b.get("url") or str(b.get("callback_data") or "").startswith(_FORM_TAPS) for b in row)]
    with _req_lock:
        fm = [e for e in u.get("_fm") or [] if e[0] != mid] + ([[mid, refs, rest]] if refs else [])
        if fm or "_fm" in u:
            u["_fm"] = fm[-20:]


def _sweep_forms(chat_id, u: dict, coming: bool = False) -> None:
    """v4 simple: a form button of a form that is over goes: pressed again it would report the same thing twice.
    A menu or a list keeps its other buttons; a message that was only about the form ("Did you press Submit?") goes
    as a whole, unless it is the newest one and no other message is on its way (coming)."""
    with _req_lock:
        over = [e for e in u.get("_fm") or [] if any(_form_over(u, ref) for ref in e[1])]
        if not over:
            return
        u["_fm"] = [e for e in u["_fm"] if e not in over]
    for mid, _refs, rest in over:
        only_form = _only_menu({"inline_keyboard": rest})
        # (the menu or My absences: it says "Not finished: ..." above the message that says "Got it")
        plain_menu = coming and all(str(b.get("callback_data") or "").startswith(("entry:", "mine:", "lang:", "profile:", "latest:menu")) for row in rest for b in row)
        if (only_form or plain_menu) and (coming or mid != u.get("_last_mid")) and _delete_message(chat_id, mid):
            continue
        with use_lang(lang_for(chat_id)):
            edit_markup(chat_id, mid, _menu_kb() if only_form else {"inline_keyboard": rest})


def _claims(r: dict) -> bool:
    """They said "I pressed Submit" less than half an hour ago: the result may still come. (Later it did not: the bot sends it.)"""
    at = _when((r.get("fc") or {}).get("claimed"))
    return at is not None and _utcnow() - at < datetime.timedelta(minutes=30)


def _bot_sends(r: dict) -> bool:
    """The form of this request is sent by the bot (an approved swap), and nobody said they had sent it themselves."""
    if (not SIMPLE or not SWAP_AUTO or not r.get("swap_aid") or r.get("kind") != "absence" or r.get("status") != "opened" or r.get("rid")
            or r.get("swap_off") or _claims(r)):
        return False
    with _req_lock:
        hit = _swap_appr(r)
        return hit is not None and hit[2].get("status") == "approved" and bool(hit[2].get("group"))


def _old_finish(chat_id, u: dict) -> None:
    """Screens from before the bot sent the forms itself: "✅ Finish" opened the Microsoft form. The newest one is changed where
    it stands (no new message, no sound): its Finish only tells the bot to go ahead. The others lose the button (_sweep_forms)."""
    for r in _approved_unsent(u):
        if r.get("auto") or r.get("_conv") or not _bot_sends(r):
            continue
        with _req_lock:
            r["_conv"] = True
            appr = _swap_appr(r)[2]
            tag = _sw_tag(r["swap_aid"], appr)
            mids = [e[0] for e in u.get("_fm") or [] if r["ref"] in e[1]] + [m[1] for m in appr.get("form_msgs") or [] if m[0] == chat_id]
            mids += [r.get("_msg"), (u.get("_tags") or {}).get(tag), (u.get("_tags") or {}).get(f"fc:{r['ref']}")] + list(r.get("_asks") or [])
            mids = [m for m in mids if isinstance(m, int) and not isinstance(m, bool)]
        if not mids:
            continue
        mid = max(mids)
        with use_lang(lang_for(chat_id)):
            edit_message(chat_id, mid, T_dyn(LEAD_SIMPLE) + "\n" + T("🔴 You give up: {shift}", shift=_esc(_rec_when(r))) + "\n"
                         + T("🟢 You take: {shift}", shift=_esc(_take_words(r.get("swap_take"), r.get("swap") or "", r))) + "\n\n"
                         + T("👉 Tap <b>✅ Finish</b>."),
                         kb([[(T_dyn(_FINISH), f"swstop:swgo:{r['swap_aid']}")], [(T_dyn(SWAP_CANCEL), f"swstop:swcancel:{r['swap_aid']}")], [_menu_btn()]]))
        with _req_lock:
            u["_fm"] = [e for e in u.get("_fm") or [] if e[0] != mid]
            appr["form_msgs"] = [m for m in appr.get("form_msgs") or [] if not (m[0] == chat_id and m[1] == mid)]
            r["_asks"] = [m for m in r.get("_asks") or [] if m != mid]
        _tag_screen(chat_id, tag, mid)


def _sweep_all_forms() -> None:
    if not SIMPLE:
        return
    for chat_id, u in list(users.items()):
        if isinstance(u, dict) and SWAP_AUTO and u.get("requests"):
            try:
                _old_finish(chat_id, u)
            except Exception:  # noqa: BLE001
                logger.exception("an old Finish button could not be changed")
        if isinstance(u, dict) and u.get("_fm"):
            try:
                _sweep_forms(chat_id, u)
            except Exception:  # noqa: BLE001 -- tidying never stops the bot
                logger.exception("could not take old form buttons away")


_gone = collections.deque(maxlen=200)  # messages just taken away: a tap on one must not try to change it


# Owner, Dec 26, 11:19: "it's weird when stuff disappears". Nothing the volunteer or the group has seen is deleted any more:
# an older message stays where it is and only loses its buttons. KEEP_MESSAGES=0 in Railway: deleted, as in v4.4.
KEEP_MESSAGES = os.environ.get("KEEP_MESSAGES", "1").strip() not in ("0", "false", "no", "off")


_POINTS = ("👉",)


def _without_hint(text: str, done: bool) -> str:
    """What stays of an older screen: no "👉 Tap ..." for a button that is gone; done (its form came back): no question either."""
    lines = text.split("\n")
    if done and lines and any(lines[0].endswith(q) for q in (i18n.GU.get("<b>Is this right?</b>") or "?!", "<b>Is this right?</b>")):
        lines = lines[1:]
    lines = [x for x in lines if not x.startswith(_POINTS)]
    return "\n".join(lines).strip()


def _delete_message(chat_id, mid, done: bool = False) -> bool:
    """An older message is over. True: nothing on it can be tapped any more."""
    if not mid:
        return False
    try:
        u = users.get(chat_id) or {}
        with _req_lock:
            old = (u.get("_hints") or {}).pop(str(mid), "") if KEEP_MESSAGES else ""
        short = _without_hint(old, done) if old else ""
        if short and short != old:
            result = call("editMessageText", {"chat_id": chat_id, "message_id": mid, "text": _tag(short), "parse_mode": "HTML",
                                              "reply_markup": {"inline_keyboard": []}})
            if isinstance(result, dict) and "not modified" in str(result.get("description") or ""):
                result = {"ok": True}
        elif KEEP_MESSAGES:
            result = call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": mid, "reply_markup": {"inline_keyboard": []}})
            if isinstance(result, dict) and any(w in str(result.get("description") or "") for w in ("not modified", "can't be edited")):
                result = {"ok": True}  # (it had no buttons, or it carried a key under the message box: nothing on it to tap)
        else:
            result = call("deleteMessage", {"chat_id": chat_id, "message_id": mid})
    except Exception:  # noqa: BLE001 -- tidying never stops a message
        logger.exception("could not take a message away")
        return False
    ok = bool(isinstance(result, dict) and result.get("ok"))
    if ok:
        _forget_shown(chat_id, mid)
        _gone.append((chat_id, mid))
        _chat_drop(chat_id, mid)
    return ok


# One message on the screen (owner, Dec 26: "right now it's too many messages"). "_chat" lists what the bot has in this
# chat, oldest first: [message, how it came, the swap question on it]. How it came: "me" = the answer to their own tap
# or text, "idle" = the menu or a list (nothing lost when it goes), "good" = news that came in and only confirms,
# "must" = news they have to read, "seen" / "read" = such news, on the screen while they did something else.
def _chat_drop(chat_id, mid) -> None:
    lst = (users.get(chat_id) or {}).get("_chat")
    if lst:
        lst[:] = [e for e in lst if e[0] != mid]


def _chat_note(chat_id, u: dict, mid, markup, text: str) -> None:
    """A message went out, or was changed under the finger."""
    mine = getattr(_out, "turn", None) == chat_id
    datas = [str(b.get("callback_data") or "") for row in (markup or {}).get("inline_keyboard") or [] for b in row if isinstance(b, dict)]
    asks = next((d.split(":")[-1] for d in datas if d.startswith("trade:yes:")), "")
    with _req_lock:
        hints = u.setdefault("_hints", {})  # (the words of the screens that point at a button: see _without_hint)
        hints.pop(str(mid), None)
        if KEEP_MESSAGES and any(x.startswith(_POINTS) for x in text.split("\n")):
            hints[str(mid)] = text
        for key in list(hints)[:-6]:
            del hints[key]
    if mine:
        _out.fresh = mid
        # (a menu with a sentence on top is no plain menu: that sentence may be the only place that says it)
        plain = getattr(_out, "lead", None) != chat_id
        how = "idle" if plain and any(d == "entry:sick" or d.startswith("mine:") for d in datas) else "me"
    else:
        how = "good" if text.startswith(("✅", "🎉")) else "must"
    was = u.setdefault("_chat", [])
    if not mine:
        how = next((e[1] for e in was if e[0] == mid), how)  # (only put into the other language: a menu stays a menu)
    lst = [e for e in was if e[0] != mid]
    gone = [] if mine or u.get("step") not in (None, "", "entry", "mine") else [e[0] for e in lst if e[1] == "idle"]
    lst.append([mid, how, asks])
    was[:] = lst[-20:]
    for old in gone:  # (news takes the place of an idle menu: it has a 🏠 Menu button itself)
        if not _delete_message(chat_id, old):
            _chat_drop(chat_id, old)


def _turn_begin(chat_id, update: dict):
    """A volunteer tapped or typed something: what was in the chat before it."""
    _out.turn, _out.fresh = chat_id, None
    tapped = ((update.get("callback_query") or {}).get("message") or {}).get("message_id")
    start = str((update.get("message") or {}).get("text") or "").strip().split(" ")[0].split("@")[0].lower() == "/start"
    return tapped, start, [e[0] for e in (users.get(chat_id) or {}).get("_chat") or []]


def _turn_end(chat_id, was) -> None:
    """The answer is out: what was above it goes. News stays until it was surely seen, and another volunteer's
    question until the screen itself offers it."""
    fresh, _out.turn, _out.fresh = getattr(_out, "fresh", None), None, None
    tapped, start, before = was
    u = users.get(chat_id) or {}
    lst = u.get("_chat") or []
    if not fresh or not lst or lst[-1][0] != fresh:
        return
    try:
        idle = lst[-1][1] == "idle"
        open_now = {q[2]: i for i, q in enumerate(_open_questions(chat_id))} if any(e[2] for e in lst) else {}
        for e in list(lst[:-1]):
            mid, how, asks = e[:3]
            if mid not in before or (mid == u.get("_who_mid") and u.get("step") == "swap_who"):
                continue
            if asks in open_now:
                if asks != lst[-1][2] and not (idle and open_now[asks] < 2):  # (the menu offers the first two)
                    continue
            elif how in ("good", "must") and mid != tapped and not (start and mid == before[-1]):
                e[1] = "read" if how == "must" else "seen"
                if how == "must" or not start:
                    continue
            elif how == "read" and not idle and not start:
                continue
            if not _delete_message(chat_id, mid):
                e[1:] = ["me", asks, (e[3] if len(e) > 3 else 0) + 1]
                if e[3] >= 3:  # (tried again with the next taps; older than two days Telegram never does it)
                    _chat_drop(chat_id, mid)
    except Exception:  # noqa: BLE001 -- tidying never stops the bot
        logger.exception("could not tidy a chat")


def _tag_screen(chat_id, tag, mid) -> None:
    """v4 simple: a chat shows ONE message per swap ("sw:<code>") and per open form ("fc:<ref>"): "Sent", "approved",
    a reminder, "done". The newer one is out; the older one, which is no longer true, is taken away."""
    u = users.get(chat_id)
    if not SIMPLE or not tag or not isinstance(u, dict) or isinstance(mid, bool) or not isinstance(mid, int):
        return
    with _req_lock:
        tags = u.setdefault("_tags", {})
        old = tags.pop(tag, None)
        tags[tag] = mid
        for key in list(tags)[:-20]:
            del tags[key]
    if old and old != mid:
        if not _delete_message(chat_id, old):
            _forget_shown(chat_id, old)
            with use_lang(lang_for(chat_id)):
                edit_markup(chat_id, old, _menu_kb())  # (Telegram keeps it: at least nothing old can be tapped)


def _tag_last(chat_id, tag) -> None:
    if getattr(_out, "mute", None) == chat_id:
        return  # (nothing was sent: the newest message is about something else)
    _tag_screen(chat_id, tag, (users.get(chat_id) or {}).get("_last_mid"))


def _sw_tag(aid, rec) -> str:
    return f"sw:{(rec or {}).get('trade') or aid}"


def _drop_form_screen(chat_id, ref, keep=None) -> None:
    """The form of this request came back: its "Is this right?" screen goes, the result takes its place."""
    if not SIMPLE or not ref:
        return
    u = users.get(chat_id) or {}
    mids = []
    with _req_lock:
        rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
        if rec is None:
            return
        if rec.get("_msg"):
            mids.append(rec.pop("_msg"))
        mids += rec.pop("_asks", None) or []  # "Did you press Submit?"
        appr = ((users.get(rec.get("swap_owner")) or {}).get("approvals") or {}).get(rec.get("swap_aid") or "") or {}
        for m in list(appr.get("form_msgs") or []):
            if m[0] == chat_id and isinstance(m[1], int) and m[1] is not True:
                mids.append(m[1])
                appr["form_msgs"].remove(m)
        tags = u.get("_tags") or {}
        for key in (f"fc:{ref}", _sw_tag(rec.get("swap_aid"), appr)):
            if key in tags:
                mids.append(tags.pop(key))
    for mid in dict.fromkeys(m for m in mids if m != keep or keep is None):
        _delete_message(chat_id, mid, done=True)
    _sweep_forms(chat_id, u, coming=True)


def _note_form_screen(chat_id, rec: dict, mid) -> None:
    """v4 simple: this message carries the form button of this request (see _drop_form_screen, _undo_tap)."""
    if not mid:
        return
    with _req_lock:
        hit = _swap_appr(rec) if rec.get("swap_aid") else None
        if hit is None:
            rec["_msg"] = mid
        elif [chat_id, mid] not in [list(m) for m in hit[2].get("form_msgs") or []]:
            hit[2].setdefault("form_msgs", []).append([chat_id, mid])


def _void_form_screens(appr: dict, chats) -> None:
    """v4 simple: the swap is off: its "✅ Finish" messages are no longer kept for it (_sweep_forms takes the buttons
    away; the message that says it was cancelled takes their place)."""
    with _req_lock:
        appr["form_msgs"] = [m for m in appr.get("form_msgs") or [] if m[0] not in chats]


def _tap_end(chat_id, cq: dict) -> None:
    """The tap was handled: NOW the tapped message loses its buttons ("You
    chose: ...") -- unless every message of the answer was refused (then the
    buttons stay, so the volunteer can simply tap again), or the handler
    rewrote the tapped message itself."""
    box, _out.box = getattr(_out, "box", None), None
    if not isinstance(box, dict):
        box = {"ok": 1, "bad": 0, "edited": set()}
    if box["bad"] and not box["ok"]:
        logger.warning("The answer to a tap could not be sent; its buttons are kept so it can be tapped again")
        with _tap_lock:
            for key in [k for k in _recent_taps if k[0] == chat_id]:
                del _recent_taps[key]  # (tapping again at once must work)
        return
    if (cq.get("message") or {}).get("message_id") in box["edited"]:
        if box.get("shown") is not None and not (box.get("kb") or {}).get("inline_keyboard") and _signed_up(users.get(chat_id) or {}):
            with use_lang(lang_for(chat_id)):
                edit_markup(chat_id, box["was"], _menu_kb())  # (one sentence and nothing to tap is a dead end)
        return
    tapped = (cq.get("message") or {}).get("message_id")
    if (chat_id, tapped) in _gone:
        return
    if SIMPLE and not box["ok"]:
        return  # nothing is out yet (it waits in the queue): the buttons stay, never a message with nothing to tap
    if (box.get("was") or (box.get("echo") and box["echo"] == tapped)) and box["ok"] and _delete_message(chat_id, tapped):
        return  # the answer had to be a new message: the tapped question does not stay above it
    if SIMPLE and KEEP_MESSAGES and not str(cq.get("data") or "").startswith(("cal:", "fc:yes:")) and _delete_message(chat_id, tapped):
        return  # (what they were told stays as it was, without its buttons and without "You chose: 🏠 Menu")
    _collapse_tapped(chat_id, cq)


_OK_LINE = N("OK.")


def _who_kb_gone(chat_id, markup):
    """The volunteer has left "Who are you swapping with?" and its keyboard
    key (👥 Choose from my contacts) is still under their chat: it is taken
    away with the next message. A message carries EITHER inline buttons OR a
    keyboard change, so a message without buttons carries the removal itself,
    and a message with buttons is preceded by one short line that does."""
    u = users.get(chat_id) if _is_chat_id(chat_id) and chat_id > 0 else None
    if not isinstance(u, dict) or not u.get("_rk") or u.get("step") == "swap_who":
        return markup
    if isinstance(markup, dict) and ("keyboard" in markup or "remove_keyboard" in markup):
        return markup  # this message replaces or removes the keyboard itself (_send_now notes it, once it is out)
    if not markup:
        return remove_kb()
    with use_lang(lang_for(chat_id)):
        sw = u.get("_swap") if KEEP_MESSAGES and isinstance(u.get("_swap"), dict) else {}
        chosen = (sw.get("who") or [None])[0]
        who = _full_name(users[chosen]) if chosen in users else sw.get("who_name") if sw.get("who") else ""
        line = "👥 " + html.escape(str(who), quote=False) if who else T_dyn(_OK_LINE)
    result = call("sendMessage", dict({"chat_id": chat_id, "text": _tag(line), "parse_mode": "HTML", "reply_markup": remove_kb()},
                                      **({"disable_notification": True} if SIMPLE else {})))
    if isinstance(result, dict) and result.get("ok"):
        u.pop("_rk", None)
        if SIMPLE:
            _delete_message(chat_id, u.pop("_who_mid", None))
            _delete_message(chat_id, (result.get("result") or {}).get("message_id") if isinstance(result.get("result"), dict) else None)
    return markup


def send_message(chat_id, text, reply_markup=None):
    """An interactive reply (the person just tapped or typed and can do it
    again): sent once, never queued. A message for somebody who is NOT at the
    phone goes through _tell (kept and retried when Telegram refuses it)."""
    _send_now(chat_id, text, reply_markup, retry=True)


def answer_callback(callback_id, text=None):
    """The small answer every tap gets. It is only a courtesy (it stops the
    button's spinner): whatever goes wrong with it, the tap is still handled."""
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text

    def go():
        try:
            call("answerCallbackQuery", payload)
        except Exception:  # noqa: BLE001
            logger.exception("answerCallbackQuery failed; the tap is handled all the same")

    if SIMPLE and BOT_TOKEN:
        threading.Thread(target=go, daemon=True, name="tap-answer").start()  # the next question does not wait for it
    else:
        go()


def edit_markup(chat_id, message_id, reply_markup):
    if any(str(b.get("callback_data") or "").startswith("cal:") for row in (reply_markup or {}).get("inline_keyboard") or []
           for b in row if isinstance(b, dict)):
        reply_markup = _lang_row(chat_id, reply_markup)  # a calendar turned to another month keeps its last row
    if SIMPLE:
        _changed_under(chat_id, message_id, guard=False)  # › ‹ › quickly: every tap counts
    _out_edit(chat_id, message_id)
    call(
        "editMessageReplyMarkup",
        {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup},
    )


def edit_message(chat_id, message_id, text, reply_markup=None):
    box = getattr(_out, "box", None)
    if SIMPLE and isinstance(box, dict) and box.get("chat") == chat_id and message_id and box.get("was") == message_id:
        if reply_markup is not None:
            _send_now(chat_id, text, reply_markup, retry=True)
        return  # ("Day picked: ...": the next question takes this message over)
    if SIMPLE and isinstance(box, dict) and box.get("chat") == chat_id and message_id and reply_markup is None:
        box["echo"] = message_id  # an older calendar: it goes once the next question is out (_tap_end)
        return
    reply_markup = _lang_row(chat_id, reply_markup)
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": _tag(text),
        "parse_mode": "HTML",
        "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
    }
    _out_edit(chat_id, message_id)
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
        "keyboard": [[{"text": T("📱 Share my phone number"), "request_contact": True}]],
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


def _nice(d, button: bool = False) -> str:
    """Date as people say it: 'Wed, Nov 25'. Accepts a date or the M/D/YYYY
    text stored in answers. The year is added only when it is not this year.
    Worded in the current language (i18n.fmt_day). button=True: as it stands
    on a button (same in English; a language may drop the weekday there)."""
    if isinstance(d, str):
        try:
            m, day, y = (int(x) for x in d.split("/"))
            d = datetime.date(y, m, day)
        except ValueError:
            return d
    return i18n.fmt_day(d, year=d.year != _today().year, button=button)


def _as_date(d):
    return _parse_mdy(d) if isinstance(d, str) else d


def _nice_y(d) -> str:
    """Like _nice, but always with the year ('Tue, Dec 1, 2027')."""
    d = _as_date(d)
    return i18n.fmt_day(d, year=True) if d else ""


def _nice_range(first, last, button=False) -> str:
    """'Wed, Dec 30 to Thu, Dec 31'. The year: none when both days are in the
    current year; once, at the end, when both are in one other year ('Mon,
    Jan 4 to Sun, Jan 10, 2027'); on BOTH ends when the range crosses New
    Year ('Mon, Dec 28, 2026 to Sun, Jan 10, 2027').
    button=True: as it stands on a button (an unspaced en dash, see
    i18n.fmt_range_button); button="line": the short form inside a sentence
    ('… – …', and a language may leave the weekday out)."""
    a, b = _as_date(first), _as_date(last)
    if not (a and b):
        return T("{from_day} to {to_day}", from_day=_nice(first), to_day=_nice(last))
    year_a = a.year != b.year
    year_b = year_a or b.year != _today().year
    if button is True:
        return i18n.fmt_range_button(a, b, year_a, year_b)
    if button:
        return T("{from_day} – {to_day}", from_day=i18n.fmt_day(a, year=year_a, button=True),
                 to_day=i18n.fmt_day(b, year=year_b, button=True))
    return T("{from_day} to {to_day}", from_day=i18n.fmt_day(a, year=year_a), to_day=i18n.fmt_day(b, year=year_b))


# ---- how wide a button may be (a phone cuts the rest off) ----------------------
BUTTON_MAX_GU = 24     # letter boxes (grapheme clusters) on a full-width button in Gujarati script
BUTTON_MAX_LATIN = 30  # characters on a full-width button in Latin letters


def _boxes(label) -> int:
    """Letter boxes a label takes on a phone: a consonant cluster with its
    vowel sign is one, an emoji (with its variation selector) is one."""
    n, prev = 0, ""
    for ch in str(label or ""):
        if unicodedata.category(ch) in ("Mn", "Mc", "Me") or ch in "\u200d\ufe0f" or prev in ("\u0acd", "\u200d"):
            prev = ch
            continue
        n += 1
        prev = ch
    return n


def _short_btn(label: str, when: str) -> str:
    """v4 simple: "<label> · <shift>" on a button, without the part of the day when the whole of it would be cut."""
    day, _, part = when.partition(" · ")
    half = {_part_name(k, True): i for k, i in (("am", "☀️ "), ("pm", "🌙 "))}.get(part, "")
    for tail in (when, half + day, day):  # (two swaps on one day: ☀️ and 🌙 tell them apart)
        if tail and _fits_button(f"{label} · {tail}"):
            return f"{label} · {tail}"
    return label


def _fits_button(label) -> bool:
    """A full-width button shows this label whole."""
    gu = any("\u0a80" <= ch <= "\u0aff" for ch in str(label or ""))
    return _boxes(label) <= (BUTTON_MAX_GU if gu else BUTTON_MAX_LATIN)


def _shift_month(year: int, month: int, delta: int):
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


DAYS_LISTED = 8  # fat fingers (Dec 26): the next days, two on a row, each with its weekday
MONTH_COLUMNS = 4  # and a month four on a row: nearly twice the width of a seven-column calendar


def _month_open(u: dict) -> bool:
    """A whole month is shown, not the next days: they tapped "📅 Another day"."""
    return bool(u.get("_calm")) or (u.get("step") == "first_day" and _back_to(u) == "sickday")


def _day_rows(u: dict, year: int, month: int, min_date=None) -> list:
    """The days to choose from, on buttons wide enough for a thumb: first the next days ("Mon, Dec 28"), and after
    "📅 Another day" a whole month ("Mon 28"). Days that are over are not shown, so they cannot be hit."""
    today = _today()
    floor = max(today, min_date) if min_date else today
    y, m = _cal_limit()
    top = datetime.date(y, m, calendar.monthrange(y, m)[1])  # never a day that is only answered with "too far ahead"
    if u.get("step") == "early_day":  # back early: a later day of that absence (its first day is "all of it")
        away = _rec_dates(next((r for r in u.get("requests") or [] if r.get("ref") == u.get("_early")), {}))[1]
        if away and floor < away:
            floor, top = floor + datetime.timedelta(days=1), away
    if not _month_open(u):
        if u.get("step") == "first_day" and not u.get("_cancel"):  # "Change dates", step 2: the same list as the first question
            far = today + datetime.timedelta(days=DAYS_LISTED)
            return _next_days() + [[(T("📅 Another day"), f"cal:nav:{far.year}-{far.month:02d}")]]
        first = floor
        if u.get("step") == "last_day" and min_date:
            first = floor + datetime.timedelta(days=1)  # (the first day itself: "Just <that day>")
        elif u.get("step") == "swap_want_day":
            give = _parse_mdy((u.get("_swap") or {}).get("give_day"))
            if give:
                first = max(today, give - datetime.timedelta(days=3))
        days = [d for d in (first + datetime.timedelta(days=i) for i in range(DAYS_LISTED)) if d <= top]
        far = first + datetime.timedelta(days=DAYS_LISTED)
        cells = [(i18n.fmt_day(d), f"cal:pick:{d.isoformat()}") for d in days]  # (with the weekday, also in Gujarati; no year: it is this week or next)
        return ([cells[i:i + 2] for i in range(0, len(cells), 2)]
                + ([[(T("📅 Another day"), f"cal:nav:{far.year}-{far.month:02d}")]] if far <= top else []))
    prev, nxt = _shift_month(year, month, -1), _shift_month(year, month, 1)
    none = (" ", "cal:noop")
    rows = [[("◀️", f"cal:nav:{prev[0]}-{prev[1]:02d}") if (year, month) > (floor.year, floor.month) else none,
             (i18n.fmt_month_year(month, year), "cal:noop"),
             ("▶️", f"cal:nav:{nxt[0]}-{nxt[1]:02d}") if nxt <= (top.year, top.month) else none]]
    cells = []
    for day in range(1, calendar.monthrange(year, month)[1] + 1):
        d = datetime.date(year, month, day)
        if floor <= d <= top:
            cells.append((f"{i18n.weekday_short(d)} {day}", f"cal:pick:{d.isoformat()}"))
    cells += [none] * (-len(cells) % MONTH_COLUMNS)
    return rows + [cells[i:i + MONTH_COLUMNS] for i in range(0, len(cells), MONTH_COLUMNS)]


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
            (i18n.fmt_month_year(month, year), "cal:noop"),
            ("›", f"cal:nav:{next_y}-{next_m:02d}") if (next_y, next_m) <= _shift_month(today.year, today.month, 12)
            else (" ", "cal:noop"),
        ],
        [(w, "cal:noop") for w in i18n.cal_headers()],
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

GREETING = N("Jai Swaminarayan! 🙏\nTap the button below to share your phone number, or type your 10-digit number.")
PHONE_HELP = N("Please tap the <b>📱 Share my phone number</b> button, or type your 10-digit number.")
SIDE_NAMES = {"e": N("Bhaiyo (E-Side)"), "i": N("Bheno (I-Side)")}
SIDE_SHORT = {"e": N("Bhaiyo"), "i": N("Bheno")}
# The form's own wording of the side (a form VALUE: sent to the form as is; shown translated).
_SIDE_LABEL_SHOWN = {"e": N("E-Side (Bhaiyo)"), "i": N("I-Side (Bheno)")}
CANCEL_TEXT = N("❌ Cancel")


def _side_name(side, default: str = "") -> str:
    """'Bhaiyo (E-Side)' in the current language."""
    return T_dyn(SIDE_NAMES[side]) if side in SIDE_NAMES else default


def _lang_btn() -> tuple:
    """The one-tap language button: it names the OTHER language, in that
    language's own script (never translated)."""
    other = "gu" if current_lang() == "en" else "en"
    return ("🌐 " + i18n.LANG_NAMES[other], f"lang:{other}")


def _greeting(u: dict) -> str:
    """The first greeting. Until a volunteer has chosen a language it ends
    with one line in Gujarati that says how to get Gujarati (the only
    bilingual screen)."""
    text = T_dyn(GREETING)
    if GUJARATI_ENABLED and "lang" not in u and current_lang() == "en":
        hint = "" if SIMPLE else getattr(i18n.lang_gu, "FIRST_GREETING_HINT", "")  # (simple: the 🌐 ગુજરાતી key is right there)
        if hint:
            text += "\n\n" + hint  # one Gujarati line: "to read in Gujarati, tap 🌐 ગુજરાતી below"
    return text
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
        markup["keyboard"].append([{"text": T_dyn(CANCEL_TEXT)}])
    elif GUJARATI_ENABLED:
        # First sign-up screen: a keyboard key cannot carry a callback, so the
        # key's own label comes back as a typed message ("🌐 ગુજરાતી").
        markup["keyboard"].append([{"text": _lang_btn()[0]}])
    return markup


def start_profile(chat_id, note=""):
    u = get_user(chat_id)
    if "_np" in u:
        text = (T("Tap the button below to share your phone number.") if SIMPLE else
                T("Let's update your details.\nTap the button below to share your phone number."))
    else:
        text = _greeting(u)
        pending = u.get("_pending_trade")
        if pending and SWAP_ENABLED:
            found = _find_trade(pending)
            who = html.escape(_full_name(found[1]), quote=False) if found else ""
            if SIMPLE:
                text = (T_dyn(_ASKS_YOU, name=who) + "\n\n" if who else "") + text
            else:
                text = (T("{name} asked you to swap a shift. First, a quick one-time sign-up.", name=who) if who
                        else T("Someone asked you to swap a shift. First, a quick one-time sign-up.")) + "\n\n" + text
    send_message(chat_id, _with_note(note, text), _phone_kb(u))


def _typed_phone(text) -> str:
    """A typed US number as '1XXXXXXXXXX', or '' when it is not clearly one.
    10 digits, or 11 starting with 1. In a sentence ('I am 75, call
    9295550100') only when exactly one run of 10-11 digits is in it."""
    raw = i18n.gu_digits(text)

    def ok(d):
        return "1" + d if len(d) == 10 else (d if len(d) == 11 and d.startswith("1") else "")

    digits = "".join(ch for ch in raw if ch in "0123456789")
    if raw.strip().startswith("+") and re.fullmatch(r"\+[0-9 ().\-]+", raw.strip()) and 8 <= len(digits) <= 15:
        # r5 vol (reality a #15): a number typed with its country code (+91 ..., +44 ...). It is shown
        # back ("Is this your number?") before it is saved, like every typed number.
        return ok(digits) or digits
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
    send_message(chat_id, _with_note(note, T("Is this your number? <b>{phone}</b>",
                                             phone=_pretty_phone(u.get('_guess_phone')))),
                 _signup_kb(u, [[(T("✅ Yes"), "phone:yes")], [(T("✏️ No, type it again"), "phone:no")]]))


def save_phone(chat_id, u: dict, phone: str, from_user=None) -> None:
    """Phone is known: go on to the first piece still missing."""
    _draft(u)["phone"] = phone
    u.pop("_guess_phone", None)
    if u.get("step") in ("phone", "phone_check", None, "entry"):
        u["step"] = "side"
    # A message carries either inline buttons or the keyboard removal, never
    # both, so the share-my-number keyboard is taken away with its own line.
    _key_away(chat_id, "Thanks! 🙏") if SIMPLE else send_message(chat_id, T("Thanks! 🙏"), remove_kb())
    resume_signup(chat_id, u, from_user)


def ask_side(chat_id, note=""):
    get_user(chat_id).pop("_nh", None)
    send_message(
        chat_id,
        _with_note(note, T("Are you Bhaiyo or Bheno?")),
        _signup_kb(get_user(chat_id), [[(_side_name("e"), "side:e")], [(_side_name("i"), "side:i")]] if SIMPLE else
                   [[(_side_name("e"), "side:e"), (_side_name("i"), "side:i")]]),
    )


def typed_side(text) -> str:
    key = "".join(ch for ch in to_latin(text).lower() if ch.isalnum())
    for side, words in _SIDE_TYPED.items():
        if key in words:
            return side
    return ""


def ask_name_confirm(chat_id, guess_first, guess_last, note=""):
    if guess_first:
        name = html.escape(f"{guess_first} {guess_last}".strip(), quote=False)
        send_message(
            chat_id,
            _with_note(note, T("Is your name <b>{name}</b>?", name=name)),
            _signup_kb(get_user(chat_id), [[(T("✅ Yes"), "name:yes")], [(T("✏️ No, type it again"), "name:no")]]),
        )
    else:
        send_message(chat_id, T("What's your first name?") + _name_hint())


def ask_last_name_only(chat_id, guess_first, note=""):
    # Telegram profiles often carry only a first name (reported 8/28/2026:
    # "Sanjiv", no last name). The old flow showed "We have you as Sanjiv --
    # right?", the volunteer tapped Yes, and an EMPTY last name was saved --
    # which left the form's required Last Name field blank, forcing them to
    # type it there. Now a first-name-only profile lands here instead: keep
    # the first name, ask just for the last name.
    send_message(
        chat_id,
        _with_note(note, T("Hi {first}. What is your <b>last name</b>?", first=html.escape(guess_first, quote=False)) + _name_hint()),
        _signup_kb(get_user(chat_id), [[(T("Let me type my full name"), "name:no")]]),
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
    if _other_script(first) or _other_script(last):
        first = last = ""  # Telegram's own name is not in English letters: ask them to type it
    u.pop("_nh", None)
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
            send_message(chat_id, _with_note(note, T_dyn(PHONE_HELP)), _phone_kb(u))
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
        T("Name: <b>{name}</b>\nPhone: …{last4}\nSide: {side}\n\nDo you want to change these?",
          name=name, last4=_phone4(u.get('phone')), side=_side_name(u.get('side'))),
        kb([[(T("Yes, change them"), "profile:reset")], [(T("No, go back"), "latest:menu:")]]
           + ([[_lang_btn()]] if GUJARATI_ENABLED else [])),
    )


def _key_away(chat_id, line="") -> None:
    """v4 simple: the key at the bottom goes. Telegram only does that with a message: one without a sound, taken away at once."""
    result = _send_retry(p := {"chat_id": chat_id, "text": _tag(T_dyn(line) if line and KEEP_MESSAGES else T_dyn(_OK_LINE)), "parse_mode": "HTML", "reply_markup": remove_kb(),
                               "disable_notification": True}, call("sendMessage", p))
    _delete_message(chat_id, _sent_id(result))


def cancel_profile_change(chat_id, u: dict) -> None:
    """Drop a half-done profile change: the saved profile was never touched."""
    keyboard_up = u.get("step") in ("phone", "phone_check")
    for key in ("_np", "_guess_first", "_guess_last", "_guess_phone"):
        u.pop(key, None)
    reset_answers(u)
    if keyboard_up and SIMPLE:
        _key_away(chat_id)
    elif keyboard_up:
        send_message(chat_id, T("Nothing was changed."), remove_kb())
    elif not SIMPLE:
        u["_hello"] = T("Nothing was changed.") + "\n"
    ask_entry_choice(chat_id)


def stale_button(chat_id, u: dict, from_user=None) -> None:
    """A sign-up button tapped when it no longer applies: change nothing."""
    msg = "" if SIMPLE else T("That button is from an earlier step.")
    step = u.get("step")
    if not has_profile(u) or step in SIGNUP_STEPS:
        resume_signup(chat_id, u, from_user, msg)
    elif step in (None, "entry"):
        reset_answers(u)
        u["_hello"] = msg + "\n" if msg else ""
        ask_entry_choice(chat_id)
    else:
        if SIMPLE:
            return _ask_again(chat_id, u, msg)
        send_message(chat_id, msg + " " + T_dyn(STALE_NEXT), kb([[(T("🏠 Menu"), "latest:menu:")]]))


_SERVICE_KEYS = ("pinned_message", "new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo",
                 "delete_chat_photo", "message_auto_delete_timer_changed", "successful_payment")


_MEDIA_KEYS = ("photo", "voice", "video", "video_note", "sticker", "animation", "audio", "document", "location", "poll")
_albums: dict = {}  # chat id -> (media_group_id, monotonic time) of the album answered last


def _album_repeat(chat_id, message: dict) -> bool:
    group = message.get("media_group_id") if isinstance(message, dict) else None
    if not group:
        return False
    now = time.monotonic()
    seen = _albums.get(chat_id)
    _albums[chat_id] = (group, now)
    if len(_albums) > 2000:
        _albums.clear()
    return bool(seen and seen[0] == group and now - seen[1] < 120)


LATE_MESSAGE = datetime.timedelta(minutes=10)
_DAY_WORD_RE = re.compile(r"\b(today|tomorrow|tmrw|tmw|tonight)\b")


def _late_day_word(chat_id, u: dict, message: dict, text: str) -> bool:
    """r5 vol (reality a #14): Telegram keeps updates while the bot is down
    and delivers them later (up to 24 hours). "sick today" typed at 11:55 pm
    and handled after midnight would mark the NEXT day. "today" means the day
    the message was written (message.date): when that day is over, the bot
    does not guess -- it says so and asks which day."""
    sent = message.get("date") if isinstance(message, dict) else None
    if _TEST_TODAY or not isinstance(sent, int) or isinstance(sent, bool) or sent <= 0:
        return False
    try:
        sent_at = datetime.datetime.fromtimestamp(sent, datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return False
    if _utcnow() - sent_at < LATE_MESSAGE or _coord_local(sent_at).date() >= _today():
        return False
    if (not has_profile(u) or needs_last_name(u) or "_np" in u or u.get("step") not in (None, "", "entry", "sickday")
            or not _DAY_WORD_RE.search(to_latin(text).lower())):
        return False
    reset_answers(u)
    _next_lead[chat_id] = T("You wrote that on {day}, but it reached me only now. Which day do you mean?",
                            day=_nice(_coord_local(sent_at).date())) + "\n\n"
    try:
        ask_sick_day(chat_id, u)
    finally:
        _next_lead.pop(chat_id, None)
    return True


def _unknown_command(chat_id, u: dict, text: str, from_user=None) -> bool:
    """r5 vol (reality a #7): a typed or tapped /command the bot does not
    have (/help, /cancel, ...) was stored as the answer to the question on
    screen ("/help" as the reason on the form). It never is an answer: one
    sentence, then the question that is open again (or the menu / sign-up)."""
    if not re.match(r"/[A-Za-z][A-Za-z0-9_]{0,31}(@\w+)?(\s|$)", text or ""):
        return False  # ("/" alone, "/ sick", "12/25": not a command)
    note = _tap_line(u) if SIMPLE else T("I don't know that command.")
    step = u.get("step")
    if not has_profile(u) or "_np" in u or step in SIGNUP_STEPS:
        resume_signup(chat_id, u, from_user, note)
    elif step in (None, "", "entry", "mine"):
        reset_answers(u)
        u["_hello"] = note + "\n"
        ask_entry_choice(chat_id)
    else:
        _next_lead[chat_id] = _next_lead.get(chat_id, "") + note + "\n\n"
        try:
            resend_current(chat_id, u, from_user)
        finally:
            _next_lead.pop(chat_id, None)
    return True


def handle_other(chat_id, u: dict, message: dict, from_user=None) -> None:
    """A photo, voice note, sticker ... : nothing the bot can read."""
    if any(k in message for k in _SERVICE_KEYS):
        return
    if _album_repeat(chat_id, message):
        return  # r5 vol: an album of 5 photos is 5 updates; it gets ONE answer
    msg = T("Please use the buttons, or type your answer.")
    if any(k in message for k in _MEDIA_KEYS):
        msg = T("Sorry, I can't read photos, voice messages or stickers.") + " " + msg
    if SIMPLE:
        msg = _tap_line(u)
    step = u.get("step")
    if not has_profile(u) or step in SIGNUP_STEPS:
        resume_signup(chat_id, u, from_user, msg)
    elif step in (None, "entry"):
        reset_answers(u)
        u["_hello"] = msg + "\n"
        ask_entry_choice(chat_id)
    else:
        # r5 vol: one kind sentence, then the question that is open, again (was: the sentence alone)
        _next_lead[chat_id] = _next_lead.get(chat_id, "") + msg + "\n\n"
        try:
            resend_current(chat_id, u, from_user)
        finally:
            _next_lead.pop(chat_id, None)


def _tap_line(u: dict) -> str:
    """v4 simple: something typed or sent that is no answer: one short line above the same question. (Sign-up asks for
    typing: there the question itself, once more, says it.)"""
    if not _signed_up(u):
        return ""
    return T("👇 Please tap a day.") if u.get("step") in _ALL_CAL_STEPS else T("👇 Please tap a button.")


def cancel_enabled() -> bool:
    return bool(FIELD_IDS.get("request_type"))


# After a line such as "That button is from an earlier step." that stands alone (no menu and no
# question follows it): what to do next.
STALE_NEXT = N("Please answer the newest message, or tap 🏠 Menu.")
MENU_SICK = N("🤒 Can't come today or tomorrow")  # r5 vol: 30 characters (was 32: cut on a narrow phone)
MENU_PLANNED = N("📅 I'll be away on a later date")
MENU_CANCEL = N("↩️ I can come after all")
MENU_CANCEL_OTHER = MENU_CANCEL  # one label: it opens the list of absences
MENU_MINE = N("🗓 My absences")
MENU_SWAP = N("🔁 Swap my shift")
LATEST_CHANGE = N("✏️ Change dates")
LATEST_CANCEL = N("↩️ I can come after all")
LATEST_UNDO = N("🤒 Undo: I can't come")
BACK_IN_LABELS = {
    "sent": "Sent",
    "applied": "You're back on the schedule",
    "pending": "Saved until the schedule is ready",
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
    ref is a cancel request, or an absence that shows as Cancelled / Cancel
    requested. Only when it really is cancelled and not already undone."""
    reqs = u.get("requests") or []
    rec = next((r for r in reqs if r.get("ref") == ref), None)
    if not rec:
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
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
    probe = back or absence or rec
    p_first, p_last = _rec_dates(probe)
    off = _already_off(u, p_first, p_last, _part_of(absence or probe)) if p_first else None
    if off is not None:
        # Already marked off for that shift: no second form.
        _menu_with_note(chat_id, u, _off_note(off))
        return
    if not cancelled or done:
        _menu_with_note(chat_id, u, T("That absence is not cancelled."))
        return
    src = back or absence
    try:
        first = datetime.date.fromisoformat(src["first"])
        last = datetime.date.fromisoformat(src["last"])
    except (KeyError, TypeError, ValueError):
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return
    first = max(first, _today())
    if last < first:
        _menu_with_note(chat_id, u, T_dyn(NOTE_PASSED))
        return
    came = _came_from(u)
    reset_answers(u)
    u.update(came)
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


# ---- the bot may be down (Dec 27) ---------------------------------------------------------------------------
# The Microsoft form, the flow and the schedule do not need this bot. So the form's button is pinned at the top of every
# volunteer's chat, with their details filled in, and in the coordinators' group: a button with a link works without the bot.
# What is sent that way comes back like every other result (_from_the_form): it is in My absences too.
PIN_FORM = os.environ.get("PIN_FORM", "1").strip() != "0"


def _pin_post(chat_id, old: dict, text: str, button: str, url: str) -> "dict | None":
    """Post it silently and pin it, or put the new words / link on the one that is there. None: not now, again next time."""
    markup = {"inline_keyboard": [[{"text": button, "url": url}]]}
    body = {"chat_id": chat_id, "text": _tag(text), "parse_mode": "HTML", "reply_markup": markup, "disable_web_page_preview": True}
    if old.get("mid"):
        got = call("editMessageText", dict(body, message_id=old["mid"])) or {}
        if got.get("ok") or "not modified" in str(got.get("description")):
            return dict(old)
        if "not found" not in str(got.get("description")) and "can't be edited" not in str(got.get("description")):
            return None  # (Telegram did not answer)
    got = call("sendMessage", dict(body, disable_notification=True)) or {}
    mid = (got.get("result") or {}).get("message_id")
    if not mid:
        return None
    call("pinChatMessage", {"chat_id": chat_id, "message_id": mid, "disable_notification": True})
    return {"mid": mid}


def _pin_form(chat_id, u: dict) -> None:
    if not (PIN_FORM and SIMPLE and has_profile(u)):
        return
    try:
        url = _form_link({FIELD_IDS["side"]: _choice(SIDE_LABELS[u["side"]]), FIELD_IDS["first_name"]: u["first_name"],
                          FIELD_IDS["last_name"]: u["last_name"], FIELD_IDS["phone"]: u["phone"]})
        text = T("📌 <b>Is the bot not answering?</b>\nUse this form instead. To swap a shift, call a coordinator.")
        now = hashlib.sha1((url + text).encode()).hexdigest()[:12]
        if (u.get("_pin") or {}).get("v") == now:
            return
        got = _pin_post(chat_id, u.get("_pin") or {}, text, T("📝 Open the form"), url)
        if got is not None:
            u["_pin"] = dict(got, v=now)
    except Exception:  # noqa: BLE001 -- never in the way of the menu
        logger.warning("The form could not be pinned", exc_info=True)


@english
def _pin_form_groups() -> None:
    if not (PIN_FORM and SIMPLE):
        return
    pins, url = _cs("pins"), _form_link({})
    text = ("📌 <b>Is the bot not answering?</b>\nVolunteers use the button at the top of their chat, or this form. It still goes on the schedule.\n"
            "Swaps: change the schedule by hand.")
    now = hashlib.sha1((url + text).encode()).hexdigest()[:12]
    for g in _coord_groups():
        if (pins.get(str(g)) or {}).get("v") != now:
            got = _pin_post(g, pins.get(str(g)) or {}, text, "📝 Open the form", url)
            if got is not None:
                pins[str(g)] = dict(got, v=now)


def _from_the_form(chat_id, u: dict, payload: dict, kind: str, first, last, part: str, time_text: str) -> "dict | None":
    """A form this volunteer filled in without the bot (it was down, or they used the link): a request like any other, so that it is
    in My absences and can be cancelled there. None when it may be the late answer to something the bot sent. Caller holds _req_lock."""
    given = str(payload.get("fn") or "").strip()
    if not (SIMPLE and PIN_FORM and has_profile(u) and given):
        return None
    if not _one_person(u, dict(u, first_name=given, last_name=str(payload.get("ln") or "").strip() or u.get("last_name"))):
        return None
    rec = {"ref": _new_ref(), "kind": kind, "one_or_multiple": "Just one day" if first == last else "Multiple days",
           "single_day": _fmt_date(first) if first == last else "", "first_day": "" if first == last else _fmt_date(first),
           "last_day": "" if first == last else _fmt_date(last), "part_of_day": part or (PART_LABELS["full"] if first == last else ""),
           "time_text": time_text or "", "first": first.isoformat(), "last": last.isoformat(), "created": _utcnow().isoformat(timespec="seconds"),
           "status": "sent", "seen": [], "web": True, "who": _who(u)}
    mine = _halves(rec)
    for r in u.get("requests") or []:
        if r.get("kind") == kind and not r.get("web") and _halves(r) & mine and _utcnow() - (_created(r) or _utcnow()) < datetime.timedelta(days=2):
            return None
    if last < _today() or kind == "back_in" and not any(_halves(r) & mine for r in _live_off(u, rec)):
        return None
    rec["summary"] = _form_summary(kind, first, last, rec["part_of_day"], rec["time_text"])
    rec["sum"] = _sum_data(first, last, rec["part_of_day"], rec["time_text"], multi=first != last)
    if kind == "back_in":
        rec["edited"] = True  # it takes back exactly the days on the form
    reqs = u.setdefault("requests", [])
    reqs.append(rec)
    _ref_index[rec["ref"]] = chat_id
    _trim_requests(reqs, rec)
    return rec


def ask_entry_choice(chat_id):
    u = get_user(chat_id)
    hello = u.pop("_hello", "")
    pending = u.pop("_pending_trade", None)
    if pending and SWAP_ENABLED:
        # Came in through a trade link before having a profile.
        show_trade_offer(chat_id, u, pending)
        return
    rows = []
    waiting_line = ""
    if SWAP_ENABLED:
        if SIMPLE:  # (Dec 26: what is still open is on the menu; My absences lists only what is really in)
            rows = _swap_menu(chat_id, u, parts=True)
        else:
            waiting_line, rows = _swap_menu(chat_id, u)
    text, rows = _menu_parts(u, hello, waiting_line, rows, top=_question_menu(chat_id, u))
    _pin_form(chat_id, u)
    if GUJARATI_ENABLED:
        rows = rows + [[_lang_btn()]]  # always the last row; not one of the menu's seven
    _out.lead = chat_id if hello or u.get("_menu_note") or chat_id in _next_lead else None
    try:
        send_message(chat_id, text, kb(rows))
    finally:
        _out.lead = None


def ask_cancel_start(chat_id):
    send_message(
        chat_id,
        T("Glad you can make it! Is it one day, or multiple days?"),
        kb([[(T("Just one day"), "days:one"), (T("Multiple days"), "days:multi")]]),
    )


def after_single_day(chat_id, u):
    """Absence: ask part of day. Call back in: whole day, straight to confirm."""
    if u.get("_cancel"):
        u["answers"]["part_of_day"] = PART_LABELS["full"]
        u["answers"]["reason"] = ""
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
    elif SIMPLE or not _already_reported(chat_id, u):  # (simple: that screen says it itself, and still offers more days)
        u["step"] = "part_of_day"
        ask_part_of_day(chat_id)


def _to_confirm(chat_id, u) -> None:
    """v4 simple: the days are known: nothing else is asked (the form has a place for a reason; "Change the dates"
    keeps the one they gave)."""
    a = u["answers"]
    if not a.get("reason"):
        a["reason"] = str((_old_absence(u) or {}).get("reason") or "")[:MAX_REASON]
    u["step"] = "confirm"
    ask_confirm(chat_id, u)


def after_dates(chat_id, u):
    """Absence: ask for a reason. Call back in: no reason needed."""
    if SIMPLE and not u.get("_cancel"):
        if not _already_reported(chat_id, u):
            _to_confirm(chat_id, u)
        return
    if u.get("_cancel"):
        u["answers"]["reason"] = ""
        u["step"] = "confirm"
        ask_confirm(chat_id, u)
    elif not _already_reported(chat_id, u):
        u["step"] = "reason"
        ask_reason(chat_id)


_SICKDAY_BTNS = {
    ("today", "full"): N("Today · whole day"), ("tomorrow", "full"): N("Tomorrow · whole day"),
    ("today", "am"): N("Today · ☀️ Morning"), ("tomorrow", "am"): N("Tomorrow · ☀️ Morning"),
    ("today", "pm"): N("Today · 🌙 Afternoon"), ("tomorrow", "pm"): N("Tomorrow · 🌙 Afternoon"),
}


def _next_days(today_cb: str = "", tomorrow_cb: str = "") -> list:
    """v4.4 simple: the days of the first question: Today and Tomorrow on a row of their own (that is what nearly everybody
    taps), then the next six, two on a row. Every button names its date, so a tap after midnight still means that date."""
    days = [_today() + datetime.timedelta(days=i) for i in range(DAYS_LISTED)]
    cells = [(i18n.fmt_day(d), f"cal:pick:{d.isoformat()}") for d in days]
    return ([[(T("Today · {day}", day=_nice(days[0])), today_cb or cells[0][1])],
             [(T("Tomorrow · {day}", day=_nice(days[1])), tomorrow_cb or cells[1][1])]]
            + [cells[i:i + 2] for i in range(2, len(cells), 2)])


def _sick_day_screen():
    """(text, buttons) of the first question of "I can't come today or tomorrow"."""
    if SIMPLE:
        text = T("<b>Which day can't you come?</b>")  # (on its own line: make_catalog.py reads (T(...), ...) as a button)
        return text, kb(_next_days("sickday:today", "sickday:tomorrow") + [[(T("📅 Another day"), "entry:planned")], [_menu_btn()]])
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    if TODAY_ASK_PART:
        rows = [[(T_dyn(_SICKDAY_BTNS[("today", key)]), f"sickday:today.{key}"),
                 (T_dyn(_SICKDAY_BTNS[("tomorrow", key)]), f"sickday:tomorrow.{key}")]
                for key in ("full", "am", "pm")]
    else:
        rows = [[(T("Today"), "sickday:today"), (T("Tomorrow"), "sickday:tomorrow")]]
    rows += [[(T("📅 Another day"), "entry:planned")], [(T("🏠 Menu"), "latest:menu:")]]
    return (T("Which day can't you come?\nToday is <b>{today}</b>. Tomorrow is <b>{tomorrow}</b>.",
              today=_nice(today), tomorrow=_nice(tomorrow)), kb(rows))


def ask_sick_day(chat_id, u):
    """First question of "I can't come today or tomorrow": day and part of
    the day in one tap."""
    u["answers"] = {}
    u.pop("_range_start", None)
    u["step"] = "sickday"
    u["_sday"] = _today().isoformat()  # what "Today" on this screen means (it may be tapped after midnight)
    _mark(u)
    send_message(chat_id, *_sick_day_screen())


def _sick_day_meant(chat_id, u, day):
    """`day` was worked out from today's date; the screen may be from before
    midnight: the day it named. None (and the question again) when that is over."""
    try:
        day -= _today() - datetime.date.fromisoformat(u.get("_sday") or "")
    except ValueError:
        pass  # a screen of an earlier build
    if day >= _today():
        return day
    _say_first(chat_id, T_dyn(NOTE_PASSED))
    ask_sick_day(chat_id, u)
    return None


SIMPLE_PARTS = ("am", "pm", "full")  # v4.4 simple: one order everywhere, for an absence and for a swap
PART_BUTTONS = {"full": N("Whole day"), "am": N("☀️ Morning (AM)"), "pm": N("🌙 Afternoon (PM)")}


def ask_today_part(chat_id):
    u = get_user(chat_id)
    if SIMPLE:
        u["step"] = "part_of_day"  # the same question everywhere, with the day on it
        ask_part_of_day(chat_id)
        return
    _mark(u)
    send_message(
        chat_id,
        T("Which part of the day?"),
        kb([[(T_dyn(PART_BUTTONS[k]), f"sickpart:{k}")] for k in ("full", "am", "pm")] + [_nav_row(u)]),
    )


def ask_reason_quick(chat_id):
    ask_reason(chat_id)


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
WHEN_TAP = N("Please tap one of the buttons above. For another day, tap <b>📅 Another day</b>.")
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
    t = " ".join(to_latin(text).lower().replace("\u2019", "'").replace("\u2018", "'").split())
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
    """The later-date path: straight to the calendar (one day or several is
    asked after the first tap)."""
    u = get_user(chat_id)
    if not isinstance(u.get("answers"), dict):
        u["answers"] = {}
    u["step"] = "first_day"  # typed text here is understood, not thrown to the menu
    ask_first_day(chat_id, u, lead)


def _single_day_text(u) -> str:
    return (T("Which day can you come after all? Tap a date:") if u.get("_cancel")
            else T("Which day will you be away? Tap a date:"))


def ask_single_day(chat_id, u):
    today = _today()
    u["cal_year"], u["cal_month"] = today.year, today.month
    _mark(u)
    send_message(
        chat_id,
        _single_day_text(u),
        _cal_kb(today.year, today.month, u=u),
    )


def _first_day_text(u) -> str:
    if SIMPLE and not u.get("_cancel"):
        return T("<b>Which day can't you come?</b>")
    return (T("What's the first day you can come after all? Tap a date:") if u.get("_cancel")
            else T("<b>Tap the day</b> you'll be away.\n(For several days, tap the <b>first</b> day.)"))


def ask_first_day(chat_id, u, lead: str = ""):
    today = _today()
    u["cal_year"], u["cal_month"] = today.year, today.month
    u.pop("_range_start", None)
    _mark(u)
    if SIMPLE and _month_open(u):  # the next eight days were on the screen before this one: the month they end in
        far = today + datetime.timedelta(days=DAYS_LISTED)
        u["cal_year"], u["cal_month"] = far.year, far.month
    send_message(
        chat_id,
        lead + _first_day_text(u),
        _cal_kb(u["cal_year"], u["cal_month"], u=u),
    )


def ask_last_day(chat_id, u, min_date=None):
    if SIMPLE and min_date:
        u["cal_year"], u["cal_month"] = min_date.year, min_date.month
        _mark(u)
        send_message(chat_id, _last_day_text(min_date), _cal_kb(min_date.year, min_date.month, min_date=min_date, u=u))
        return
    if min_date:
        year, month = min_date.year, min_date.month
    else:
        today = _today()
        year, month = today.year, today.month
    u["cal_year"], u["cal_month"] = year, month
    _mark(u)
    send_message(
        chat_id,
        (T("And the last day? (on or after {day}) Tap a date:", day=_nice(min_date)) if min_date
         else T("And the last day? Tap a date:")),
        _cal_kb(year, month, min_date=min_date, u=u),
    )


def ask_part_of_day(chat_id):
    u = get_user(chat_id)
    _mark(u)
    rows = [[(T_dyn(PART_BUTTONS[k]), f"part:{k}")] for k in (SIMPLE_PARTS if SIMPLE else ("full", "am", "pm"))]
    old = _old_absence(u)
    if old is not None and old.get("first") == old.get("last") and old.get("part_of_day") in _PART_KEY:
        # Step 2 of "Change dates": one tap keeps the part of day they had.
        key = _PART_KEY[old["part_of_day"]]
        rows = ([[(T("✅ Same as before: {choice}", choice=_part_name(key, True)), f"part:{key}")]]
                + [r for r in rows if r[0][1] != f"part:{key}"])
    if SIMPLE:
        day, lead = u["answers"]["single_day"], ""
        more = [] if u.get("_undo") else [[(T("📅 More than one day"), "days:until")]]
        dup = _duplicate_absence(u)
        free = [r for r in rows if _away_on(u, day, r[0][1][5:]) is None] if old is None else rows
        whole = dup is not None and (dup.get("first") != dup.get("last") or _part_of(dup) == "full")
        if whole or (dup is not None and not free):
            # That day is reported already: said at once. Their days may still go on after it, so "More than one day" stays.
            send_message(chat_id, _off_note(dup) if whole else T("⚠️ You already said you can't come: {when}.", when=_nice(day)),
                         kb(more + [_nav_row(u)]))
            return
        half = next((r for r in (_away_on(u, day, k) for k in ("am", "pm")) if r is not None), None) if old is None else None
        if half is not None and free:  # half of that day is reported already: said, and only what is left is offered
            rows, lead = free, _off_note(half) + "\n\n"
            if chat_id in _next_lead:
                lead = ""
        send_message(chat_id, lead + T("<b>Which part of the day?</b>") + "\n" + _nice(day),
                     kb(rows + ([] if len(rows) < 3 else [[(T("🕕 I'll come later that day"), "part:after")]]) + more + [_nav_row(u)]))
        return
    send_message(
        chat_id,
        T("Which part of the day?"),
        kb(rows + [[(T("I can come later that day"), "part:after")], _nav_row(u)]),
    )


SIMPLE_TIMES = {f"{(h - 1) % 12 + 1}{'am' if h < 12 else 'pm'}": h for h in range(9, 21)}  # 9am to 8pm, a button each: nobody has to type


def _times_left(u: dict) -> list:
    """The times to tap, without the ones that are over (they come later TODAY)."""
    if _parse_mdy((u.get("answers") or {}).get("single_day")) != _today():
        return list(SIMPLE_TIMES)
    return [t for t, hour in SIMPLE_TIMES.items() if hour > _coord_local(_utcnow()).hour]


def ask_time_text(chat_id):
    u = get_user(chat_id)
    _mark(u)
    kept = _kept(u, "time_text")
    rows = [[_same_btn(kept, "time:same")]] if kept else []  # typed before they went back
    if SIMPLE:
        times = _times_left(u)
        send_message(chat_id, T("<b>What time will you come?</b>\nTap the closest time.") if times
                     else T("<b>What time will you come?</b>\nType it, like 6pm."),
                     kb([[(t, f"time:{t}") for t in times[i:i + 3]] for i in range(0, len(times), 3)] + ([] if kept in times else rows) + [_nav_row(u)]))
        return
    send_message(chat_id, T("From what time can you come? (e.g. 6pm)"), kb(rows + [_nav_row(u)]))


def _same_btn(short: str, data: str) -> tuple:
    return (T("✅ Same as before: {choice}", choice=short[:24] + ('…' if len(short) > 24 else '')), data)


# Reasons the buttons send to the form (form VALUES, English) and how they are shown.
_QUICK_REASONS = {"Sick": N("Sick"), "Family": N("Family"), "Car trouble": N("Car trouble")}


def _reason_shown(reason: str) -> str:
    """A reason as the volunteer reads it back: the three button reasons in
    their language, a typed reason as typed. The form always gets `reason`."""
    return T_dyn(_QUICK_REASONS[reason]) if reason in _QUICK_REASONS else reason


def ask_reason(chat_id):
    u = get_user(chat_id)
    _mark(u)
    rows = [[(T("🤒 Sick"), "reasonquick:Sick"), (T("👪 Family"), "reasonquick:Family"), (T("🚗 Car"), "reasonquick:Car trouble")],
            [(T("Skip"), "reason:skip")]]
    same = _same_reason(u)
    if same:
        # Step 2 of "Change dates", or they came back here: one tap keeps the reason they gave.
        rows.insert(0, [_same_btn(_reason_shown(same), "reason:same")])
    if _back_to(u):
        rows.append(_nav_row(u))
    send_message(chat_id, T("Why? <b>Type</b> a few words, or tap a button."), kb(rows))


# The form's part-of-day VALUES as the old summary screen shows them.
_FORM_PART_SHOWN = {"Full day": N("Full day"), "AM only": N("AM only"), "PM only": N("PM only")}


def summary_text(u: dict) -> str:
    a = u["answers"]
    side_label = T_dyn(_SIDE_LABEL_SHOWN[u["side"]])
    one = a["one_or_multiple"] == "Just one day"
    dates = _nice(a["single_day"]) if one else _nice_range(a["first_day"], a["last_day"])
    who = T("{name} · {side}", name=f"{html.escape(u['first_name'], quote=False)} {html.escape(u['last_name'], quote=False)}",
            side=side_label)
    if u.get("_cancel"):
        return (
            T("<b>Cancelling your absence</b>") + "\n"
            f"{who}\n"
            f"📅 {dates}\n\n"
            + (T("You'll be marked available again for that day.") if one
               else T("You'll be marked available again for those days."))
        )
    part = a.get("part_of_day") or ""
    if part == PART_LABELS["after"]:
        part = T("Available from {time}", time=html.escape(a.get('time_text', ''), quote=False))
    elif part in _FORM_PART_SHOWN:
        part = T_dyn(_FORM_PART_SHOWN[part])
    when = T("{day} · {part}", day=dates, part=part) if part else dates
    # (final review: the one-screen summary of a swap was removed. "_swap" with "instead" only ever
    #  exists on the temporary copy that _swap_form hands to new_request, never on a screen.)
    reason = _reason_shown(a.get("reason") or "")
    reason_line = T("📝 {reason}", reason=html.escape(reason, quote=False)) + "\n" if reason else ""
    mode_line = "\n" + T("Mode: Direct submit") if u.get("mode") == "B" else ""
    return (
        T("<b>Reporting an absence</b>") + "\n"
        f"{who}\n"
        f"📅 {when}\n"
        f"{reason_line}"
        f"{mode_line}"
    ).rstrip()


def _passed_at_last_step(chat_id, u: dict) -> bool:
    """The conversation was left open (over midnight, or for days): never a
    form for a day that is over. One sentence, then the first question again."""
    a = u.get("answers") or {}
    one = a.get("one_or_multiple") == "Just one day"
    first = _parse_mdy(a.get("single_day") if one else a.get("first_day"))
    last = _parse_mdy(a.get("single_day") if one else a.get("last_day"))
    today = _today()
    if first is None or last is None or u.get("_swap", {}).get("instead"):
        return False
    if u.get("_cancel"):
        if last >= today:
            return False
        _menu_with_note(chat_id, u, T_dyn(NOTE_PASSED))
        return True
    if first >= today:
        return False
    keep = {k: v for k, v in a.items() if k.startswith("_")}
    if (SIMPLE or one and first == today - datetime.timedelta(days=1)) and not keep:
        _say_first(chat_id, T_dyn(NOTE_PASSED))
        ask_sick_day(chat_id, u)  # "today" was yesterday
        return True
    u["answers"] = keep
    for key in ("_range_start", "_td", "_far"):
        u.pop(key, None)
    ask_absence_start(chat_id, T_dyn(NOTE_PASSED) + "\n")
    return True


def ask_confirm(chat_id, u):
    if u.get("mode") == "B":
        send_message(
            chat_id,
            summary_text(u),
            kb([[(T("Submit"), "confirm:yes"), (T("Start over"), "confirm:no")]]),
        )
        return
    # Prefilled-link mode: the button opens the form directly, so there is no
    # separate "here is your link" message to find and tap.
    if not _answers_ok(u):
        # Never store or show a blank request (old button after a reset).
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return
    if _passed_at_last_step(chat_id, u):
        return
    dup = _duplicate_absence(u)
    if dup is not None:
        # Already off for that shift: one sentence and the menu, no second form.
        _menu_with_note(chat_id, u, _off_note(dup))
        return
    _mark(u)
    ref = new_request(chat_id, u)
    u["_last_ref"] = ref  # the one request "/start sent" may mark as sent
    _after_new_request(u, ref)
    if NO_FORM and ref and not u.get("_change") and (u.get("_cancel") and u.get("_cancels") or u.get("_undo")):
        _nf_tap(chat_id, u, ref)  # the day was on the button's own message: one tap, no "Is this right?" (owner, Dec 26). Undo comes with the result
        return
    _send_confirm(chat_id, u, ref)


def _send_confirm(chat_id, u, ref) -> None:
    if not SIMPLE:
        send_message(chat_id, *_confirm_screen(u, ref))
        return
    mid = _sent_id(_send_now(chat_id, *_confirm_screen(u, ref), retry=True))
    rec = next((r for r in u.get("requests") or [] if ref and r.get("ref") == ref), None)
    if rec is not None:  # its message is taken away when the form's result arrives
        _note_form_screen(chat_id, rec, mid)
        if mid:
            _tag_screen(chat_id, f"fc:{ref}", mid)


def _sent_id(result):
    """The id of the message Telegram accepted, else None."""
    res = result.get("result") if isinstance(result, dict) and result.get("ok") else None
    return res.get("message_id") if isinstance(res, dict) else None


def _comes_later(x) -> bool:
    """They DO come that day, only later ("From 5pm"): never worded as "can't come ... from 5pm"."""
    return isinstance(x, dict) and x.get("part_of_day") == PART_LABELS["after"]


def _simple_confirm(u: dict, ref):
    when = html.escape(request_summary(u), quote=False)
    nf = _nf_ask(next((r for r in u.get("requests") or [] if ref and r.get("ref") == ref), None))
    rows = [[{"text": T("✅ Confirm"), "callback_data": f"nf:go:{ref}"} if nf else {"text": T("✅ Confirm"), "url": build_prefill_url(u, ref)}]]
    if u.get("_cancel"):
        gone = next((r for r in u.get("requests") or [] if r.get("ref") == u.get("_cancels")), None) or {}
        what = T_dyn(SWAP_CANCEL) if gone.get("swap") else T("↩️ I can come after all")
        if u.get("_change"):
            what = T("<b>Step 1 of 2:</b> cancelling your absence")
            if not nf:  # (the bot sends it: step 2 is offered as soon as this one is confirmed)
                rows.append([{"text": T_dyn(REPORT_NEW), "callback_data": "change:new"}])
    else:
        what = T("🕕 I'll come later that day") if _comes_later(u["answers"]) else T("🤒 Can't come")
        reason = (u["answers"].get("reason") or "").strip()
        if reason:
            when += "\n" + T("📝 {reason}", reason=html.escape(_reason_shown(reason), quote=False))
    text = T("<b>Is this right?</b>") + f"\n{what}\n📅 {when}"
    if not nf:
        text += "\n\n" + T("👉 Tap <b>✅ Confirm</b>, then <b>Submit</b>.")
    if RECEIPT_LINK_HINT and ref and not nf:
        text += "\n" + T("<i>After Submit, tap Back to Telegram on the thank-you page, then tap START at the bottom of the chat.</i>")
    return text, kb(rows + [([_back_btn(u)] if _back_to(u) else []) + [(T("🏠 Menu"), "confirm:no")]])


def _confirm_screen(u: dict, ref):
    """(text, buttons) of the last-step screen for the answers in `u`, worded
    in the current language. Changes nothing, so it can be shown again (after
    a language switch) without making a second request."""
    if SIMPLE:
        return _simple_confirm(u, ref)
    rows = [[{"text": T("👉 Open form and press Submit"), "url": build_prefill_url(u, ref)}]]
    # r5 vol: what the bot KNOWS (it cannot see the tap, the form or Submit): one more step is left, and the
    # only proof of "done" is the form's own page. The warning leads, so nobody reads the summary as "done".
    tail = "\n\n" + T_dyn(_ONE_MORE_STEP) + "\n" + T_dyn(_DONE_ONLY_WHEN) + " " + T_dyn(_WILL_MESSAGE)
    if _reason_cut(u):
        tail += "\n" + T("<i>Your reason was long, so I shortened it on the form.</i>")
    when = html.escape(request_summary(u), quote=False)
    if u.get("_cancel"):
        head = T("<b>Cancelling your absence</b>")
        if u.get("_change"):
            # "Change dates": step 1 cancels the old request, step 2 reports new dates.
            head = T("<b>Step 1 of 2:</b> cancelling your absence")
            tail += " " + T("Then tap <b>{button}</b>.", button=T_dyn(REPORT_NEW))
            rows.append([{"text": T_dyn(REPORT_NEW), "callback_data": "change:new"}])
        body = _for_whom(u, head) + "\n" + T("You'll be back on the schedule for {when}.", when=when)
        keep = _parse_mdy(u["answers"].get("_keep_until"))
        if keep:
            body += " " + T("You stay marked off until {day}.", day=_nice(keep))
    else:
        reason = (u["answers"].get("reason") or "").strip()
        if reason:
            when = T("{when} · {reason}", when=when, reason=html.escape(_reason_shown(reason), quote=False))
        body = _for_whom(u, T("<b>Marking you off again</b>") if u.get("_undo") else T("<b>Reporting an absence</b>")) + f"\n{when}"
    markup = kb(rows + [([_back_btn(u)] if _back_to(u) else []) + [(T("🏠 Menu"), "confirm:no")]])
    hint = ""
    if RECEIPT_LINK_HINT and ref:
        # Telegram cannot show text below a button, so this is the message's
        # last line, which sits right above the button.
        hint = "\n" + T("<i>After Submit, tap Back to Telegram on the thank-you page, then tap START at the bottom of the chat.</i>")
    return T_dyn(_NOT_DONE_HEAD) + "\n" + body + tail + hint, markup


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
    u = next((_then(u, r) for r in u.get("requests") or [] if ref and r.get("ref") == ref), u)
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
    return _form_link(params)


# r5 vol (reality c #7, a #9): the whole link stays under FORM_URL_MAX characters (a Gujarati letter is 9
# characters once encoded: a 300-letter reason alone made a 2,900-character button, which Telegram may
# refuse), and it asks Forms for its English interface, so the button at the bottom reads "Submit" on a
# phone set to Gujarati or Hindi too. Source for the parameter: Microsoft Support, "Language settings for
# Microsoft Forms" ("The lang parameter controls the interface language (buttons, thank you screen
# language, etc.)", examples lang=fr-FR, lang=de on a ResponsePage.aspx link). Its effect on a PRE-FILLED
# link is not documented: two_phone_checklist.md, test 2. The bot's wording does not depend on it.
FORM_URL_MAX = 2000
FORM_LANG = os.environ.get("FORM_LANG", "en-US").strip()


def _form_link(params: dict) -> str:
    """The pre-filled link for these answers; a long typed reason is cut
    (whole characters, an ellipsis at the end) until the link fits."""
    tail = "&lang=" + urllib.parse.quote(FORM_LANG) if FORM_LANG else ""
    params = dict(params)
    key = FIELD_IDS["reason"]
    while True:
        # quote_via=quote (not the default quote_plus) is required: see build_prefill_url.
        url = FORM_BASE_URL + "&" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote) + tail
        reason = params.get(key) or ""
        if len(url) < FORM_URL_MAX or not reason:
            return url
        over = len(url) - FORM_URL_MAX + 1
        keep = max(0, len(reason.rstrip("…")) - max(1, over // 9) - 1)
        params[key] = (reason[:keep].rstrip() + "…") if keep > 0 else ""
        if not params[key]:
            params.pop(key)


def _reason_cut(u: dict) -> bool:
    """The typed reason does not fit the form link whole (the last-step screen says so)."""
    reason = ((u.get("answers") or {}).get("reason") or "")
    if not reason or not _answers_ok(u):
        return False
    try:
        sent = urllib.parse.parse_qs(urllib.parse.urlsplit(build_prefill_url(u, None)).query).get(FIELD_IDS["reason"], [""])[0]
    except Exception:  # noqa: BLE001
        return False
    return sent != reason


def _for_whom(u: dict, title: str) -> str:
    """The title line of a last-step screen, with WHOSE absence this is (reality a #8: a couple on one
    phone and one Telegram account reports with the name that signed up)."""
    name = html.escape(f"{u.get('first_name', '')} {u.get('last_name', '')}".strip(), quote=False)
    return T("{title} · For: <b>{name}</b>", title=title, name=name) if name else title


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
    PART_LABELS["full"]: N("Whole day"),
    PART_LABELS["am"]: N("Morning (AM)"),
    PART_LABELS["pm"]: N("Afternoon (PM)"),
}


# The same three, as worded on a button that also carries a date (English: the same words).
_PART_BUTTON = {"am": Nb("Morning (AM)"), "pm": Nb("Afternoon (PM)"), "full": Nb("Whole day")}


def _part_short(part: str, button: bool = False) -> str:
    """A form part-of-day value ('AM only') in the current language's words
    ('Morning (AM)'); anything else comes back as it is."""
    if part not in _PART_SHORT:
        return part
    return Tb_dyn(_PART_SHORT[part]) if button else T_dyn(_PART_SHORT[part])
MY_STATUS_LABELS = {
    "sent": "Sent",
    "applied": "Done, you're marked off",
    "pending": "Saved until the schedule is ready",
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
            short = _part_short(part) if part in (PART_LABELS["am"], PART_LABELS["pm"]) else ""
        elif part == PART_LABELS["after"]:
            short = T("From {time}", time=a.get('time_text', '').strip()).strip()
        else:
            short = _part_short(part)
        if short:
            text = T("{day} · {part}", day=text, part=short)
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
            # English, for the coordinators, the email and older builds. What the
            # volunteer reads is worded from "sum" in their own language (_summary_words).
            "summary": _summary_en(u),
            "created": _utcnow().isoformat(timespec="seconds"),
            "status": "opened",
            "seen": [],
        }
        old = [x for x in (u.get("_cancel") and u.get("_cancels"), u.get("_undo"), a.get("_replaces")) if isinstance(x, str)]
        rec["who"] = _who(_then(u, next((r for r in u.get("requests") or [] if r.get("ref") in old), {"who": _who(u)})))  # (a cancel: the name it was sent with)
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
            if isinstance(u["_swap"].get("take"), dict):
                rec["swap_take"] = u["_swap"]["take"]  # the same shift as data (shown in the reader's language)
            rec["swap_who"] = f"{_full_name(u)} · {SIDE_NAMES.get(u.get('side'), '')}"
            if u["_swap"].get("group"):
                rec["swap_group"] = u["_swap"]["group"]
        if first and last:
            rec["sum"] = _sum_data(first, last, rec["part_of_day"], rec["time_text"], multi=not one)
        reqs = u.setdefault("requests", [])
        reqs.append(rec)
        _ref_index[ref] = chat_id
        _trim_requests(reqs, rec)
    return ref


@english
def _summary_en(u: dict) -> str:
    return request_summary(u)


def _sum_data(first, last, part: str, time_text: str, multi: bool = False) -> dict:
    """What a request's one-line summary says, as data (dates, the form's
    part-of-day value, the typed time): no words of any language."""
    return {"f": first.isoformat(), "l": last.isoformat(), "p": part or "", "t": time_text or "", "m": bool(multi)}


def _summary_words(rec: dict, kind: str) -> str:
    """A request's one-line summary in the current language, from its data.
    Records made before "sum" existed fall back to their stored English text."""
    s = rec.get("sum")
    if isinstance(s, dict):
        try:
            first, last = datetime.date.fromisoformat(s["f"]), datetime.date.fromisoformat(s["l"])
        except (KeyError, TypeError, ValueError):
            first = None
        if first is not None:
            if s.get("m"):
                return _nice_range(_fmt_date(first), _fmt_date(last))
            return _form_summary(kind, first, last, s.get("p") or "", s.get("t") or "")
    return _old_words(rec.get("summary", ""), rec)  # (an earlier build's record: its English text, read back)


def _trim_requests(reqs: list, keep: dict) -> None:
    """At most MAX_REQUESTS_PER_USER records per volunteer. The one just made
    is never dropped. Dropped first: days that are over (settled ones before
    unanswered ones), then forms that were replaced or never sent, then the
    oldest cancelled, then the oldest. Caller holds _req_lock."""
    today = _today()

    def rank(item):
        i, r = item
        _first, last = _rec_dates(r)
        past = last is not None and last < today
        status = r.get("status")
        if past and (r.get("rid") or status != "opened"):
            return (0, i)
        if past:
            return (1, i)
        if status == "opened" and not r.get("rid") and (r.get("gone") or r.get("superseded") or r.get("swap_off")):
            return (2, i)
        if status == "opened" and not r.get("rid") and not r.get("swap_aid"):
            return (3, i)
        if status == "cancelled" or (r.get("kind") == "back_in" and status == "applied"):
            return (4, i)
        return (5, i)

    while len(reqs) > MAX_REQUESTS_PER_USER:
        _rank, idx = min(rank(x) for x in enumerate(reqs) if x[1] is not keep)
        dropped = reqs.pop(idx)
        _ref_index.pop(dropped.get("ref"), None)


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
        others = [r for r in u.get("requests") or [] if r is not rec and r.get("status") == "opened" and not r.get("rid")
                  and _created(r) and now - _created(r) <= RECEIPT_WINDOW]
        if others:
            # More than one form could have been the one submitted: name none, mark none.
            return None
        if rec and rec.get("status") == "opened" and created and now - created <= RECEIPT_WINDOW:
            rec["status"] = "sent"
            return rec
    return None


def receipt_text(rec) -> str:
    when = _esc(_rec_when(rec))
    return T("Thank you. I'll message you here when the form for {when} reaches me (usually a minute).", when=when)


def _rows_changed(rec: dict) -> bool:
    """The flow DID write on the schedule, although the result needs a look
    (e.g. NAME-ONLY MATCH: right name, other phone number; or only some of
    the days). Saying 'not changed' would send a coordinator to do it twice."""
    rows = rec.get("rows")
    return isinstance(rows, int) and not isinstance(rows, bool) and rows > 0


def result_text(kind: str, status: str, summary: str, changed: bool = False) -> str:
    if SIMPLE:
        # Whether the schedule was changed, waits for next month or needs a coordinator's hand is not theirs to
        # solve: the coordinators are told. What is true for the volunteer: it arrived, nothing more to do.
        s = html.escape(summary, quote=False)
        if kind == "back_in":
            return T("✅ <b>Got it.</b> You can come: {when}.", when=s)
        return T("✅ <b>Got it.</b> You can't come: {when}.", when=s)
    s = html.escape(summary, quote=False)
    if status == "NeedsReview" and changed:
        if kind == "back_in":
            return T("👀 The form arrived: you can come {when}. The schedule was changed, but a coordinator still has to check it. "
                     "You don't need to do anything more.", when=s)
        return T("👀 The schedule was changed for {when}, but a coordinator still has to check it. "
                 "You don't need to do anything more.", when=s)
    if kind == "back_in":
        if status == "Applied":
            return T("✅ You're back on the schedule for {when}. See you then!", when=s)
        if status == "Pending":
            return T("📌 Saved: you can come {when}. That month's schedule isn't made yet, so nothing is changed yet. "
                     "It will be applied when the schedule is ready.", when=s)
        return T("👀 The form arrived: you can come {when}. But the schedule was <b>NOT changed automatically</b>. "
                 "A coordinator has to do it by hand. You don't need to do anything more.", when=s)
    if status == "Applied":
        return T("✅ You're marked off for {when}. Thank you for letting us know.", when=s)
    if status == "Pending":
        return T("📌 Saved for {when}. That month's schedule isn't made yet, so nothing is marked. "
                 "It will be applied when the schedule is ready.", when=s)
    return T("👀 The form for {when} arrived, but the schedule was <b>NOT changed automatically</b>. "
             "A coordinator has to do it by hand. You don't need to do anything more.", when=s)


def _of_swap(back: dict) -> bool:
    """This cancel form cancels a swap (not a plain absence)."""
    ref = back.get("cancels")
    mine = (users.get(_ref_index.get(back.get("ref"))) or {}).get("requests") or []
    return bool(ref) and any(r.get("ref") == ref and r.get("swap") for r in mine)


def _result_markup(rec: dict):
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
            rows = [[(T_dyn(REPORT_NEW), "change:new")]]
        else:
            rows = [[(T("↩️ Undo") if SIMPLE and _of_swap(rec) else T_dyn(LATEST_UNDO), f"latest:undo:{ref}")]]
    elif rec.get("status") in ("applied", "pending", "review", "sent") and rec.get("swap") and not SIMPLE:
        # final review: a swap has no "Change dates" (its dates were agreed and approved). The one way
        # out names the shift; its cancel form tells the coordinators (and the other volunteer).
        rows = [[(T("↩️ I can come · {when}", when=_rec_when(rec, button=True)), f"latest:cancel:{ref}")]]
    elif rec.get("status") in ("applied", "pending", "review", "sent"):
        rows = [[(T_dyn(SWAP_CANCEL if SIMPLE and rec.get("swap") and not _swap_is_off(rec) else LATEST_CANCEL), f"latest:cancel:{ref}")]] + ([] if SIMPLE else [[(T_dyn(LATEST_CHANGE), f"latest:change:{ref}")]])
    else:
        return None
    rows.append([(T("🏠 Menu"), "latest:menu:")])
    return kb(rows)


def result_markup(rec: dict):
    # v4 simple: no message ends without a button
    return _result_markup(rec) or (_menu_kb() if SIMPLE else None)


def _normalize_status(value) -> "str | None":
    key = str(value or "").replace(" ", "").replace("_", "").strip().lower()
    return _RESULT_STATUS.get(key)


def _result_tag(u: dict, rec: dict) -> str:
    """v4 simple: "You can't come: Mon" and "You can come: Mon" never stand in the chat together: a cancel's (and an
    undo's) result takes the place of the result it changes. (Not when only the last days of a trip are cancelled.)"""
    root = rec.get("ref") if rec.get("trims") else rec.get("cancels") or rec.get("undoes") or rec.get("ref")
    first = next((r for r in u.get("requests") or [] if r.get("ref") == root), None) or rec
    aid = first.get("swap_aid")
    if aid:
        return _sw_tag(aid, ((users.get(first.get("swap_owner")) or {}).get("approvals") or {}).get(aid))
    return f"res:{root}"


def _send_result(chat_id, text, markup, say=None, ref=None) -> None:
    """The volunteer's result message. For a swap (notes for the coordinators
    are queued) it goes first through the same durable queue, so a restart in
    the middle neither repeats it nor loses the coordinators' TO DO."""
    _fc_after_result(chat_id, ref)  # r5 vol: the form clock stops; a "FORM RESULT MISSING" item is closed
    if SIMPLE and ref:
        rec = next((r for r in (users.get(chat_id) or {}).get("requests") or [] if r.get("ref") == ref), None) or {}
        if rec.get("auto") and rec.get("swap_aid") and rec.get("kind") == "absence" and not _swap_is_off(rec):
            _flush_group_outbox()  # the bot sent this form: "Your swap is approved" is on their screen, and it already says everything
            return
        if rec.get("swap_aid") and rec.get("kind") == "absence" and _cancel_of(rec) is not None:
            _flush_group_outbox()  # they cancelled it already: the answer to the older form tells them nothing
            return
        words = "\n".join(ln for ln in text.split("\n") if not ln.startswith("📧"))
        if rec.get("nf") and (rec.get("step2_started") or _nf_newer(chat_id, rec)):
            _drop_form_screen(chat_id, ref)  # they are at the new dates already, or have said something else about this day since
            _flush_group_outbox()
            return
        if rec.get("_told") == words:  # (saved in December, applied in January: they already read "Got it", and it stays on the screen)
            _flush_group_outbox()
            return
        if rec.get("nf"):
            _nf_result_out(chat_id, text, markup, say, ref)
            return
    _result_out(chat_id, text, markup, say, ref)


def _result_out(chat_id, text, markup, say=None, ref=None, keep=None) -> None:
    _drop_form_screen(chat_id, ref, keep)
    tag = None
    if SIMPLE and ref:
        rec = next((r for r in (users.get(chat_id) or {}).get("requests") or [] if r.get("ref") == ref), None) or {}
        words = "\n".join(ln for ln in text.split("\n") if not ln.startswith("📧"))
        rec["_told"] = words
        tag = _result_tag(users.get(chat_id) or {}, rec)
    with _req_lock:
        swap = bool(_group_outbox)
        if swap:
            # (queued as key + params too: worded again, in the volunteer's language, if it has to wait)
            _group_outbox.insert(0, (chat_id, text, markup,
                                     dict({"say": say, "rows": {"f": "result", "a": [ref]}} if say is not None and ref else {},
                                          **({"tag": tag} if tag else {}), **({"tap": chat_id} if keep else {}))))
    if not swap:
        # open items 5: nobody is waiting at the phone for this one. Refused by Telegram: kept and retried.
        status = say["a"][3] if isinstance(say, dict) and len(say.get("a") or []) > 3 else ""
        _tell(chat_id, say if say is not None and ref else None, {"f": "result", "a": [ref]} if say is not None and ref else None,
              key=f"res:{ref}:{status}" if ref else None, text=text, markup=markup, **({"tag": tag} if tag else {}))
    _flush_group_outbox()
    _sweep_all_forms()  # (the other volunteer of a swap may have a form button that is over now)


@english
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
        with use_lang(lang_for(chat_id)):  # the volunteer's language, not this thread's
            text = _record_result(reqs, rec, status, payload)
    if text is None:
        return False
    with use_lang(lang_for(chat_id)):
        markup = result_markup(rec)
    kind = rec.get("kind") or ("back_in" if payload.get("kind") == "back_in" else "absence")
    _send_result(chat_id, text, markup, {"f": "result", "a": [chat_id, ref, kind, status]}, ref)
    return True


_group_outbox: list = []


def _swap_partner_req(rec: dict) -> "dict | None":
    """The other volunteer's request for the same approved swap, if any."""
    other = users.get(rec.get("partner_chat")) or {}
    for r in other.get("requests") or []:
        if r.get("ref") == rec.get("partner_ref"):
            return r
    return None


@english
def _queue_group_note(reqs: list, rec: dict, kind: str, status: str) -> None:
    """A form result for an approved swap (caller holds _req_lock; sent later
    by _flush_group_outbox). The coordinators get ONE reply under the swap's
    post: a TO DO with a Done button. When one half of a two-person swap is
    cancelled, the other volunteer is told."""
    esc = lambda v: html.escape(str(v or ""), quote=False)  # noqa: E731
    if status == "NeedsReview" and _rows_changed(rec) and kind == "absence":
        status = "Check"  # written on the schedule, but needs a look (_marked_line)
    if kind == "absence" and rec.get("swap_group") and not rec.get("group_told"):
        rec["group_told"] = True
        who, shift, want = esc(rec.get("swap_who")), esc(_req_shift(rec)), esc(rec.get("swap"))
        approved = rec.get("swap_shift")
        changed = bool(approved and rec.get("picked_summary") and _req_shift(rec) != approved)
        if _swap_form_in(rec, status, _req_shift(rec) if changed else "", approved if changed else ""):
            return
        # The swap's own post is no longer known: a plain TO DO.
        text = f"📝 <b>TO DO · ADD TO THE SCHEDULE</b>\n👤 {who}\n👉 By hand: please add {want}\n{_marked_line(status, shift)}"
        if changed:
            text += f"\n⚠️ The form says {shift}; the approved swap was {esc(approved)}."
        if SIMPLE:
            shift, line = esc(_g_words(_req_shift(rec))), {"NeedsReview": "<b>MARK OFF BY HAND: {w}, {s}</b>", "Late": "<b>MARK OFF BY HAND: {w}, {s}</b>",
                                                           "NoAnswer": "<b>CHECK: is {w} off {s}?</b>", "Check": "<b>CHECK: is {w} off {s}?</b>"}.get(status)
            text = f"📝 <b>ADD BY HAND: {who} → {esc(_g_words(rec.get('swap')))}</b>" + (("\n" + line.format(w=who, s=shift)) if line else "")
            if changed:
                text += f"\n⚠️ The form says {shift}, not {esc(_g_words(approved))}. Please check."
        _group_outbox.append((rec["swap_group"], text))
    elif kind == "back_in" and rec.get("cancels") and not rec.get("group_told"):
        target = next((r for r in reqs if r.get("ref") == rec["cancels"]), None)
        if target is not None and target.get("swap_group"):
            rec["group_told"] = True
            extra = _queue_partner_cancel(target).strip() if target.get("partner_chat") is not None else ""
            if not _swap_took_back(target, status, extra, bool(rec.get("none"))):
                lines = _took_back_lines(f"👤 {esc(target.get('swap_who'))}", status, esc(_req_shift(target)),
                                         esc(target.get("swap")), extra)
                if SIMPLE:
                    who = esc(target.get("swap_who"))
                    lines = [f"⚠️ <b>REMOVE BY HAND, if you added them: {who} from {esc(_g_words(target.get('swap')))}</b>"] + (
                        [] if status == "Applied" else [f"<b>CHECK: is {who} back on {esc(_g_words(_req_shift(target)))}?</b>"])
                _group_outbox.append((target["swap_group"], "\n".join(lines) if SIMPLE else "⚠️ <b>TO DO · UNDO ON THE SCHEDULE</b>\n" + "\n".join(lines)))
        elif target is not None and target.get("partner_chat") is not None and not rec.get("partner_told"):
            # Two-person swap with no coordinators' group: still tell the other volunteer.
            rec["partner_told"] = True
            _queue_partner_cancel(target)


@english
def _queue_partner_cancel(target: dict) -> str:
    """One volunteer cancelled their half of a two-person swap: queue a
    message to the other one (in THEIR language) and return the extra line
    for the group note (English). Caller holds _req_lock."""
    esc = lambda v: html.escape(str(v or ""), quote=False)  # noqa: E731
    name, p_shift = esc(target.get("partner_name")), esc(target.get("partner_shift"))
    other = _swap_partner_req(target)
    if other is not None and (other.get("status") == "cancelled" or SIMPLE and _cancel_of(other) is not None):
        return f"\n{name} already cancelled their half ({p_shift})."
    submitted = other is not None and (other.get("rid") or other.get("status") != "opened")
    if SIMPLE:
        _unhand(other, target)
        state = _on_schedule(other)
        if submitted and state == "no":  # the form came back, but nothing was changed on the schedule
            submitted, other["swap_off"] = False, True
        elif submitted:
            submitted = state if state != "yes" else True
    if other is not None and not submitted:
        other["swap_off"] = True  # the menu stops offering their form
        hit = _swap_appr(target) if SIMPLE else None
        if hit is not None:
            _void_form_screens(hit[2], (target["partner_chat"],))
    owner = users.get(_ref_index.get(target.get("ref"))) or {}
    first = esc(owner.get("first_name") or str(target.get("swap_who") or "").split(" ")[0])
    rows = []
    if submitted and cancel_enabled():
        rows.append([[_L(N("↩️ I can come after all")), f"latest:cancel:{other['ref']}"]])
    mine = _L_esc(_L_partner_shift(target))  # worded in the other volunteer's language when it is sent
    # (the name is always known: a volunteer without one cannot act before signing up again, and
    #  "swap_who" is on every swap's record. Should both ever be empty: "the other volunteer".)
    if SIMPLE:
        owner_rec = ((users.get(target.get("swap_owner")) or {}).get("approvals") or {}).get(target.get("swap_aid") or "")
        who = first or _L(N("the other volunteer"))
        _queue_say(target["partner_chat"],
                   _L_back_out(who, target, owner_rec, mine) if rows else
                   _L_come(_L(_S_THEY_CANCELLED, name=who), target["partner_chat"], *_partner_day(target)),
                   rows + _L_MENU_ROW, tag=_sw_tag(target.get("swap_aid"), owner_rec))
        return _partner_cancel_line(name, p_shift, submitted) + (
            f"\n👉 By hand: if you already added {name} to {esc(_req_shift(target))}, please remove them." if submitted else "")
    _queue_say(target["partner_chat"],
               _L(N("❌ {name} cancelled the swap. Your shift {shift} is unchanged if you have not sent your form; "
                    "if you already did, tap ↩️ I can come after all."), name=first or _L(N("the other volunteer")), shift=mine),
               rows + _L_MENU_ROW)
    return _partner_cancel_line(name, p_shift, submitted)


def _partner_day(rec: dict) -> tuple:
    """(day, part) of the shift the OTHER volunteer of this swap gives up."""
    return rec.get("partner_day") or "", rec.get("partner_part") or "full"


def _partner_cancel_line(name: str, p_shift: str, submitted) -> str:
    if submitted in ("saved", "way"):
        return (f"\n⚠️ {name}: {p_shift} is saved and will be marked off when that month's schedule is loaded." if submitted == "saved"
                else f"\n⚠️ {name}: the schedule has not answered yet. Please check whether they are marked off {p_shift}.")
    if submitted:
        return f"\n⚠️ {name} is still marked off {p_shift}."
    return f"\n👍 {name} still has {p_shift}: nothing was changed there."


_NEWER_BELOW = "✅ Nothing to do here. Please use the newer post below."


def _group_delete(group, msg_id) -> bool:
    """Take one of the bot's own posts away (Telegram allows it for 48 hours; after that the caller edits it)."""
    if KEEP_MESSAGES:
        return False  # (the caller turns it into one line)
    try:
        return bool(_gcall("deleteMessage", {"chat_id": group, "message_id": msg_id}).get("ok"))
    except Exception:  # noqa: BLE001 -- tidying never stops a message
        logger.exception("could not take a post away")
        return False


def _deliver_note(item: dict) -> bool:
    """One queued note. True only when Telegram accepted it (or it is no
    longer needed). A TO DO is worded when it is sent, so a retry is never
    out of date, and its message id is remembered on the swap."""
    if item.get("void"):
        return True  # r5 group: an edit of a message that went away with the old group
    if item.get("refresh"):
        why = _refresh_by_aid(item["refresh"], True)
        if why is not None:
            _note_refusal(item, why)  # r5 group: an edit Telegram had no time for (429) is made later
            return False
        return True
    if item.get("post") or item.get("gitem"):
        return _deliver_coord(item)  # r5 group: an open item posted again / a TO DO of the group
    chat = item["chat"] = _gid(item.get("chat"))
    text, markup, slot, rec = item.get("text", ""), item.get("markup"), item.get("slot"), None
    if SIMPLE and str(item.get("idem") or "").startswith(("fq:", "fr:")) and _form_over(users.get(chat) or {}, item["idem"].split(":")[1]):
        return True  # "Did you press Submit?" waited in the queue, and that form is no longer open
    if item.get("ask") and not _ask_live(item):
        return True  # a swap question that was answered, cancelled or re-addressed while it waited
    if slot:
        with _req_lock:
            owner = _appr_index.get(item.get("aid"))
            rec = ((users.get(owner) or {}).get("approvals") or {}).get(item.get("aid") or "")
            state = ((rec or {}).get(slot) or {}).get("state")
            if not rec or (state != "open" and not item.get("edit")):
                return True
            text, markup = _slot_render(owner, item["aid"], rec, slot)
            if item.get("del") and state == "open":  # (its newer copy is below)
                text, markup = _NEWER_BELOW, _NO_BUTTONS
    if item.get("del") and _group_delete(chat, item["edit"]):
        with _req_lock:
            cur = rec.get(slot) or {}
            cur["posts"] = [p for p in cur.get("posts") or [] if p[1] != item["edit"]]
        return True
    if item.get("edit"):
        result = _gcall("editMessageText", {"chat_id": chat, "message_id": item["edit"], "parse_mode": "HTML",
                                            "text": _tag(text), "reply_markup": markup or {"inline_keyboard": []}})
        if _edit_retry(result):
            _note_refusal(item, result)
            return False
        return True
    text, markup = _reword(item, chat, text, markup)  # a volunteer: in the language they read NOW
    if markup:
        markup = _who_kb_gone(chat, markup)  # swap direct: they left "Who are you swapping with?" (e.g. by a Yes to somebody)
    markup = _lang_row(chat, markup)  # (a volunteer's chat only; worded when it goes out)
    for _ in range(2):
        payload = {"chat_id": chat, "text": _tag(text), "parse_mode": "HTML"}
        if markup:
            payload["reply_markup"] = markup
        if item.get("reply_to"):
            payload["reply_to_message_id"] = item["reply_to"]
            payload["allow_sending_without_reply"] = True
        # (v4 simple: only what THIS tap queued for the one who tapped; everybody else's news is a new message)
        result = (_tap_edit(chat, text, markup) if item.get("tap") == chat and not item.get("next") and not slot and not item.get("reply_to") else None) or _gcall("sendMessage", payload) or {}
        chat = item["chat"] = _gid(chat)
        if result.get("ok"):
            _out_note(chat, result)
            msg_id = (result.get("result") or {}).get("message_id")
            if slot:
                with _req_lock:
                    if msg_id and isinstance(rec.get(slot), dict):
                        rec[slot].setdefault("posts", []).append([chat, msg_id])
                        rec[slot]["out"] = True
            elif item.get("form_aid"):
                # A volunteer's form button of an approved swap (taken away if the tap is undone).
                with _req_lock:
                    owner = _appr_index.get(item["form_aid"])
                    appr = ((users.get(owner) or {}).get("approvals") or {}).get(item["form_aid"])
                    if isinstance(appr, dict) and msg_id:
                        appr.setdefault("form_msgs", []).append([chat, msg_id])
            if _is_chat_id(chat) and chat > 0:
                _note_sent(chat, result, markup, text)  # a private chat: vol's newest-message book-keeping
                _note_ask(chat, item.get("idem"), msg_id)
                _tag_screen(chat, item.get("tag"), msg_id)
            if item.get("ask"):
                asked = _find_trade(str(item["ask"]))
                if asked:
                    asked[2]["got"] = item.get("idem") or True  # the swap question is in their chat now
            return True
        new_id = (result.get("parameters") or {}).get("migrate_to_chat_id")
        if not new_id:
            _note_refusal(item, result)  # when it may be tried again (back-off; 403: a few times a day)
            return False
        for side, gid in list(SWAP_APPROVAL_CHATS.items()):
            if gid == chat:
                SWAP_APPROVAL_CHATS[side] = new_id
        chat = item["chat"] = new_id
    return False


def _note_ask(chat, key, mid) -> None:
    """v4 simple: "Did you press Submit?" goes away together with the form's screen when the result arrives."""
    kind, _, ref = str(key or "").partition(":")
    if not SIMPLE or kind not in ("fq", "fr", "nudge") or not mid:
        return
    with _req_lock:
        if kind == "nudge":  # "Yours is still waiting", with the form of a swap
            aid = ref.partition(":")[0]
            appr = ((users.get(_appr_index.get(aid)) or {}).get("approvals") or {}).get(aid)
            if isinstance(appr, dict):
                appr.setdefault("form_msgs", []).append([chat, mid])
            return
        rec = next((r for r in (users.get(chat) or {}).get("requests") or [] if r.get("ref") == ref), None)
        if rec is not None:
            rec.setdefault("_asks", []).append(mid)


_flush_lock = threading.RLock()
_flush_busy = False


def _queue_message(chat, text, markup=None, **extra) -> None:
    """A message that must go out exactly once even if the process dies now:
    queued here, written to disk by _flush_group_outbox before it is sent."""
    if getattr(_out, "mute", None) == chat and chat is not None:
        return
    box = getattr(_out, "box", None)
    if SIMPLE and isinstance(box, dict) and box.get("chat") == chat:
        extra["tap"] = chat
    with _req_lock:
        _group_outbox.append((chat, text, markup, extra))


# i18n (final review): a message for a VOLUNTEER that waits in the durable
# queue is stored as key + params ("say", and "rows" for its buttons) next to
# its text. It is worded when it goes out, in the language the volunteer reads
# THEN (they may have switched while it waited: Telegram down, a restart).
# The text stays in the entry: it is what an entry queued by the previous
# build has, and what is sent if the stored key can no longer be worded.
def _L(key, **kw) -> dict:
    """A text as data: an N()-marked key and its placeholders (strings, or
    more of these)."""
    return {"k": key, "a": kw}


def _L_shift(day, part) -> dict:
    return {"f": "shift", "a": [day, part]}


def _L_esc(spec) -> dict:
    return {"f": "esc", "a": [spec]}


def _L_take(take, instead="") -> dict:
    return {"f": "take", "a": [take, instead]}


def _L_old(text, near=None) -> dict:
    """A shift text stored by an earlier build, as data: read back and worded
    in the reader's language when it is sent (_old_words)."""
    return {"f": "old", "a": [str(text or ""), _old_near(near).isoformat()]}


def _L_req_shift(rec: dict):
    """_req_shift(rec) as data."""
    key = _PART_KEY.get(rec.get("part_of_day") or "")
    if key and rec.get("first") and rec.get("first") == rec.get("last"):
        try:
            return _L_shift(_fmt_date(datetime.date.fromisoformat(rec["first"])), key)
        except ValueError:
            pass
    return _L_old(rec.get("summary", ""), rec)


def _L_partner_shift(rec: dict):
    """_partner_shift_words(rec) as data."""
    if rec.get("partner_day") and rec.get("partner_part"):
        return _L_shift(rec["partner_day"], rec["partner_part"])
    return _L_old(rec.get("partner_shift") or "", rec)


def _say(spec) -> str:
    """Word a stored text in the current language."""
    if spec is None:
        return ""
    if isinstance(spec, str):
        return spec
    if isinstance(spec, (list, tuple)):
        return "".join(_say(part) for part in spec)
    if "k" in spec:
        return i18n.T_stored(spec["k"], **{name: _say(v) for name, v in (spec.get("a") or {}).items()})
    f, a = spec.get("f"), spec.get("a") or []
    if f == "shift":
        return _shift_text(a[0], a[1])
    if f == "esc":
        return _esc(_say(a[0]))
    if f == "take":
        return _take_words(a[0], a[1] if len(a) > 1 else "")
    if f == "old":
        return _old_words(a[0], a[1] if len(a) > 1 else None)
    if f == "result":
        return _result_say(*a)
    if f == "recwhen":  # r5 vol: a request's dates, for the form clock's questions
        return _recwhen_say(*a)
    if f == "nf":
        return _nf_say(*a)
    if f == "canttake":
        return _cant_take_say(*a)
    if f == "todo":
        with use_lang("en"):  # the coordinators' group
            return todo_message(a[0], a[1] if len(a) > 1 else "todo") + (f"\n{a[2]}" if len(a) > 2 and a[2] else "")
    raise ValueError(f"unknown stored text {f!r}")


def _say_kb(rows, chat=None):
    """Stored buttons -> a keyboard in the current language. A list of rows
    of [label, callback data] / {"t": label, "url": link}, or one of the
    fixed keyboards by name."""
    if rows is None:
        return None
    if isinstance(rows, dict):
        f, a = rows.get("f"), rows.get("a") or []
        if f == "form":
            return _form_markup(a[0], a[1] if len(a) > 1 else None)
        if f == "menu":
            return _menu_kb()
        if f == "todo":
            return todo_markup(a[0], a[1] if len(a) > 1 else "todo")  # r5 group: one Show button per open item
        if f == "result":
            rec = next((r for r in (users.get(chat) or {}).get("requests") or [] if r.get("ref") == a[0]), None)
            return result_markup(rec) if rec is not None else _menu_kb()
        raise ValueError(f"unknown stored keyboard {f!r}")
    out = []
    for row in rows:
        out.append([{"text": _say(b["t"]), "url": b["url"]} if isinstance(b, dict)
                    else {"text": _say(b[0]), "callback_data": b[1]} for b in row])
    return {"inline_keyboard": out}


_L_MENU_ROW = [[[_L(N("🏠 Menu")), "latest:menu:"]]]   # one row, one button: [label, callback data]


def _result_say(chat, ref, kind, status, picked=None, email="") -> str:
    """A flow result's message, worded now from the request it is about."""
    rec = next((r for r in (users.get(chat) or {}).get("requests") or [] if r.get("ref") == ref), None)
    if rec is None:
        raise KeyError("the request of a queued result is gone")
    return _result_words(rec, kind, status, picked, email)


def _swap_is_off(rec: dict) -> bool:
    """The form came in, but the swap was cancelled (by either of them), or the coordinator's tap was undone."""
    with _req_lock:
        hit = _swap_appr(rec)
        if hit is None:
            return False
        owner, _aid, appr, key = hit
        me = next((p["name"] for p in _swap_people(owner, appr) if p["key"] == key), None)
        return appr.get("status") != "approved" or bool(appr.get("back") and (appr["back"] != me or SIMPLE and not rec.get("undoes")))


def _left_by_hand(rec: dict) -> bool:
    """The flow could not write this swap on the schedule ("needs review", 0 rows), or never answered (hand)."""
    return (rec.get("status") == "review" and not _rows_changed(rec)) or (bool(rec.get("hand")) and rec.get("status") == "sent")


def _off_untouched(rec: dict) -> bool:
    """A swap that is off, and its form changed nothing on the schedule: there is nothing to cancel, nothing to list."""
    return SIMPLE and rec.get("kind") == "absence" and bool(rec.get("swap_aid")) and _left_by_hand(rec) and _swap_is_off(rec) and _on_schedule(rec) == "no"


def _by_hand(rec: dict) -> bool:
    """v4 simple: an approved swap whose form came back, but the schedule was NOT changed by it: a coordinator still has to
    mark it (their TO DO says so). Until they tap Done nobody is told "Your swap is done" and it is not in My absences."""
    if not SIMPLE or rec.get("kind") != "absence" or not rec.get("swap_aid") or not _left_by_hand(rec):
        return False
    with _req_lock:
        hit = _swap_appr(rec)
        form = ((hit[2].get("forms") or {}).get(hit[3]) or {}) if hit is not None else {}  # (none: there is no row to mark, nothing to wait for)
        return hit is not None and hit[2].get("status") == "approved" and (hit[2].get("todo") or {}).get("state") != "done" and not form.get("ok") and not form.get("none")


def _swaps_half(u: dict) -> list:
    """v4 simple: approved swaps with nothing to tap that are not on the schedule yet: the form is on its way, was handed
    to the coordinators, or a coordinator marks it by hand. On the menu, so that a swap is always in one of the two places."""
    today, out = _today(), {}
    for r in u.get("requests") or []:
        last = _rec_dates(r)[1] if r.get("swap_aid") and r.get("kind") == "absence" else None
        if last is None or last < today or r.get("swap_off") or r.get("superseded") or r.get("gone") or _coming_after_all(u, r):
            continue
        if (r.get("auto") and r.get("status") == "sent" and not r.get("rid") and not r.get("hand")) or _by_hand(r):
            out[r["swap_aid"]] = r
    return [r for aid, r in out.items() if not _swap_is_off(r)]


def _result_words(rec: dict, kind: str, status: str, picked=None, email: str = "") -> str:
    """The whole result message in the current language. picked: what the
    volunteer first chose in the chat when the form says something else
    ([first, last, part, time]); email: the masked address a copy goes to."""
    text = result_text(kind, status, _summary_words(rec, kind), _rows_changed(rec))
    swap = SIMPLE and kind == "absence" and rec.get("swap")
    if SIMPLE and kind == "absence" and (rec.get("sum") or {}).get("p", rec.get("part_of_day")) == PART_LABELS["after"]:
        text = T("✅ <b>Got it.</b> You will come later: {when}.",
                 when=html.escape(_summary_words(rec, kind), quote=False))
    if SIMPLE and kind == "back_in":
        words = html.escape(_summary_words(rec, kind), quote=False)
        if _of_swap(rec):
            text = _req_come(rec, T_dyn(_S_CANCELLED))
        elif rec.get("change") and not rec.get("step2_started"):
            text = (T("✅ <b>Got it.</b> Cancelled: {when}.", when=words) + "\n"
                    + T("👉 Now tap <b>{button}</b>.", button=T_dyn(REPORT_NEW)))
        else:  # (one of those days is also in another absence: that one still counts)
            v = users.get(_ref_index.get(rec.get("ref"))) or {}
            still = [r for r in [_still_away(v, x) for x in _live_off(v, rec)] + ([x for x in _approved_unsent(v) if _own(v, x, rec)] if NO_FORM else []) if _halves(r) & _halves(rec)]
            if still and _halves(rec) <= set().union(*map(_halves, still)):  # (all of it: "You can come" would not be true)
                text = T("✅ <b>Got it.</b> Cancelled: {when}.", when=words)
            text += "".join("\n" + _still_note(r) for r in still)
    if swap and status == "NeedsReview" and _off_untouched(rec):
        text = _req_come(rec, T_dyn(_S_CANCELLED))
    elif swap and _swap_is_off(rec):
        text += "\n" + T("⚠️ <b>But this swap is not approved any more.</b> If you can come, tap ↩️ I can come after all.")
    elif swap:
        hand = _by_hand(rec)
        text = ((T_dyn(LEAD_SIMPLE) if hand else T("✅ <b>Got it. Your swap is done.</b>")) + "\n"
                + T("🔴 You give up: {shift}", shift=html.escape(_summary_words(rec, kind), quote=False)) + "\n"
                + T("🟢 You take: {shift}", shift=html.escape(_take_words(rec.get("swap_take"), rec["swap"], rec), quote=False)))
    if picked and not SIMPLE:
        try:
            was = _form_summary(kind, datetime.date.fromisoformat(picked[0]), datetime.date.fromisoformat(picked[1]),
                                picked[2] or "", picked[3] or "")
        except (TypeError, ValueError, IndexError):
            was = _old_words(picked[4]) if len(picked) > 4 else ""
        if was:
            text += "\n" + T("<i>(You changed it on the form. You first picked {when}.)</i>", when=html.escape(was, quote=False))
    if kind == "absence" and rec.get("swap") and not swap:
        text += "\n" + T("🔁 Instead: {shift}. A coordinator will confirm your new shift.",
                         shift=html.escape(_take_words(rec.get("swap_take"), rec["swap"], rec), quote=False))
    text += _name_line(rec)
    if email:
        text += "\n" + T("📧 A copy is on its way to {email}.", email=html.escape(email, quote=False))
    return text


def _queue_say(chat, spec, rows=None, **extra) -> None:
    """_queue_message for a volunteer: queued as key + params AND as text
    (worded now, in the language they read now)."""
    with use_lang(lang_for(chat)):
        text, markup = _say(spec), _say_kb(rows, chat)
    _queue_message(chat, text, markup, say=spec, rows=rows, **extra)


# ---- open items 5: a refused send is kept, and tried again with back-off ---------
# What Telegram's answer to a sendMessage means for a message that matters:
#   {} (no answer: network error, time-out, 5xx without a body), 5xx, 429
#        -> try again: after retry_after when Telegram names one, else after
#           30 s, 1 min, 2 min ... (at most 30 min apart), for DIRECT_KEEP (24 h);
#   403 (the volunteer blocked the bot, or the bot is not in the group)
#        -> try again after 1 h, 2 h, 4 h, then every 6 h, for OUTBOX_KEEP (7 days);
#   400 / 404 and the like (the message or the chat is wrong): trying again
#        cannot help -> a direct send is not queued; an entry already in the
#        queue is kept as before, with the same back-off as a network error;
#   ok false without an error code (not something Telegram sends): as before,
#        tried again at the next opportunity.
DIRECT_KEEP = datetime.timedelta(hours=24)
RETRY_FIRST_SECONDS = 30
RETRY_MAX_SECONDS = 30 * 60
BLOCKED_FIRST_SECONDS = 3600
BLOCKED_MAX_SECONDS = 6 * 3600
RETRY_AFTER_MAX_SECONDS = 3600
OUTBOX_TICK_SECONDS = 20


def _refusal(result, tries: int = 1) -> "dict | None":
    """None when Telegram accepted the message; else what to do about it:
    {"delay": seconds until the next try, "blocked": 403, "final": trying
    again cannot help}."""
    if isinstance(result, dict) and result.get("ok"):
        return None
    step = min(RETRY_FIRST_SECONDS * 2 ** max(min(tries, 12) - 1, 0), RETRY_MAX_SECONDS)
    if not isinstance(result, dict) or not result:
        return {"delay": step}
    code = result.get("error_code")
    if not isinstance(code, int):
        return {"delay": 0}
    if code == 429:
        try:
            wait = int((result.get("parameters") or {}).get("retry_after") or 0)
        except (TypeError, ValueError):
            wait = 0
        return {"delay": min(max(wait + 1, 1), RETRY_AFTER_MAX_SECONDS) if wait > 0 else step}
    if code == 403:
        return {"delay": min(BLOCKED_FIRST_SECONDS * 2 ** max(min(tries, 6) - 1, 0), BLOCKED_MAX_SECONDS), "blocked": True}
    if code >= 500:
        return {"delay": step}
    return {"delay": step, "final": True}


def _note_refusal(item: dict, result) -> dict:
    """A queued entry was refused: count the try and set when the next one
    may be made (kept on the entry, so it is saved with it)."""
    item["tries"] = tries = int(item.get("tries") or 0) + 1
    why = _refusal(result, tries) or {"delay": 0}
    if why.get("blocked"):
        item["blocked"] = True  # kept for OUTBOX_KEEP (a week), tried a few times a day
    if why["delay"] > 0:
        item["next"] = (_utcnow() + datetime.timedelta(seconds=why["delay"])).isoformat(timespec="seconds")
    else:
        item.pop("next", None)
    return why


def _key_done(key) -> bool:
    """This message (by its idempotency key) is already waiting in the queue:
    it must not be queued, or sent ahead of itself, a second time. (That it
    is not SENT twice once it is out is the caller's own state: a result's
    "seen" statuses, a swap's "nudged", a group's "sum_day" / "rem_at".)"""
    if not key:
        return False
    with _req_lock:
        return (any(i.get("idem") == key for i in _group_pending)
                or any(len(i) > 3 and isinstance(i[3], dict) and i[3].get("idem") == key for i in _group_outbox))


def _tell(chat, spec=None, rows=None, key=None, text=None, markup=None, replaces=None, **extra) -> bool:
    """A message that matters, for somebody who is not at the phone right now
    (a form's result, a nudge, the other volunteer's answer, a reminder for
    the coordinators). Sent now when nothing is waiting for that chat. When
    Telegram refuses it for a reason that can pass (see _refusal), or when
    older messages for the chat are still waiting, it joins the durable
    queue: saved, retried with back-off, in order per chat, worded in the
    reader's language when it goes out. `key` names the message: the same
    key is never sent or queued twice. spec / rows: the message as data
    (_L ...); text / markup: its wording now, when the caller has it already.
    replaces: a key prefix -- an older entry for this chat whose key starts
    with it and that still waits is dropped (yesterday's summary is not sent
    next to today's). quiet=True (kept on the entry): never delivered during
    the night hours. True when it went out now."""
    if _key_done(key):
        return False
    if text is None:
        with use_lang(lang_for(chat)):
            text, markup = _say(spec), _say_kb(rows, chat)
    with _req_lock:
        waiting = (any(i.get("chat") == chat for i in _group_pending)
                   or any(i and i[0] == chat for i in _group_outbox))
    item = dict(extra, chat=chat, text=text, markup=markup, ttl=int(DIRECT_KEEP.total_seconds() // 3600),
                at=_utcnow().isoformat(timespec="seconds"))
    if spec is not None:
        item["say"], item["rows"] = spec, rows
    if key:
        item["idem"] = key
    if not waiting:
        result = _send_now(chat, text, markup)
        why = _refusal(result)
        if why is None:
            _note_ask(chat, key, (result.get("result") or {}).get("message_id") if isinstance(result.get("result"), dict) else None)
            _tag_screen(chat, item.get("tag"), (result.get("result") or {}).get("message_id") if isinstance(result.get("result"), dict) else None)
            return True
        if why.get("final"):
            logger.error("A message was refused for good (HTTP %s); not kept for a retry", result.get("error_code"))
            return False
        _note_refusal(item, result)
    with _req_lock:
        if replaces:
            _group_pending[:] = [i for i in _group_pending
                                 if not (i.get("chat") == chat and str(i.get("idem") or "").startswith(replaces))]
        _group_pending.append(item)
    logger.warning("A message could not be delivered now; kept and tried again later")
    save_users(sync=True)
    if waiting:
        _flush_group_outbox()  # (behind the older ones for this chat: the order is kept)
    return False


def _outbox_due(now=None) -> bool:
    """Something in the queue may be tried now."""
    now = now or _utcnow()
    with _req_lock:
        if _group_outbox:
            return True
        for item in _group_pending:
            if item.get("quiet") and _quiet_hours(now):
                continue
            nxt = _when(item.get("next"))
            if nxt is None or nxt <= now:
                return True
    return False


FORMS_A_ROUND = 10


def _on_its_own(clock, *a, **kw):
    """One clock that fails never stops the others (nor the bot)."""
    try:
        return clock(*a, **kw)
    except Exception:  # noqa: BLE001
        logger.exception("%s failed", getattr(clock, "__name__", "A clock"))
        return False


def _forms_round() -> None:
    """Everything that is due, the forms one after the other (ten swaps approved in the same minute do not wait for ten
    rounds), and in between whatever somebody is waiting for."""
    for _ in range(FORMS_A_ROUND):
        _on_its_own(_hold_tick)
        more = [_on_its_own(_auto_tick), _on_its_own(_add_tick)]
        if _on_its_own(_outbox_due):
            _on_its_own(_flush_group_outbox)
        if not any(more):
            break


def outbox_loop() -> None:
    """The retry clock: every OUTBOX_TICK_SECONDS, send what is due."""
    while True:
        time.sleep(OUTBOX_TICK_SECONDS)
        _forms_round()
        _on_its_own(_nf_clock)


def _reword(item: dict, chat, text, markup):
    """(text, keyboard) of a queued entry as it is sent NOW to a volunteer
    (or, for the coordinators' list of open items, to their group)."""
    say = item.get("say")
    if say is None or not ((_is_chat_id(chat) and chat > 0) or (isinstance(say, dict) and say.get("f") == "todo")):
        return text, markup
    try:
        with use_lang(lang_for(chat)):
            new_text = _say(item["say"])
            new_markup = _say_kb(item.get("rows"), chat) if item.get("rows") is not None else markup
        if isinstance(item.get("rows"), dict) and item["rows"].get("f") == "todo" and not new_markup:
            new_markup = None  # nothing is open any more: no buttons
        return (new_text or text), new_markup
    except Exception:  # noqa: BLE001 -- never lose the message: send it as it was worded when queued
        logger.exception("A queued message could not be worded again; sent as it was queued")
        return text, markup


def _flush_group_outbox() -> None:
    """Send what is queued, oldest first. A note that cannot be delivered is
    kept (and saved) and tried again on the next flow result, the next
    contact with the group or the retry clock (outbox_loop), for up to a week
    (a direct send that was refused: 24 hours, a week when the bot is
    blocked). An entry that was refused waits out its back-off ("next") and,
    meanwhile, so does everything behind it for the same chat.

    r3 integration: what is about to be sent is on disk BEFORE the first
    Telegram call (together with the state that caused it), and each note is
    taken off the disk as soon as it is out. A restart in the middle sends
    the rest (resume_after_restart) and never sends one twice."""
    global _flush_busy
    with _flush_lock:
        if _flush_busy:
            return  # called from inside a delivery: the loop below picks up what was queued
        _flush_busy = True
        try:
            while True:
                now = _utcnow()
                with _req_lock:
                    fresh = [dict(i[3] if len(i) > 3 else {}, chat=i[0], text=i[1], markup=i[2] if len(i) > 2 else None,
                                  at=now.isoformat(timespec="seconds")) for i in _group_outbox]
                    _group_outbox.clear()
                    items = list(_group_pending) + fresh
                    _group_pending[:] = items
                if not items:
                    return
                if fresh:
                    save_users(sync=True)
                down, changed = set(), False
                for item in items:
                    try:
                        age = now - datetime.datetime.fromisoformat(item.get("at", ""))
                    except (TypeError, ValueError):
                        age = datetime.timedelta(0)
                    keep = OUTBOX_KEEP
                    if item.get("ttl") and not item.get("blocked"):
                        try:
                            keep = min(OUTBOX_KEEP, datetime.timedelta(hours=float(item["ttl"])))
                        except (TypeError, ValueError):
                            pass
                    if age <= keep and item.get("quiet") and _quiet_hours(now):
                        continue  # a reminder never goes out at night (and does not hold up what is behind it)
                    if age <= keep:
                        wait = _when(item.get("next")) if isinstance(item.get("next"), str) else None
                        if item.get("chat") in down or (wait is not None and now < wait) or not _deliver_note(item):
                            down.add(item.get("chat"))  # keep the order within one chat
                            continue
                    with _req_lock:
                        _group_pending[:] = [x for x in _group_pending if x is not item]
                    changed = True
                    if fresh:
                        save_users(sync=True)  # it is out: a restart must not send it again
                with _req_lock:
                    left = len(_group_pending)
                    del _group_pending[:-OUTBOX_MAX]
                    more = bool(_group_outbox)
                if left:
                    logger.warning("%d note(s) could not be delivered; kept for a retry", left)
                if changed and not fresh:
                    save_users(sync=False)
                if not more:
                    return
        finally:
            _flush_busy = False


def _record_result(reqs: list, rec: dict, status: str, payload: dict, picked=None) -> "str | None":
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
    rec["none"], rec["why"] = _no_such_shift(payload), _why_not(payload, kind) or _name_unknown(payload)
    _absence_after_result(reqs, rec)
    if kind == "back_in" and status == "Applied" and rec.get("cancels"):
        target = next((r for r in reqs if r.get("ref") == rec["cancels"]), None)
        if target is not None and target.get("kind") == "absence":
            target["status"] = "cancelled"
    if kind == "absence":
        _note_none(users.get(_ref_index.get(rec.get("ref"))), rec, payload, status)
    # (also when nothing changed: the row may still carry the note of the other absence as "Still out")
    if kind == "back_in" and status != "Pending" and not _no_shift(payload, kind, status):
        _mark_again(users.get(_ref_index.get(rec.get("ref"))), _halves(rec), rec)
    _queue_group_note(reqs, rec, kind, status)
    if kind == "back_in" and status == "Applied" and rec.get("cancels"):
        _still_answered(next((r for r in reqs if r.get("ref") == rec["cancels"]), {}))
    _tell_not_written(reqs, rec, kind, payload)
    if SIMPLE:
        _by_hand_review()  # (a trip that was made shorter: the post names the days that are left)
    return _result_words(rec, kind, status, picked)


def _why_not(payload: dict, kind: str) -> str:
    """Why the flow did not write (all of) this on the schedule, in words for the coordinators; "" = nothing for them to do
    (written, or this person is simply not on the schedule on those days). note: from flow v14 on."""
    note = str(payload.get("note") or "").upper()
    # (Applied: every day was found. What could not be opened then is a file they are not in: the other side's, or next month's)
    if note.startswith("NOT WRITTEN") and _normalize_status(payload.get("status")) != "Applied":
        return "The bot could not open the schedule."
    if "AMBIGUOUS" in note or "SIMILAR ROW NOT WRITTEN" in note:
        return "The name and phone number don't match the schedule."
    # (also when other shifts were put back: these ones still say No)
    if kind == "back_in" and any(w in note for w in ("NO BOT ABSENCE ON ROW", "ROW CHANGED SINCE ABSENCE", "WAS ALREADY OUT")):
        return "They were marked off by hand."
    if "FORMULA CELL" in note:
        return "The bot could not change the schedule."
    if payload.get("rows"):
        return ""
    if any(w in note for w in ("FORMULA CELL", "SHEET SKIPPED", "NO SHEETS")):
        return "The bot could not change the schedule."
    return ""


def _no_such_shift(payload: dict) -> bool:
    """The volunteer is on the schedule, but not on that day (or nobody is): there is no row to mark off, or to put back."""
    note = str(payload.get("note") or "").upper()
    return not payload.get("rows") and any(w in note for w in ("NOT ROSTERED ON THOSE DATES", "NO SHIFTS THAT DAY")) and not any(
        w in note for w in ("NOT WRITTEN", "AMBIGUOUS", "SIMILAR ROW", "FORMULA CELL", "SHEET SKIPPED", "NO SHEETS", "NOTHING TO UNDO"))


def _name_unknown(payload: dict) -> str:
    note = str(payload.get("note") or "").upper()
    if payload.get("rows"):
        return "The schedule has another phone number for them, or none." if "NAME-ONLY MATCH" in note else ""
    return "The bot can't find their name on the schedule." if "NOT IN THIS SCHEDULE" in note else ""


def _only_the_name(payload: dict, kind: str) -> bool:
    """Written, and the only remark is how the name is spelled on the schedule ("Jay" for Jayesh; the script checks the first name
    itself): nothing to look at. A cancel found by the name alone put back a row with the bot's own note: the right one."""
    note = str(payload.get("note") or "").upper()
    if "NAME" not in note or not _rows_changed(payload):
        return False
    for w in ("NAME MISMATCH", "DATES OUTSIDE THIS WORKBOOK", "DATE NOT IN THIS WORKBOOK", "+") + (("NAME-ONLY MATCH",) if kind == "back_in" else ()):
        note = note.replace(w, "")
    return not note.strip()


def _still_away(u: dict, rec: dict) -> dict:
    """The absence without the days at its beginning or end that they said since they can come (that cancel is on its way)."""
    first, last = _rec_dates(rec)
    one = datetime.timedelta(days=1)
    for b in u.get("requests") or []:
        if b.get("kind") == "back_in" and b.get("trims") == rec.get("ref") and _nf_on(b) and b.get("status") in ("opened", "sent", "review") and first and first != last:
            f, l = _rec_dates(b)
            if f and f <= first <= l < last:
                first = l + one
            elif f and first < f <= last <= l:
                last = f - one
    return dict(rec, first=first.isoformat(), last=last.isoformat()) if first else rec


@english
def _by_hand_item(u: dict, rec: dict, check: bool, why: str) -> dict:
    back = rec.get("kind") == "back_in"
    asked = _not_off(u, rec) if back else _still_away(u, rec)
    say = _g_item(u, asked, "check" if check else "mark")
    say["lines"] = [why] + say["lines"]
    if back:  # (a day that is also in another absence)
        say["lines"] += [f"Leave them off {_g_words(_rec_when(r))}." for r in _live_off(u, rec) if r.get("ref") != rec.get("trims") and _halves(r) & _halves(asked)]
    return say


def _tell_not_written(reqs: list, rec: dict, kind: str, payload: dict) -> None:
    """Owner, Dec 26: an absence (or its cancel) that the flow could not write goes to the coordinators' group, not only into
    the flow's email. Swaps have their own post. Caller holds _req_lock."""
    target = next((r for r in reqs if kind == "back_in" and r.get("ref") in (rec.get("cancels"), rec.get("trims"))), None) or {}
    if not SIMPLE or rec.get("swap_aid") or rec.get("swap_group") or target.get("swap_aid") or target.get("swap_group"):
        return
    key, why, u = f"by-hand:{rec.get('ref')}", _why_not(payload, kind), users.get(_ref_index.get(rec.get("ref")))
    if why and rec.get("hand"):
        return  # (no answer for a long time, "CHECK: ...?", and a coordinator did it: not asked a second time)
    stuck = (not why and kind == "back_in" and u is not None and "ANOTHER ABSENCE ON ROW" in str(payload.get("note") or "").upper()
             and not _halves(rec) & set().union(*(_halves(r) for r in _live_off(u, rec)))  # (an old note, e.g. of a cancel that never arrived)
             # (the other absence is being cancelled too, that form is on its way: its own answer says whether a note is left)
             and not _halves(rec) & set().union(*(_halves(b) for b in reqs if b is not rec and b.get("kind") == "back_in" and _own(u, b, rec) and _nf_on(b) and not (b.get("fc") or {}).get("esc"))))
    if stuck:
        why = "The schedule still shows another absence."
    if not why:
        _group_todo_close(key, "It is on the schedule now.")
    elif u is not None and (_rec_dates(rec)[1] or _today()) >= _today():
        # (the absence itself changed nothing on the schedule, and nobody marked it by hand: they may be on it already)
        never = target.get("status") == "review" and not _rows_changed(target) and "by hand" not in why and not any(
            it.get("key") == f"by-hand:{target.get('ref')}" and it.get("state") == "done" for it in _cs("items").values() if isinstance(it, dict))
        check = stuck or bool(payload.get("rows")) or never
        say = _by_hand_item(u, rec, check, why)
        if _group_todo(_then(u, rec).get("side"), say["title"], say["lines"], key, say):
            rec["by_hand"] = {"check": check, "why": why}


def _by_hand_review() -> None:
    """The volunteer said something new since: those posts say what is still to do, or go. Caller holds _req_lock."""
    for it in list(_cs("items").values()):
        ref = str(it.get("key")).partition(":")[2] if isinstance(it, dict) and it.get("state") == "open" and str(it.get("key")).startswith("by-hand:") else None
        u = users.get(_ref_index.get(ref)) if ref else None
        rec = next((r for r in (u or {}).get("requests") or [] if r.get("ref") == ref), None)
        if rec is None:
            continue
        live, back = _live_off(u, rec), rec.get("kind") == "back_in"
        if back and _halves(rec) <= set().union(*(_halves(r) for r in live if r.get("ref") != rec.get("trims"))):
            _nf_by_hand(ref, True)
            _group_todo_close(it["key"], "They can't come after all.")
        elif back and any(x is not rec and x.get("kind") == "back_in" and x.get("status") == "applied" and _rows_changed(x) and _halves(rec) <= _halves(x)
                          and str((x.get("nf") or {}).get("at") or "") >= str((rec.get("nf") or {}).get("at") or "9") for x in u["requests"]):
            _group_todo_close(it["key"], "It is on the schedule now.")  # (a later cancel put all of these days back)
        elif not back and not any(r is rec for r in live):
            _group_todo_close(it["key"], "They can come after all.")
        elif not back and _halves(rec) <= set().union(*(_halves(r) for r in live if r is not rec and r.get("status") == "applied" and r.get("created", "") > rec.get("created", ""))):
            _group_todo_close(it["key"], "It is on the schedule now.")
        else:
            was = rec.get("by_hand") or {}
            say = _by_hand_item(u, rec, bool(was.get("check")), str(was.get("why") or ""))
            if (say["title"], say["lines"]) != (it.get("title"), it.get("lines")):
                it.update({k: say[k] for k in ("title", "lines", "who", "short", "done", "half", "day")})
                for g, m in [p for p in it.get("posts") or [] if p and len(p) == 2 and p[1] and p[1] is not True]:
                    _group_outbox.append((g, "", None, {"gitem": it["id"], "edit": m}))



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


def _email_parts(u: dict, rec: dict, status: str) -> "dict | None":
    """Subject / text / html of the confirmation email, in the volunteer's
    language: emailtpl gets lang= and the summary (and the swap's new shift)
    already worded in that language. An emailtpl.py that does not know lang
    (the file of an earlier build), or that fails with it, is called the old
    way: English words, no lang. None when no email can be built."""
    lang = u.get("lang") if GUJARATI_ENABLED and u.get("lang") in i18n.LANGS else "en"
    kind = rec.get("kind") or "absence"
    base = dict(first_name=_then(u, rec).get("first_name", ""), kind=kind, status=status, approved_by=None, env_label=ENV_LABEL)
    english_words = dict(summary=rec.get("summary", ""), swap=rec.get("swap") or None)
    words = english_words
    if lang != "en":
        try:
            with use_lang(lang):
                words = dict(summary=_summary_words(rec, kind),
                             swap=_take_words(rec.get("swap_take"), rec["swap"], rec) if rec.get("swap") else None)
        except Exception:  # noqa: BLE001
            logger.exception("Email: the summary could not be worded in the volunteer's language")
            lang, words = "en", english_words
    try:
        parts = emailtpl.render_confirmation(lang=lang, **base, **words)
        if isinstance(parts, dict) and all(isinstance(parts.get(k), str) and parts.get(k) for k in ("subject", "text", "html")):
            return parts
        logger.error("Email: emailtpl returned no usable message with lang=; building it without")
    except TypeError:
        pass  # an emailtpl.py without lang= (the old file): English, as before
    except Exception:  # noqa: BLE001
        logger.exception("Email: emailtpl failed with lang=; building it without")
    try:
        return emailtpl.render_confirmation(**base, **english_words)
    except Exception:  # noqa: BLE001
        logger.exception("Email: could not build the message")
        return None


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
    parts = _email_parts(u, rec, status)
    if parts is None:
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
    given = str(payload.get("phone") or "").strip()
    full = _digits(given)
    if 10 <= len(full) <= 15:
        return lambda u: _digits(u.get("phone"))[-10:] == full[-10:]
    if given:
        # A phone was written on the form but it is not a whole number: it
        # matches nobody (never a guess from its last 4 digits).
        return lambda u: False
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


def _picked_words(rec: dict, kind: str) -> str:
    """What the volunteer picked in the chat, worded today (weekday, and the
    year when it is not this year) from the request's own dates."""
    f, l = _rec_dates(rec)
    if f is None:
        return _old_words(rec.get("summary", ""), rec)
    return _form_summary(kind, f, l, rec.get("part_of_day", ""), rec.get("time_text", ""))


def _rid_seen(rid: str):
    """(chat_id, user, request) already holding this response id, else None."""
    for chat_id, u in users.items():
        for r in u.get("requests") or []:
            if r.get("rid") == rid:
                return chat_id, u, r
    return None


def _already_answered(u: dict, kind, first, last, part) -> bool:
    """These exact dates (and part of day) are already on a request of this
    volunteer that has its form response: the same form was submitted again.
    That is not "changed the date on the form" of another, newer request."""
    return any(
        r.get("kind") == kind and r.get("rid")
        and r.get("first") == first.isoformat() and r.get("last") == last.isoformat()
        and (not part or not r.get("part_of_day") or r.get("part_of_day") == part)
        for r in u.get("requests") or [])


def _sent_as(url: str) -> list:
    """The phone number and first name on a form the bot sent: its result carries these, also when the volunteer has
    changed their details since."""
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url or "").query))
    return [_digits(q.get(FIELD_IDS["phone"]))[-10:], q.get(FIELD_IDS["first_name"], "")]


def _is_from(payload: dict, is_owner, u: dict, *sent) -> bool:
    """Does this result belong to this volunteer? sent: the bot's own notes about the form (nf / auto / job); with them the
    name counts too: one phone number in a family, and the other one may have used the form on the web."""
    who = next((x["as"] for x in sent if x and x.get("as")), None)
    given = f"{payload.get('fn') or ''} {payload.get('ln') or ''}".lower().split()
    if who is None:  # (a form they opened themselves: the same person, however they spelled it)
        first = str(u.get("first_name") or "").lower().split()
        return is_owner(u) and (not given or not first or any(a[:3] == b[:3] for a in given for b in first))
    name = str(who[1]).lower().split()
    return is_owner({"phone": who[0]}) and (not given or not name or bool(set(given) & set(name)))


def _by_bot(r: dict) -> bool:
    """The bot sends (or sent) this form itself: nobody can have changed the day on it."""
    return _nf_said(r) or _nf_ask(r) or (r.get("auto") or {}).get("s") in ("wait", "sent")


def _in_order(req: dict, back: dict) -> bool:
    """The bot sent the cancel after the entry it cancels, and the flow has written the cancel: it takes them in that order,
    only the answers changed places. Nothing to look at."""
    return NO_FORM and back.get("status") == "applied" and (back.get("nf") or {}).get("at", "") >= ((req.get("auto") or {}).get("at") or "9")


def _late_off(u: dict, first, last, part: str) -> None:
    """An approved swap was cancelled and the cancel came back first; only now the form the bot had sent for it was put on
    the schedule: they may stand there as off although they come. The coordinators look, once. Caller holds _req_lock."""
    reqs = u.get("requests") or []
    for r in reqs:
        if (r.get("kind") == "absence" and r.get("swap_aid") and r.get("status") == "cancelled" and not r.get("rid") and (r.get("auto") or {}).get("s") == "sent"
                and r.get("first") == first.isoformat() and r.get("last") == last.isoformat() and last >= _today()
                and (not part or not r.get("part_of_day") or r.get("part_of_day") == part) and not r.get("late_told")):
            back = next((x for x in reversed(reqs) if x.get("kind") == "back_in" and x.get("cancels") == r.get("ref")), None)
            if back is not None:
                r["late_told"] = True
                if not _in_order(r, back):
                    say = _g_item(u, back, "check")
                    _group_todo(_then(u, back).get("side"), say["title"], say["lines"], f"form-missing:{back['ref']}", say)
            return


@english
def apply_phone_result(payload: dict) -> bool:
    if payload.get("kind") in ("add", "drop"):
        return _job_result(payload)
    if len(_digits(payload.get("phone"))) < 10:
        payload = {**payload, "email": ""}  # four digits do not prove who this is: nothing is sent to an address, or kept, on that
    is_owner = _phone_match(payload)
    rid = str(payload.get("rid") or "").strip()
    kind = str(payload.get("kind") or "").strip()
    status = _normalize_status(payload.get("status"))
    if status == "NeedsReview" and _only_the_name(payload, kind):
        status = "Applied"
    first = _parse_form_date(payload.get("first"))
    last = _parse_form_date(payload.get("last")) or first
    if (is_owner is None or not _RSS_RID_RE.fullmatch(rid)
            or kind not in _RSS_KINDS or not status or not first or last < first):
        logger.info("Phone-matched result ignored: invalid input")
        return False
    part = str(payload.get("part") or "").strip()
    time_text = str(payload.get("time") or "").strip()
    when = _utcnow()
    picked = None
    with _req_lock:
        hit = _rid_seen(rid)
        if hit is not None:
            # Same form response again: only a new status may go through.
            chat_id, u, rec = hit
            if (not _is_from(payload, is_owner, _then(u, rec), rec.get("nf"), rec.get("auto")) or (rec.get("kind") or kind) != kind
                    or rec.get("first") != first.isoformat() or rec.get("last") != last.isoformat()):
                # Same response id, but not the phone / kind / dates of the request it belongs to.
                logger.info("Phone-matched result: repeated response id does not match its request; ignored")
                return False
            with use_lang(lang_for(chat_id)):
                text = _record_result(u.get("requests") or [], rec, status, payload)
        else:
            if kind == "absence" and _again_result(is_owner, payload, rid, status, first, last, part):
                return False  # (nothing new for them)
            by_user = {}
            owners = []
            for chat_id, u in users.items():
                if is_owner(u):
                    owners.append(chat_id)
                for r in u.get("requests") or []:
                    if not _is_from(payload, is_owner, _then(u, r), r.get("nf"), r.get("auto")):
                        continue
                    created = _created(r)
                    if (r.get("kind") != kind or r.get("rid") or r.get("status") not in ("opened", "sent")
                            or created is None or abs(when - created) > MATCH_WINDOW and not (
                                SIMPLE and any(x is r for x in unsent_forms(u)))):  # (still on their menu: still theirs to send)
                        continue
                    if (r.get("nf") or {}).get("s") == "wait" and not r["nf"].get("n"):
                        continue  # confirmed, but the bot has not sent it yet: that answer is another form's
                    by_user.setdefault(chat_id, []).append(r)
            owners = owners or [c for c, u in users.items() if any(is_owner(_then(u, r)) for r in u.get("requests") or [])]  # (another number since)
            _swap_late_candidates(by_user, lambda u, r: _is_from(payload, is_owner, _then(u, r), r.get("nf"), r.get("auto")), kind, first, last, when)  # approved swaps: 7 days, exact date
            same = {c: [r for r in rs if r.get("first") == first.isoformat() and r.get("last") == last.isoformat()]
                    for c, rs in by_user.items()}
            same = {c: rs for c, rs in same.items() if rs}
            flipped = {} if same else {c: [r for r in rs if _day_month_flipped(r, first, last)] for c, rs in by_user.items()
                                       if not _already_answered(users[c], kind, first, last, part)}
            flipped = {c: rs for c, rs in flipped.items() if rs}
            if same:
                pool = same
            elif flipped:
                pool = flipped  # the form read 1/12 as December 1: the volunteer is told which date it holds
                _owner_alert("date-flip", "A form came back with day and month swapped (for example January 12 became December 1). The "
                             "wrong day may be on the schedule: check the newest rows of the absence log, and the date format of the form link.")
            elif (len(owners) == 1 and len(by_user.get(owners[0], [])) == 1 and not _by_bot(by_user[owners[0]][0])
                  and abs(when - _created(by_user[owners[0]][0])) <= EDITED_FORM_WINDOW
                  and _near_dates(by_user[owners[0]][0], first, last)
                  and not _already_answered(users[owners[0]], kind, first, last, part)):
                pool = by_user  # the volunteer changed the date on the form
            else:
                pool = {}
            # open items 8: the flow sent only the last 4 digits, and more than one signed-up volunteer with
            # those digits has an open form. Dates alone are then a guess (two people off the same day):
            # only ONE open form with this kind, exactly these dates AND this part of the day is a match.
            full_phone = 10 <= len(_digits(payload.get("phone"))) <= 15
            sharing = [c for c, rs in by_user.items() if rs and has_profile(users.get(c) or {})]
            if not full_phone and len(sharing) > 1:
                exact = {c: [r for r in by_user[c]
                             if r.get("first") == first.isoformat() and r.get("last") == last.isoformat()
                             and (first != last or (part and (r.get("part_of_day") or "") == part))] for c in sharing}
                exact = {c: rs for c, rs in exact.items() if rs}
                # (not one volunteer: the candidates stay as they are, so nobody is messaged; two halves of
                #  one swap are reported to the coordinators by _swap_narrow)
                pool = exact if len(exact) == 1 else {c: by_user[c] for c in sharing}
                logger.warning("Flow result with only the last 4 digits of the phone, and %d volunteers who share them have an "
                               "open form: %s. The flow should send the full phone number (parameter phone=).",
                               len(sharing), "matched on kind + exact dates + part of the day" if len(pool) == 1
                               else "treated as unmatched, nobody was messaged")
            if len(pool) > 1 and payload.get("fn"):  # one phone number in a family, both away that day: the name on the form decides
                word = lambda *w: " ".join(" ".join(str(x or "") for x in w).lower().split())  # noqa: E731
                named = {c: [r for r in rs if word(*_who(_then(users[c], r))[:2]) == word(payload["fn"], payload.get("ln"))] for c, rs in pool.items()}
                named = {c: rs for c, rs in named.items() if rs}
                pool = named if len(named) == 1 else pool
            if len(pool) > 1:  # (no name, or the same one: the one whose form the bot has sent)
                ours = {c: rs for c, rs in pool.items() if any((r.get("nf") or {}).get("s") == "sent" for r in rs)}
                pool = ours if len(ours) == 1 else pool
            twins = [(c, r) for c, rs in pool.items() for r in rs if not part or r.get("part_of_day") in ("", None, part)] if len(pool) > 1 else []
            if twins and len({tuple(_who(_then(users[c], r))) for c, r in twins}) == 1:  # one person on two phones, the same day twice: the first one first
                pool = dict([min(((c, [r]) for c, r in twins), key=lambda x: str(x[1][0].get("created")))])
            pool = _swap_narrow(pool, rid, first, last, part)  # same last 4 digits on both sides of a swap
            if not pool and full_phone and len(owners) == 1 and not _already_answered(users[owners[0]], kind, first, last, part):
                web = _from_the_form(owners[0], users[owners[0]], payload, kind, first, last, part, time_text)
                pool = {owners[0]: [web]} if web is not None else pool
            if len(pool) != 1:
                if not pool and len(owners) == 1:
                    # An old form submitted once more for something already answered (or
                    # cancelled since): one short true sentence, once, instead of silence.
                    old = next((r for r in reversed(users[owners[0]].get("requests") or [])
                                if r.get("kind") == kind and r.get("rid") and r.get("first") == first.isoformat()
                                and r.get("last") == last.isoformat()
                                and (not part or not r.get("part_of_day") or r.get("part_of_day") == part)), None)
                    if SIMPLE and status == "Applied" and kind == "absence":
                        _late_off(users[owners[0]], first, last, part)
                    if old is not None and not old.get("again_told"):
                        old["again_told"] = True
                        if not SIMPLE:
                            _queue_say(owners[0], _L(N("You already sent this one. Nothing changed.")), {"f": "menu"})
                logger.info("Phone-matched result: %d possible volunteers, nobody messaged", len(pool))
                return False
            chat_id, recs = next(iter(pool.items()))
            u = users[chat_id]
            # Two requests for the same day (AM and PM): the form's part decides.
            recs = [r for r in recs if part and r.get("part_of_day") == part] or recs
            recs = [r for r in recs if payload.get("fn") and _then(u, r)["first_name"].strip().lower() == str(payload["fn"]).strip().lower()] or recs  # (two of a family in one chat)
            # (a form they went back from, or replaced, never wins over the one that took its place)
            # (and the form the bot itself sent wins over one that was only opened)
            rec = max(recs, key=lambda r: (not r.get("gone"), "sent" in ((r.get("auto") or {}).get("s"), (r.get("nf") or {}).get("s")), r.get("created", "")))
            rec["rid"] = rid
            # A blank part/time from the flow means "not reported", not "changed".
            form = _form_summary(kind, first, last, part or rec.get("part_of_day", ""),
                                 time_text or rec.get("time_text", ""))
            picked = None
            # Compared on the dates themselves, never on stored words (a text
            # written in December reads differently in January: the year).
            if ((rec.get("first"), rec.get("last")) != (first.isoformat(), last.isoformat())
                    or (part and rec.get("part_of_day") and part != rec.get("part_of_day"))
                    or (time_text and rec.get("time_text") and time_text != rec.get("time_text"))):
                pf, pl = _rec_dates(rec)
                # what was picked in the chat, as data (worded in the volunteer's language when it is sent)
                picked = ([pf.isoformat(), pl.isoformat(), rec.get("part_of_day", ""), rec.get("time_text", "")]
                          if pf is not None else ["", "", "", "", rec.get("summary", "")])
                rec["picked_summary"] = _picked_words(rec, kind)  # English (this thread's language)
                if kind == "back_in":
                    rec["edited"] = True  # it cancels exactly the days / part the form names (_apply_edited_cancel)
            # Word everything (here and in My absences) from the form's answers.
            rec["summary"] = form
            rec["sum"] = _sum_data(first, last, part or rec.get("part_of_day", ""), time_text or rec.get("time_text", ""))
            rec["first"], rec["last"] = first.isoformat(), last.isoformat()
            if part:
                rec["part_of_day"] = part
            _absence_before_result(u.get("requests") or [], rec)
            with use_lang(lang_for(chat_id)):
                text = _record_result(u.get("requests") or [], rec, status, payload, picked)
        form_email = clean_email(payload.get("email"))
        if form_email:
            u["email"] = form_email  # remembered, so the next form is pre-filled
    if text is None:
        return False
    masked = ""
    with use_lang(lang_for(chat_id)):
        if form_email and queue_confirmation_email(form_email, u, rec, status):
            masked = mask_email(form_email)
            text += "\n" + T("📧 A copy is on its way to {email}.", email=html.escape(masked, quote=False))
        markup = result_markup(rec)
    _send_result(chat_id, text, markup,
                 {"f": "result", "a": [chat_id, rec.get("ref"), rec.get("kind") or kind, status, picked, masked]},
                 rec.get("ref"))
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
    if items:  # (also the answer to an absence that was sent once more: nobody is told, but after a restart it would be asked for again)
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
    if not _secret_ok(secret_header):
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
    Always 200 + a valid feed, except 403 when FLOW_RESULT_SECRET is set and
    k is missing or wrong (nothing is applied). Bad or unknown input is logged and otherwise ignored.
    apply=False (HEAD) validates and answers but changes nothing."""
    q = urllib.parse.parse_qs(query or "", keep_blank_values=True)
    get = lambda name: (q.get(name) or [""])[0].strip()  # noqa: E731
    if FLOW_RESULT_SECRET and not _secret_ok(get("k")):
        # r3: a missing k is refused too, for every variant.
        logger.warning("RSS flow result: missing or wrong k, 403")
        return 403, b"forbidden\n"
    if RESULT_MATCH_PHONE and not get("ref") and (get("phone4") or get("phone")):
        return _handle_phone_rss(q, get, apply)
    ref, status, kind = get("ref"), get("status"), get("kind")
    valid_ref = bool(_RSS_REF_RE.fullmatch(ref))
    feed_ref = ref if valid_ref else None
    if not valid_ref or status not in _RSS_STATUSES or kind not in _RSS_KINDS:
        logger.info(
            "RSS flow result ignored: invalid input (ref_ok=%s status_ok=%s kind_ok=%s)",
            valid_ref, status in _RSS_STATUSES, kind in _RSS_KINDS,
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
    """GET /flow-result-rss?phone4=&phone=&rid=&kind=&status=&rows=&first=&last=&part=&time=[&fn=&ln=][&k=]
    (RESULT_MATCH_PHONE=1). Same rules as the ref variant: always 200 + a
    feed, except 403 on a wrong k."""
    rid = get("rid")
    feed_id = rid if _RSS_RID_RE.fullmatch(rid) else None
    try:
        rows = int(get("rows") or 0)
    except ValueError:
        rows = 0
    if apply:
        apply_results([{
            "phone4": get("phone4"), "phone": _digits(get("phone"))[:15], "rid": rid, "kind": get("kind"), "status": get("status"),
            "rows": rows, "first": get("first"), "last": get("last"),
            "part": get("part")[:100], "time": get("time")[:100], "note": get("note")[:500],
            "email": get("email")[:254], "fn": get("fn")[:60], "ln": get("ln")[:60],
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


MY_ABSENCES_MAX = 5 if SIMPLE else 8
SHOW_MORE = N("Show more ›")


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


def _in_backend(u: dict, r: dict) -> bool:
    """The rule of the list (owner, Dec 26): only what was submitted AND whose result came back from the schedule's flow.
    Approved by a coordinator but not sent, or sent with no result: not in the list. An absence they cancelled is gone at
    once (owner, Dec 26 evening: "I said I can come, but it still shows"); it is back only if the form was refused."""
    if any(b.get("kind") == "back_in" and b.get("cancels") == r.get("ref") and not b.get("trims") and b.get("status") != "cancelled" and _nf_on(b)
           for b in u.get("requests") or []):
        return False
    if not r.get("hand") and (not r.get("rid") or r.get("status") not in ("applied", "pending", "review")):
        return False  # (hand: the flow never answered; a coordinator put it on the schedule and tapped Done: see _by_hand)
    if r.get("hand") and not r.get("rid") and _swap_is_off(r) and _on_schedule(r) != "yes":
        return False  # the schedule never answered, and the swap is off: the coordinators check it by hand
    back = _waiting_back(u, r)
    return not (_coming_after_all(u, r) and back.get("rid")) and not _by_hand(r) and not _off_untouched(r)


def _listed(u: dict) -> list:
    """The absences of the list, each day once: one that lies wholly inside another one (a trip they reported again, longer) has
    no line of its own. A swap always has."""
    recs = active_shifts(u, lambda r: _in_backend(u, r))
    days = {r["ref"]: _halves(_still_away(u, r)) for r in recs if not r.get("swap")}
    newer, by_ref = {r["ref"]: i for i, r in enumerate(u.get("requests") or [])}, {r["ref"]: r for r in recs}
    return [r for r in recs if r["ref"] not in days or not any(
        (days[r["ref"]] < x or days[r["ref"]] == x and newer[ref] > newer[r["ref"]]) and _own(u, r, by_ref[ref]) for ref, x in days.items())]


def _simple_mine(chat_id, u: dict, start: int = 0) -> None:
    """One button per absence that is really in (tap it to cancel or change it). Everything still open is on the menu."""
    u["step"] = "mine"
    recs = _listed(u)
    start = start if 0 <= start < len(recs) else 0
    page = recs[start:start + MY_ABSENCES_MAX]
    rows = [[(_mine_label(_still_away(u, r), _other_name(r)), f"mine:one:{r['ref']}")] for r in page]
    head = T("<b>Tap one to cancel or change it.</b>") if page else T("You have no upcoming absences.")
    if len(recs) > start + len(page):
        rows.append([(T_dyn(SHOW_MORE), f"mine:more:{start + MY_ABSENCES_MAX}")])
    if start == 0:
        rows.append([(T("👤 My details"), "profile:show")])
    rows.append([(T("🏠 Menu"), "mine:back")])
    _mark(u, start)
    send_message(chat_id, head, kb(rows))


def _mine_label(r: dict, name: str = "") -> str:
    """One absence on its button, never cut: a long range is named by its first day (the next screen has it all).
    name: it was sent with another name than the one they have now."""
    icon = "🔁 " if r.get("swap") and not _swap_is_off(r) else "🕕 " if _comes_later(r) else "🤒 "
    icon += name.split(" ")[0] + " · " if name else ""
    label = icon + _rec_when(r, button=True)
    first, last = _rec_dates(r)
    if _fits_button(label) or first is None:
        return label
    if first == last:  # "☀️" / "🌙" say which half
        half = {PART_LABELS["am"]: "☀️ ", PART_LABELS["pm"]: "🌙 "}.get(r.get("part_of_day") or "", "")
        return icon + half + _nice(first, True)
    return icon + T("From {day}", day=_nice(first, True))


def _coming_after_all(u: dict, r: dict) -> bool:
    """They already said they can come for the whole of this absence (a coordinator or next month's schedule still
    has to follow): for the volunteer it is cancelled."""
    back = _waiting_back(u, r)
    return back is not None and back.get("cancels") == r.get("ref") and not back.get("trims")


def _name_line(rec: dict) -> str:
    """"👤 Jalpa Jhala" under what they read, when it was sent with another name than the one they have now."""
    name = _other_name(rec) if SIMPLE else ""
    return f"\n👤 {_esc(name)}" if name else ""


def _simple_one(chat_id, u: dict, ref: str) -> None:
    """One absence of the list: cancel it, or change its dates."""
    rec = next((r for r in active_shifts(u, lambda r: _in_backend(u, r)) + active_shifts(u) if r.get("ref") == ref), None)
    if rec is None or not cancel_enabled():
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return
    swap = bool(rec.get("swap")) and not _swap_is_off(rec)  # (the other one cancelled: only "can't come" is left of it)
    if swap:
        text = (T("🔴 You give up: {shift}", shift=_esc(_rec_when(rec))) + "\n"
                + T("🟢 You take: {shift}", shift=_esc(_take_words(rec.get("swap_take"), rec["swap"], rec))))
    else:
        text = (T("🕕 I'll come later that day") if _comes_later(rec) else T("🤒 Can't come")) + "\n📅 " + _esc(_rec_when(_still_away(u, rec)))
    text += _name_line(rec)
    rows = [[(T_dyn(SWAP_CANCEL) if swap else T("↩️ I can come after all"), f"mine:in:{ref}")]]
    if not rec.get("swap"):  # (a swap's dates were agreed: it is cancelled, not changed)
        rows.append([(T_dyn(LATEST_CHANGE), f"latest:change:{ref}")])
    send_message(chat_id, text, kb(rows + [[(T_dyn(BACK), "mine:list"), _menu_btn()]]))


def show_my_absences(chat_id, u: dict, start: int = 0) -> None:
    """The list screen. SHOW_MY_ABSENCES off: the same screen limited to what
    is waiting for a tap (forms not sent yet, swaps in progress, new dates
    not reported) -- what the menu's "📋 More…" opens; no list of absences."""
    if SIMPLE:
        _simple_mine(chat_id, u, start)
        return
    u["step"] = "mine"
    todo_only = not SHOW_MY_ABSENCES
    # One row per shift, 8 at a time, "Show more" for the next 8.
    swap_lines, swap_rows = _swap_menu(chat_id, u) if SWAP_ENABLED and start == 0 else ("", [])
    # (a swap's form button on the same screen: the absence's form button then names its day)
    twin = any(isinstance(b, dict) and b.get("url") for row in swap_rows for b in row)
    lines, rows, start, more = _mine_rows(u, start, twin, absences=not todo_only)
    if more:
        lines.append(T("…and {count} more", count=more))
    if start == 0:
        q_lines, q_rows = _question_menu(chat_id, u)  # another volunteer's question: on top until it is answered
        lines, rows = q_lines + lines, q_rows + rows
    if SWAP_ENABLED and start == 0:
        # Swaps in progress: the same lines and buttons as the menu (one
        # wording, one way to stop a swap). A swap whose form went through is
        # the shift's own row above ("... you're marked off · 🔁 swap for ...").
        lines += [ln for ln in swap_lines.split("\n") if ln.strip()]
        rows += swap_rows
    if start == 0:
        # final review: the menu keeps its five core actions and puts what does not fit behind this
        # screen, so everything the menu can ask for is here too: new dates of a change not reported yet.
        waiting = change_waiting(u)
        if waiting is not None and not any(x.get("kind") == "absence" for x in unsent_forms(u)):
            lines.append(T("⚠️ <b>New dates not reported yet.</b>"))
            rows += [[(T_dyn(REPORT_NEW), "change:new")], [(T("❌ No new dates"), f"change:none:{waiting['ref']}")]]
    if todo_only:
        text = "\n".join(lines) if lines else T("Nothing else is waiting.")
    else:
        text = "\n".join(lines) if lines else T("You have no upcoming absences.")
        gone = cancelled_recently(u, active_shifts(u))
        if gone:
            text += "\n" + T("<i>Cancelled recently: {list}</i>", list="; ".join(_esc(g) for g in gone))
        text += "\n\n" + T("<i>Only shows what you reported through this bot.</i>")
    if more:
        rows.append([(T_dyn(SHOW_MORE), f"mine:more:{start + MY_ABSENCES_MAX}")])
    rows.append([(T("🏠 Menu"), "mine:back")])
    _mark(u, start)
    send_message(chat_id, text, kb(rows))


def _back_to_menu(chat_id, u: dict) -> None:
    reset_answers(u)
    ask_entry_choice(chat_id)


def start_back_in_from(chat_id, u: dict, ref: str, change: bool = False, fallback=None, from_day=None,
                       lead: str = "") -> None:
    """'I can come after all' on a listed absence: the cancel form with that
    absence's dates and part of day already filled in (past days dropped).
    An absence of several days first asks from which day (from_day is the
    answer): only that day onward is cancelled. change=True is step 1 of
    "Change dates" (the last-step screen then offers Report the new dates).
    A button that no longer applies gets one plain sentence and the menu."""
    rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
    if not rec or rec.get("kind") != "absence" or not cancel_enabled():
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return
    if rec.get("status") == "cancelled":
        _menu_with_note(chat_id, u, T("That absence is already cancelled."))
        return
    try:
        first = datetime.date.fromisoformat(rec["first"])
        last = datetime.date.fromisoformat(rec["last"])
    except (KeyError, TypeError, ValueError):
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return
    today = _today()
    first = max(first, today)
    if last < first:
        _menu_with_note(chat_id, u, T_dyn(NOTE_PASSED))
        return
    if change and rec.get("swap"):
        # An old "Change dates" button under a swap's result: a swap is cancelled, not changed.
        change = False
        _next_lead[chat_id] = T("A swap can't be changed. You can cancel it here, then start a new one with 🔁 Swap my shift.") + "\n\n"
    lo = max(first, from_day or first).isoformat()
    again = next((x for x in _nf_backs(u, rec) if x.get("first", "9") <= lo and last.isoformat() <= x.get("last", "")), None)
    newer = next((x for x in reversed(u.get("requests") or []) if again is not None and x.get("kind") == "absence" and _nf_on(x) and x is not rec
                  and x.get("created", "") >= again.get("created", "") and _covers(x, again) and _own(u, x, rec)), None)
    if newer is not None:  # ... but they said "can't come" once more after it: it is that one they take back now
        start_back_in_from(chat_id, u, newer["ref"], change, fallback, from_day, lead)
        return
    if again is not None:  # that very cancel is on its way
        reset_answers(u)
        _nf_show(chat_id, u, again)
        return
    if NO_FORM and SIMPLE:  # its last days were cancelled a moment ago: only what My absences shows (they may be away then for another reason)
        left = _rec_dates(_still_away(u, rec))
        first, last = max(first, left[0]), max(left[1], max(first, left[0]))
    came = _came_from(u)  # the list (or the question) this was tapped on: ⬅️ Back goes there
    if first != last and not change and (from_day is None or not first <= from_day <= last):
        # Back early from a trip: which day onward?
        note = lead
        if from_day is not None:
            note = (T_dyn(NOTE_PASSED) if from_day < today
                    else T("You are only marked off until {day}.", day=_nice(last))) + "\n"
        reset_answers(u)
        u.update(came)
        u["step"] = "early"
        u["_early"] = ref
        _mark(u)
        send_message(chat_id, *_early_screen(u, first, last, note))
        return
    keep_until = None
    if from_day is not None and not change and from_day > first:
        keep_until = from_day - datetime.timedelta(days=1)
        first = from_day
    reset_answers(u)
    u.update(came)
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
    if keep_until:
        u["answers"]["_keep_until"] = _fmt_date(keep_until)
    u["step"] = "confirm"
    ask_confirm(chat_id, u)


def _early_screen(u: dict, first, last, note: str = ""):
    """(text, buttons) of "From which day can you come?" for an absence of
    several days (first = its first day that is not over)."""
    if SIMPLE:
        return (note + T("<b>Cancel all of it?</b>") + "\n📅 " + _nice_range(first, last),
                kb([[(T("✅ Yes, all of it"), "early:all")], [(T("📅 Only from a later day"), "early:cal")], _nav_row(u)]))
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    rows = []
    if first == today:
        rows.append([(T("Today · {day}", day=_nice(today, True)), f"early:{today.isoformat()}")])
    if first <= tomorrow <= last:
        rows.append([(T("Tomorrow · {day}", day=_nice(tomorrow, True)), f"early:{tomorrow.isoformat()}")])
    rows += [[(T("📅 Another day"), "early:cal")], [(T("All of it"), "early:all")], _nav_row(u)]
    return note + T("Your absence: <b>{dates}</b>.\nFrom which day can you come?", dates=_nice_range(first, last)), kb(rows)


def submit_mode_a(chat_id, u):
    link = build_prefill_url(u, new_request(chat_id, u))
    send_message(
        chat_id,
        T("Almost done -- one last step! Tap the link below, glance over the "
          "pre-filled form, and hit <b>Submit</b> in the form. It's not sent "
          "until you do.\n\n"
          '<a href="{link}">Open the pre-filled form</a>', link=link),
    )


def submit_mode_b(chat_id, u):
    if not FLOW_B_ENDPOINT:
        send_message(
            chat_id,
            T("Direct-submit mode isn't turned on yet -- switching you back to "
              "the prefilled-link mode for this one."),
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
        send_message(chat_id, T("✅ Submitted directly -- you're all set."))
    except Exception as exc:  # noqa: BLE001
        logger.error("Mode B submit failed: %s", exc)
        send_message(
            chat_id,
            T("That didn't go through. Sending you the prefilled link instead so "
              "nothing gets lost:"),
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

NOTE_STALE = N("That button is from an earlier step.")
NOTE_PASSED = N("That day has passed.")
NOTE_NEWEST = N("Please use the newest message.")
TAP_BUTTONS = N("Please <b>tap one of the buttons</b> above.")
TAP_CALENDAR = N("Please <b>tap a date</b> on the calendar above.")
_CAL_STEPS = ("single_day", "first_day", "last_day")
_ABSENCE_STEPS = _CAL_STEPS + ("days", "sickday", "sickpart", "part_of_day", "time_text", "reason",
                               "confirm", "mine", "cancel_pick", "range", "early", "early_day", "td")
_ABSENCE_KINDS = ("entry", "sickday", "sickpart", "reasonquick", "days", "cal", "part", "reason",
                  "latest", "change", "mine", "confirm", "far", "td", "early", "unsent", "fc", "time", "nf")
_MONTH_WORDS = {name[:3].lower(): i + 1 for i, name in enumerate(_MONTH_NAMES)}
MAX_REASON = 300
FAR_AHEAD = datetime.timedelta(days=183)  # a typed date further away than this is asked back
REASON_AGAIN = N("Type the reason in a few words, or tap Skip.")
_REASON_MENU_WORDS = ("menu", "cancel", "back", "stop")
_REASON_NOT_WORDS = ("ok", "okay", "yes", "y", "?", "help", "hi", "hello")


def _menu_kb():
    return kb([[(T("🏠 Menu"), "latest:menu:")]])


def _ask_again(chat_id, u: dict, note: str, markup=None) -> None:
    """They typed something the open question can't use, or tapped a day that is over. v3.4: one sentence under the
    question. v4 simple: the question itself again with that sentence on top (it takes the old one's place)."""
    if not SIMPLE:
        send_message(chat_id, note, markup or _menu_kb())
        return
    if note in (T_dyn(TAP_BUTTONS), T_dyn(WHEN_TAP), T("Please tap one of the buttons above.")):
        note = T("👇 Please tap a button.")
    elif note == T_dyn(DATE_NOT_UNDERSTOOD):
        note = T("👇 Please tap a day.")
    if note and note != T_dyn(NOTE_STALE):  # (an old button: the question that is open says it all)
        _next_lead[chat_id] = _next_lead.get(chat_id, "") + note + "\n\n"
    try:
        resend_current(chat_id, u)
    finally:
        _next_lead.pop(chat_id, None)


def _menu_with_note(chat_id, u: dict, note: str) -> None:
    """Back to the menu with one plain sentence above it (same message)."""
    reset_answers(u)
    if SIMPLE:
        note = "" if note == T_dyn(NOTE_STALE) else T("👇 Please tap a button.") if note == T_dyn(NOTE_NOT_UNDERSTOOD) else note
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


def _absence_before_result(reqs: list, rec: dict) -> None:
    """A newly matched form response (caller holds _req_lock). A cancel may
    only mark an absence Cancelled when its dates overlap that absence; the
    matched request becomes the newest thing the volunteer did."""
    if rec.get("kind") == "back_in" and rec.get("edited"):
        # Changed on the form: no longer "the cancel of that one absence".
        rec.pop("cancels", None)
        rec.pop("trims", None)
    if rec.get("kind") == "back_in" and rec.get("cancels"):
        target = next((r for r in reqs if r.get("ref") == rec["cancels"]), None)
        if target is not None and not (rec.get("first", "") <= target.get("last", "")
                                       and target.get("first", "") <= rec.get("last", "")):
            rec.pop("cancels", None)
        _mark_partial_cancel(reqs, rec)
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
    _trim_absence(reqs, rec)
    _apply_edited_cancel(reqs, rec)
    rec.pop("form_url", None)
    for r in reqs:
        # Another screen for the same shift that was never sent: no reminder for it any more.
        if (r is not rec and r.get("status") == "opened" and not r.get("rid") and r.get("kind") == rec.get("kind")
                and not r.get("swap") and not r.get("swap_aid") and _covers(r, rec)):
            r["gone"] = True
            r.pop("form_url", None)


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
    old = next((r for r in u.get("requests") or [] if a.get("_replaces") and r.get("ref") == a["_replaces"]), None)  # (new dates: for the same person)
    for r in u.get("requests") or []:
        # r3 vol: also when the days reported lie inside a longer absence that is already there.
        if (r.get("kind") != "absence" or r.get("status") not in ("applied", "pending", "review") and not _nf_on(r)
                or r.get("superseded") or r.get("ref") == a.get("_replaces") or cancel_waiting(u, r)
                or any(_covers(x, {"first": first.isoformat(), "last": last.isoformat(), "part_of_day": a.get("part_of_day")}) for x in _nf_backs(u, r))
                or _waiting_back(u, r) is not None
                or not r.get("first", "9") <= first.isoformat() or not last.isoformat() <= r.get("last", "")
                or not _own(u, r, old)):  # (somebody else of the family)
            continue
        if r.get("first") != r.get("last") or _overlap(0, part, 0, _PART_KEY.get(r.get("part_of_day") or "", "full")):
            return _still_away(u, r)  # (never with the days they cancelled a moment ago)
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
    """Typed text for the parsers: lower case, plain quotes, single spaces;
    Gujarati digits and the Gujarati words of lang_gu.py as their English."""
    return " ".join(to_latin(text).lower().replace("\u2019", "'").replace("\u2018", "'").split())


def _part_word(t: str, sentence: bool = False) -> "str | None":
    """'am' / 'pm' / 'full' from typed words, None when unclear. sentence=True
    is for a whole typed message ("I am sick today" must not mean AM)."""
    t = re.sub(r"\b(i am|i'm|am i)\b", " ", t)
    if sentence:
        am = re.search(r"\bmornings?\b|\bam only\b|\bonly am\b|\b(today|tomorrow|the) am\b|\bam$", t)
    else:
        am = re.search(r"(?<![a-z0-9])(am|a\.m\.?|mornings?)(?![a-z])", t)
    pm = re.search(r"(?<![a-z0-9])(pm|p\.m\.?|afternoons?|evenings?|second half|2nd half)(?![a-z])", t)
    am = am or re.search(r"\b(first|1st) half\b", t)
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
    if SIMPLE:
        after_single_day(chat_id, u)
        return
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
    if _already_reported(chat_id, u):
        return
    if SIMPLE:
        _to_confirm(chat_id, u)
        return
    u["step"] = "reason"
    if step == "sickpart":
        ask_reason_quick(chat_id)
    else:
        ask_reason(chat_id)


def _date_chosen(chat_id, u: dict, step: str, picked, message_id=None, echo: bool = True) -> None:
    """A calendar day, tapped (message_id set) or typed."""
    a = u["answers"]
    u.pop("_td", None)
    if echo and not message_id and not (step == "last_day" and (_range_start(u) is None or picked < _range_start(u))):
        # Typed: show how it was understood (so "12/1" becoming next year is seen).
        _next_lead[chat_id] = f"📅 {_nice_y(picked)}\n"
    if step == "single_day":
        a["single_day"] = _fmt_date(picked)
        if message_id:
            edit_message(chat_id, message_id, T("Day picked: <b>{day}</b>", day=_nice(picked)))
        after_single_day(chat_id, u)
        return
    if step == "first_day":
        if SIMPLE and not u.get("_cancel"):  # one day, until they say "📅 More than one day" on the next screen
            u["answers"] = {**{k: v for k, v in a.items() if k.startswith("_")}, "one_or_multiple": "Just one day", "single_day": _fmt_date(picked)}
            u.pop("_range_start", None)
            _next_lead.pop(chat_id, None)  # (the next screen has the day on it)
            after_single_day(chat_id, u)
            return
        # Stored as text, not a date object (the user table is saved as JSON).
        u["_range_start"] = picked.isoformat()
        a["first_day"] = _fmt_date(picked)
        u["cal_year"], u["cal_month"] = picked.year, picked.month
        if SIMPLE:
            u["step"] = "last_day"  # one question fewer: "Just <that day>" is a button under this calendar
            _next_lead.pop(chat_id, None)
            _mark(u)
            show = (edit_message, (chat_id, message_id)) if message_id else (send_message, (chat_id,))
            show[0](*show[1], _last_day_text(picked), _cal_kb(picked.year, picked.month, min_date=picked, u=u))
            if message_id and u.get("_last_mid") != message_id:
                u["_cal"] = message_id
            return
        if a.get("one_or_multiple") == "Multiple days" or u.get("_cancel"):
            # Older "Multiple days" button: the last day is asked at once.
            u["step"] = "last_day"
            if message_id:
                _mark(u)
                edit_message(chat_id, message_id, T("First day: <b>{day}</b>\nNow tap your last day:", day=_nice(picked)),
                             _cal_kb(picked.year, picked.month, min_date=picked, u=u))
            else:
                ask_last_day(chat_id, u, min_date=picked)
            return
        # One calendar for everybody: one day, or the first of several?
        u["step"] = "range"
        _next_lead.pop(chat_id, None)  # the line below already says which day
        _mark(u)
        text, markup = _range_screen(u, picked)
        if message_id:
            edit_message(chat_id, message_id, text, markup)
        else:
            send_message(chat_id, text, markup)
        return
    start = _range_start(u)
    if start is None or not a.get("first_day"):
        raise KeyError("first_day")
    if start < _today():
        _old_calendar(chat_id, u)  # the first day was picked on an earlier day: never build a range from it
        return
    if picked < start:
        send_message(chat_id, T("The last day must be {day} or later.", day=_nice(start)), _menu_kb())
        return
    u.pop("_range_start", None)
    if picked == start:
        # First day = last day: that is "Just one day" (and has a part of day).
        a["one_or_multiple"] = "Just one day"
        a["single_day"] = _fmt_date(picked)
        a.pop("first_day", None)
        if message_id:
            edit_message(chat_id, message_id, T("Day picked: <b>{day}</b>", day=_nice(picked)))
        after_single_day(chat_id, u)
        return
    a["one_or_multiple"] = "Multiple days"
    a["last_day"] = _fmt_date(picked)
    a["part_of_day"] = ""
    if message_id:
        edit_message(chat_id, message_id, T("Days picked: <b>{dates}</b>", dates=_nice_range(start, picked)))
    after_dates(chat_id, u)


def _range_screen(u: dict, picked):
    """(text, buttons) of "Just this day, or until a later day?"."""
    return (T("Day picked: <b>{day}</b>\nJust this day, or until a later day?", day=_nice(picked)),
            kb([[(T("Just {day}", day=_nice(picked, True)), "days:just")], [(T("Until a later day"), "days:until")],
                _nav_row(u)]))


def ask_cancel_pick(chat_id, u: dict, start: int = 0) -> None:
    """Menu 'I can come after all': the volunteer's own upcoming absences as
    buttons (the bot already knows the dates, so no calendar)."""
    recs = [r for r in active_shifts(u) if _waiting_back(u, r) is None]
    if not recs:
        send_message(chat_id, T("You have no absences to cancel."), _menu_kb())
        return
    if len(recs) == 1:
        start_back_in_from(chat_id, u, recs[0]["ref"])
        return
    u["step"] = "cancel_pick"
    _mark(u, start)
    send_message(chat_id, *_cancel_pick_screen(recs, start))


def _cancel_pick_screen(recs: list, start: int = 0):
    """(text, buttons) of "Which day can you come after all?"."""
    start = start if 0 <= start < len(recs) else 0
    rows = [[(T("↩️ I can come · {when}", when=_rec_when(r, button=True)), f"latest:cancel:{r['ref']}")]
            for r in recs[start:start + MY_ABSENCES_MAX]]
    left = len(recs) - start - MY_ABSENCES_MAX
    if left > 0:
        rows.append([(T_dyn(SHOW_MORE), f"latest:more:{start + MY_ABSENCES_MAX}")])
    rows.append([(T("🏠 Menu"), "latest:menu:")])
    more = "\n" + T("…and {count} more: tap {button}", count=left, button=T_dyn(SHOW_MORE)) if left > 0 else ""
    return T("Which day can you come after all?") + more, kb(rows)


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
    if step == "mine":
        # Looking at a list is not a question: typed text is read as from the menu.
        reset_answers(u)
        step = "entry"
    if step in (None, "entry"):
        # Nothing in progress: "sick today", "saturday and sunday", "thank you" ...
        return _menu_typed(chat_id, u, text)
    if step not in _ABSENCE_STEPS:
        return False
    a = u.get("answers")
    if not isinstance(a, dict):
        a = u["answers"] = {}
    if ((step in ("sickpart", "part_of_day", "time_text") and not _one_day_ok(u))
            or (step in ("last_day", "range") and (_range_start(u) is None or not a.get("first_day")))
            or (step in ("early", "early_day") and not u.get("_early"))
            or (step == "td" and not u.get("_td"))
            or (step in ("reason", "confirm") and not _answers_ok(u))):
        _back_to_menu(chat_id, u)  # state without its answers: start clean
        return True
    words = len(t.split())
    if t.strip(" .!/") in ("menu", "main menu", "home", "start over") and step != "reason":
        _back_to_menu(chat_id, u)  # typed "menu" at any question is the Menu button
    elif step == "td":
        if typed_yes(text) or typed_no(text):
            _typed_answer(chat_id, u, "yes" if typed_yes(text) else "no")
        else:
            reset_answers(u)
            u.pop("_td", None)
            if not _menu_typed(chat_id, u, text):
                _back_to_menu(chat_id, u)
    elif step == "days":
        if words <= 5 and re.search(r"\b(one|1|single)\b", t):
            _days_chosen(chat_id, u, "one")
        elif words <= 5 and re.search(r"\b(multiple|many|several|few|more)\b|\b[2-9] days\b", t):
            _days_chosen(chat_id, u, "multi")
        else:
            _ask_again(chat_id, u, T_dyn(TAP_BUTTONS))
    elif step == "sickday":
        td = u.get("_td") if (u.get("_td") or {}).get("step") == step else None
        word = _just_day(t)
        got = None if word else read_dates(text)
        u.pop("_td", None) if not (td and (typed_yes(text) or typed_no(text))) else None
        if td and (typed_yes(text) or typed_no(text)):
            _typed_answer(chat_id, u, "yes" if typed_yes(text) else "no")
        elif word:
            day = _sick_day_meant(chat_id, u, _today() + datetime.timedelta(days=1 if word == "tomorrow" else 0))
            if day is not None:
                _sickday_chosen(chat_id, u, day)
        elif got is None or got["kind"] == "unclear" or re.search(r"\bnot\b", _CANT_COME_RE.sub(" ", t)):
            if got is None and re.search(r"\b(another|other|later|calendar)\b", t):
                u["answers"] = {}
                ask_absence_start(chat_id)
            elif got is not None or _other_day(t) or re.search(r"\b(today|tomorrow|tmrw|not|day|date)\b|\d", t):
                _ask_again(chat_id, u, T_dyn(WHEN_TAP))
            else:
                _ask_again(chat_id, u, T_dyn(TAP_BUTTONS))
        elif got["kind"] == "past":
            _ask_again(chat_id, u, T_dyn(NOTE_PASSED) + ("" if SIMPLE else " " + T_dyn(WHEN_TAP)))
        elif got["kind"] == "one" and got.get("plain") and not _FUZZY_DAY_RE.search(t):
            # "tomorrow morning", "today pm": day and half in one go.
            day = _sick_day_meant(chat_id, u, got["first"])
            if day is None:
                return True
            u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(day)}
            part = got.get("part") if TODAY_ASK_PART else "full"
            if part:
                _part_chosen(chat_id, u, "sickpart", part)
            else:
                _sickday_chosen(chat_id, u, day)
        else:
            _ask_typed(chat_id, u, step, got, "sick")
    elif step in ("sickpart", "part_of_day"):
        after = re.fullmatch(r"(?:available |i can come )?(?:after|from)\s+(.*\d.*)", t) if step == "part_of_day" else None
        part = _part_word(t) if words <= 6 else None
        when = text.strip()[-len(after.group(1)):][:40] if after else None
        if when and (not SIMPLE or _typed_time(when, _parse_mdy(a.get("single_day")))):
            _part_chosen(chat_id, u, step, "after", when)
        elif part:
            _part_chosen(chat_id, u, step, part)
        elif SIMPLE and step == "part_of_day" and words <= 6 and re.search(r"\b(until|till|to|more|multiple|several|many|days)\b", t):
            day = _parse_mdy(a.get("single_day"))
            _day_to_days(u)
            if day >= _today() and read_dates(text, day) is not None:  # "until Friday"
                _mark(u)
                _typed_date(chat_id, u, "last_day", text)
            else:
                _range_choice(chat_id, u, "until")
        else:
            _ask_again(chat_id, u, T_dyn(TAP_BUTTONS))
    elif step == "range":
        named = read_dates(text, _range_start(u))
        if (u.get("_td") or {}).get("step") == step and (typed_yes(text) or typed_no(text)):
            _typed_answer(chat_id, u, "yes" if typed_yes(text) else "no")
        elif named is None and words <= 5 and re.search(r"\b(just|one|only|single|same)\b", t):
            _range_choice(chat_id, u, "just")
        elif named is None and words <= 5 and re.search(r"\b(until|till|more|multiple|several|many|later)\b", t):
            _range_choice(chat_id, u, "until")
        elif named is None:
            _ask_again(chat_id, u, T_dyn(TAP_BUTTONS))
        else:
            _typed_date(chat_id, u, step, text)
    elif step in _CAL_STEPS:
        _typed_date(chat_id, u, step, text)
    elif step in ("early", "early_day"):
        _typed_early(chat_id, u, step, text)
    elif step == "time_text":
        typed = _typed_time(text, _parse_mdy(a.get("single_day"))) if SIMPLE else text.strip()[:40] if re.search(r"\d", t) else None
        if typed:
            a["time_text"] = typed
            if SIMPLE:
                if not _already_reported(chat_id, u):
                    _to_confirm(chat_id, u)
                return True
            u["step"] = "reason"
            ask_reason(chat_id)
        else:
            ask_time_text(chat_id)
    elif step == "reason":
        reason = text.strip()[:MAX_REASON]
        word = t.strip(" .!")
        skip = word in ("skip", "no", "none", "nothing", "no reason", "n/a", "na") or i18n.yes_no(text) == "no"
        if word in _REASON_MENU_WORDS:
            _menu_with_note(chat_id, u, T("Nothing was sent."))
        elif not (skip and i18n.yes_no(text) == "no") and (
                word in _REASON_NOT_WORDS or i18n.yes_no(text) == "yes" or sum(1 for ch in t if ch.isalpha()) < 2):
            # "ok", "?", "x": not a reason, and never sent to the form as one.
            send_message(chat_id, T_dyn(REASON_AGAIN), kb([[(T("Skip"), "reason:skip")], _nav_row(u)]))
        else:
            a["reason"] = "" if skip else reason
            u["step"] = "confirm"
            ask_confirm(chat_id, u)
    elif step == "cancel_pick":
        # "Which day can you come after all?": a typed day picks that absence.
        got = read_dates(text)
        day = got["first"].isoformat() if got and got["kind"] in ("one", "range") else ""
        hits = [r for r in active_shifts(u) if _waiting_back(u, r) is None and r.get("first", "") <= day <= r.get("last", "")]
        if day and len(hits) == 1:
            start_back_in_from(chat_id, u, hits[0]["ref"])
        else:
            _ask_again(chat_id, u, T_dyn(TAP_BUTTONS))
    else:  # the last-step screen is up
        word = t.strip(" .!")
        last = next((r for r in u.get("requests") or [] if r.get("ref") == u.get("_last_ref")), None)
        if word in _REASON_MENU_WORDS + ("no", "wrong", "wrong date", "change", "start over"):
            _back_to_menu(chat_id, u)  # the menu's first line says what is not sent yet
        elif _nf_ask(last) and typed_yes(text):
            _nf_tap(chat_id, u, last["ref"])
        elif SIMPLE:
            resend_current(chat_id, u)  # "Is this right?" again
        else:
            rows = [[{"text": T_dyn(_FORM_BTN), "url": last["form_url"]}]] if last and last.get("form_url") else []
            # r5 vol: the truth, whatever they did: nothing has reached the bot, and what "done" looks like
            send_message(chat_id, T_dyn(_NOT_HEARD) + " " + T_dyn(_DONE_ONLY_WHEN),
                         kb(rows + [[(T("🏠 Menu"), "latest:menu:")]]))
    return True


def _typed_early(chat_id, u: dict, step, text: str) -> None:
    """Typed answer to 'From which day can you come?'."""
    t = _norm(text)
    td = u.get("_td") if (u.get("_td") or {}).get("step") == step else None
    if td and (typed_yes(text) or typed_no(text)):
        _typed_answer(chat_id, u, "yes" if typed_yes(text) else "no")
        return
    u.pop("_td", None)
    ref = u.get("_early")
    got = read_dates(text)
    if got is None and re.search(r"\b(all|everything|whole|every day)\b", t):
        rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
        first, _last = _rec_dates(rec or {})
        start_back_in_from(chat_id, u, ref, from_day=max(first, _today()) if first else None)
    elif got is None or got["kind"] in ("unclear", "range"):
        _ask_again(chat_id, u, T_dyn(DATE_NOT_UNDERSTOOD) if step == "early_day" else T_dyn(TAP_BUTTONS))
    elif got["kind"] == "past":
        _ask_again(chat_id, u, T_dyn(NOTE_PASSED) + " " + T_dyn(TAP_BUTTONS))
    elif got["kind"] == "one" and got.get("plain") and _just_day(t):
        start_back_in_from(chat_id, u, ref, from_day=got["first"])
    else:
        _ask_typed(chat_id, u, step, got, "early")


def _range_choice(chat_id, u: dict, value: str, message_id=None) -> None:
    """After the first calendar tap: just that day, or until a later day."""
    a = u["answers"]
    start = _range_start(u)
    u.pop("_td", None)
    if start < _today():
        _old_calendar(chat_id, u)
        return
    if value == "just":
        u.pop("_range_start", None)
        a["one_or_multiple"] = "Just one day"
        a["single_day"] = a.pop("first_day")
        after_single_day(chat_id, u)
        return
    a["one_or_multiple"] = "Multiple days"
    u["step"] = "last_day"
    u["cal_year"], u["cal_month"] = start.year, start.month
    if message_id:
        _mark(u)
        edit_message(chat_id, message_id, _last_day_text(start),
                     _cal_kb(start.year, start.month, min_date=start, u=u))
        u["_cal"] = message_id  # that message is the calendar of this question now
    else:
        ask_last_day(chat_id, u, min_date=start)


def _day_to_days(u: dict) -> None:
    """"📅 More than one day": the day they picked is the first one."""
    a = u["answers"]
    start = _parse_mdy(a.pop("single_day"))
    for key in ("part_of_day", "time_text"):
        a.pop(key, None)
    a.update(one_or_multiple="Multiple days", first_day=_fmt_date(start))
    u["_range_start"], u["step"] = start.isoformat(), "last_day"


def _last_day_text(start) -> str:
    if SIMPLE:
        return T("<b>Last day you're away?</b>\nFirst day: {day}", day=_nice(start))
    return T("First day: <b>{day}</b>\nNow tap the <b>last</b> day:", day=_nice(start))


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
    if kind == "mine" and not SHOW_MY_ABSENCES and value not in ("todo", "back"):
        return False
    try:
        return _absence_button(chat_id, u, kind, value, message_id)
    except (KeyError, ValueError, TypeError):
        logger.exception("Stale or unexpected absence button; back to the menu")
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return True


def _absence_button(chat_id, u: dict, kind: str, value: str, message_id) -> bool:
    step = u.get("step")
    a = u.get("answers")
    if not isinstance(a, dict):
        a = u["answers"] = {}

    def stale():
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return True

    if kind == "entry":  # "I can come after all" in the menu
        reset_answers(u)
        ask_cancel_pick(chat_id, u)
        return True

    if kind == "sickday":
        word, _, half = value.partition(".")
        if word not in ("today", "tomorrow") or half not in ("", "full", "am", "pm") or step not in ("sickday", "sickpart"):
            return stale()
        day = _sick_day_meant(chat_id, u, _today() + datetime.timedelta(days=1 if word == "tomorrow" else 0))
        if day is None:
            return True
        u.pop("_td", None)
        if half:
            # "Today · Morning": day and part of the day in one tap.
            u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(day)}
            u.pop("_range_start", None)
            _part_chosen(chat_id, u, "sickpart", half)
        else:
            _sickday_chosen(chat_id, u, day)
        return True

    if kind == "td":  # Yes / No under "Is that right?" after a typed date
        sub, _, n = value.partition(":")
        td = u.get("_td") or {}
        if (sub not in ("yes", "no", "a", "b") or str(td.get("n")) != n or td.get("step") != step
                or (sub in ("a", "b")) != bool(td.get("other"))):
            return stale()
        _typed_answer(chat_id, u, sub)
        return True

    if kind == "early":  # "From which day can you come?"
        ref = u.get("_early")
        rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
        first, last = _rec_dates(rec or {})
        if step != "early" or first is None:
            return stale()
        first = max(first, _today())
        if value == "cal":
            u["step"] = "early_day"
            u["cal_year"], u["cal_month"] = first.year, first.month
            _mark(u)
            send_message(chat_id, T("Tap the first day you <b>can come</b>:"), _cal_kb(first.year, first.month, min_date=first, u=u))
        else:
            start_back_in_from(chat_id, u, ref, from_day=first if value == "all" else datetime.date.fromisoformat(value))
        return True

    if kind == "unsent":  # "Forget it" under a form that was never submitted
        sub, _, ref = value.partition(":")
        rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
        if sub == "undo" and SIMPLE and rec is not None and rec.get("_url") and rec.get("status") == "opened" and rec.get("gone") \
                and not rec.get("rid") and not rec.get("superseded") and not any(x.get("kind") == rec.get("kind") for x in unsent_forms(u)):
            with _req_lock:
                rec["form_url"] = rec.pop("_url")
                rec.pop("gone", None)
                (rec.get("fc") or {}).pop("closed", None)
            _back_to_menu(chat_id, u)  # ("Not finished", with its ✅ Finish)
            return True
        if sub != "no" or rec is None or rec.get("status") != "opened":
            return stale()
        _fc_forget(chat_id, u, rec)  # r5 vol: the answer is true whether or not Submit was pressed
        return True

    if kind == "fc":  # r5 vol: the answer to "Did you press Submit on the form?"
        return _fc_tap(chat_id, u, value)

    if kind == "nf":  # ✅ Confirm / ✅ Finish: the bot sends it
        _nf_tap(chat_id, u, value.rpartition(":")[2], message_id)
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

    if kind == "time":  # "Same as before: 6pm" after they went back
        if SIMPLE and value in SIMPLE_TIMES and step == "time_text" and _one_day_ok(u):
            a["time_text"] = value
            if not _already_reported(chat_id, u):
                _to_confirm(chat_id, u)
            return True
        if value != "same" or step != "time_text" or not _one_day_ok(u) or not _kept(u, "time_text"):
            return stale()
        a["time_text"] = _kept(u, "time_text")
        if SIMPLE:
            _to_confirm(chat_id, u)
            return True
        u["step"] = "reason"
        ask_reason(chat_id)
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
        if kind == "reason" and value == "same":
            a["reason"] = _same_reason(u)[:MAX_REASON]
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
        if SIMPLE and value == "until" and step == "part_of_day" and _one_day_ok(u):
            _day_to_days(u)
            _range_choice(chat_id, u, value, message_id)
            return True
        if value in ("just", "until"):
            if step not in (("range", "last_day") if SIMPLE else ("range",)) or _range_start(u) is None or not a.get("first_day"):
                return stale()
            _range_choice(chat_id, u, value, message_id)
            return True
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
        if (sub == "nav" and not re.fullmatch(r"\d{4}-\d{1,2}", val)) or (
                sub in ("pick", "past") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val)):
            _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))  # not a button this bot ever made
            return True
        if sub == "nav":
            y_str, m_str = val.split("-")
            year, month = int(y_str), int(m_str)
            if not 1 <= month <= 12 or (year, month) < (today.year, today.month):
                _ask_again(chat_id, u, _passed_note(u) + " " + T("Please tap a date on the calendar."))
                return True
            if (year, month) > _cal_limit():
                _ask_again(chat_id, u, T("That is too far ahead. Please tap a date on the calendar."))
                return True
            if swap:
                return False
            if step not in _CAL_STEPS + ("early_day",):
                send_message(chat_id, T_dyn(NOTE_NEWEST), _menu_kb())
                return True
            u["cal_year"], u["cal_month"] = year, month
            opened, u["_calm"] = not _month_open(u), True
            min_date = _range_start(u) if step == "last_day" else None
            if step == "early_day":
                e_first, _e_last = _rec_dates(next((r for r in u.get("requests") or [] if r.get("ref") == u.get("_early")), {}))
                min_date = max(e_first, today) if e_first else None
            if message_id:
                edit_markup(chat_id, message_id, _cal_kb(year, month, min_date=min_date, u=u))
                if SIMPLE and opened:
                    _changed_under(chat_id, message_id)  # (a day of the month stands where "📅 Another day" was)
            return True
        if sub not in ("pick", "past"):
            return True
        try:
            picked = datetime.date.fromisoformat(val)
        except ValueError:  # e.g. Feb 30
            _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
            return True
        if picked < today:
            _ask_again(chat_id, u, _passed_note(u) + " " + T("Please tap a date on the calendar."))
            return True
        if (picked.year, picked.month) > _cal_limit():
            _ask_again(chat_id, u, T("That is too far ahead. Please tap a date on the calendar."))
            return True
        if swap and sub == "past":
            _ask_again(chat_id, u, T_dyn(TAP_CALENDAR))  # a greyed-out day on an older calendar
            return True
        if swap:
            return False
        if step == "early_day" and u.get("_early"):
            # Back early: cancel from the tapped day on.
            start_back_in_from(chat_id, u, u["_early"], from_day=picked)
            if message_id and u.get("step") == "confirm":
                edit_message(chat_id, message_id, T("You can come from: <b>{day}</b>", day=_nice(picked)))
            return True
        if SIMPLE and step == "sickday" and sub == "pick":
            step = "first_day"  # the same question, with the next days on it
        if step not in _CAL_STEPS:
            # A calendar from an earlier step: say so, keep what is in progress.
            send_message(chat_id, T_dyn(NOTE_NEWEST), _menu_kb())
            return True
        if sub == "past":
            # A greyed-out day that is not in the past: before the first day of the range.
            start = _range_start(u)
            send_message(chat_id, T("The last day must be {day} or later.", day=_nice(start)) if step == "last_day" and start
                         else T_dyn(TAP_CALENDAR), _menu_kb())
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
        if value.startswith("none:"):
            # "No new dates" after step 1 of "Change dates": stop reminding.
            step1 = next((r for r in u.get("requests") or [] if r.get("ref") == value[5:]
                          and r.get("kind") == "back_in" and r.get("change")), None)
            if step1 is None:
                return stale()
            step1["no_new"] = True
            _menu_with_note(chat_id, u, T("OK. No new dates."))
            return True
        if value != "new":
            return stale()
        if a.get("_step2") and step in _CAL_STEPS + ("days", "part_of_day", "time_text", "reason"):
            # Old "Report the new dates" button mid-way: keep what they chose.
            send_message(chat_id, T("You are already reporting your new dates.") + " " + T_dyn(TAP_BUTTONS), _menu_kb())
            return True
        old_ref = u.get("_cancels") if u.get("_change") and u.get("_cancel") and step == "confirm" else None
        if old_ref:
            step1 = next((r for r in u.get("requests") or [] if r.get("ref") == u.get("_last_ref")), None)
            if step1 is not None and step1.get("change"):
                step1["step2_started"] = True
        if not old_ref:
            # From the menu or the result message: the change whose new dates are still missing.
            waiting = change_waiting(u, unsent=True)
            old_ref = (waiting.get("cancels") or waiting.get("trims")) if waiting else None
            if waiting and _nf_on(waiting):
                waiting["step2_started"] = True
        reset_answers(u)
        u["answers"] = {"_step2": True}
        if old_ref:
            u["answers"]["_replaces"] = old_ref
        ask_absence_start(chat_id, T_dyn(_STEP2_OF_2) + "\n")
        return True

    if kind == "mine":
        sub, _, ref = value.partition(":")
        if sub == "in":
            start_back_in_from(chat_id, u, ref)
        elif sub == "todo" and SIMPLE:  # (📋 More… of an older message)
            _simple_swaps(chat_id, u) or _back_to_menu(chat_id, u)
        elif sub == "one" and SIMPLE:
            _simple_one(chat_id, u, ref)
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
        # Menu on the last-step screen.
        last = next((r for r in u.get("requests") or [] if r.get("ref") == u.pop("_last_ref", None)), None)
        if step == "confirm" and last is not None and last.get("status") == "opened":
            _menu_with_note(chat_id, u, T("Nothing was sent.") if _nf_ask(last) else T("Nothing was sent unless you pressed Submit on the form."))
        else:
            _back_to_menu(chat_id, u)
        return True
    return False


# --------------------------------------------------------------------------
# Round 3, volunteer chat: newest question, idle steps, forms not sent yet,
# one row per shift, typed dates
# --------------------------------------------------------------------------

STEP_IDLE = datetime.timedelta(minutes=30)   # an unanswered question is dropped after this
UNSENT_KEEP = datetime.timedelta(hours=24)   # how long "Not sent yet" / "New dates not reported yet" stay up
NOTE_IDLE = N("That was a while ago. Let's start again.")
NOTE_OLD_CAL = N("That calendar is old. Let's start again.")
NOTE_NOT_UNDERSTOOD = N("I didn't understand that. Please tap a button.")
DATE_HELP = N("Tap it on the calendar, or type it like: <b>Dec 26</b>")
DATE_NOT_UNDERSTOOD = N("I didn't understand that date. Tap it on the calendar, or type it like: <b>Dec 26</b>")
FORGET_BTN = N("❌ Forget it")
REPORT_NEW = N("📅 Report the new dates")
_STEP2_OF_2 = N("<b>Step 2 of 2:</b> report your new dates.")
MENU_MAX_BUTTONS = 7
MENU_MORE = N("📋 More…")  # SHOW_MY_ABSENCES off: what the menu has no room for (mine:todo)
MENU_MAX_LINES = 3
# Buttons that answer the question on screen (everything else starts something of its own).
_ANSWER_KINDS = ("sickday", "sickpart", "part", "time", "reasonquick", "reason", "days", "cal", "far", "td", "early",
                 "swgive", "swwant", "swhow", "swok")
_QUESTION_KINDS = tuple(k for k in _ANSWER_KINDS if k != "td")  # "is that right?" belongs to the question above it
_ALL_CAL_STEPS = _CAL_STEPS + ("early_day", "swap_give_day", "swap_want_day")
_OPEN_STEPS = _ALL_CAL_STEPS + ("days", "range", "early", "td", "sickday", "sickpart", "part_of_day", "time_text",
                                "reason", "swap_give_part", "swap_want_part", "swap_how", "swap_ok")
_MENU_TAPS = ("latest:menu:", "mine:back", "confirm:no", "trade:menu")


def _note_sent(chat_id, res, markup, text="") -> None:
    """Remember which messages carry buttons, which one is the newest question
    and which one is the newest calendar (called for every message sent)."""
    try:
        u = users.get(chat_id)
        result = res.get("result") if isinstance(res, dict) else None
        mid = result.get("message_id") if isinstance(result, dict) else None
        rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
        if u is not None and mid:
            if SIMPLE:
                u["_last_mid"] = mid  # v4 simple: the newest message in this chat (until they write something)
                _note_forms(chat_id, u, mid, rows)
                if _is_chat_id(chat_id) and chat_id > 0:
                    _chat_note(chat_id, u, mid, markup, text)
                if rows:
                    _changed_under(chat_id, mid)  # (a message that comes in slides under the finger just the same)
            # swap direct: is the newest message in this chat another volunteer's Yes / No question?
            # (a typed "yes" / "હા" right after it answers it: see _answer_typed)
            code = next((str(b.get("callback_data"))[10:] for row in rows or [] for b in row if isinstance(b, dict)
                         and str(b.get("callback_data") or "").startswith("trade:yes:")), None)
            if code and u.get("step") != "trade_answer":  # (trade_answer: a typed answer is read there anyway)
                u["_asked"] = code
            else:
                u.pop("_asked", None)
        if u is None or not mid or not rows:
            return
        kinds = {str(b.get("callback_data") or "").partition(":")[0] for row in rows for b in row if isinstance(b, dict)}
        seen = u.setdefault("_m", [])
        if mid not in seen:
            seen.append(mid)
        del seen[:-40]
        if kinds & set(_QUESTION_KINDS) or ("goback" in kinds and "td" not in kinds):
            u["_q"] = mid
        if "cal" in kinds:
            u["_cal"] = mid
    except Exception:  # noqa: BLE001 -- never let book-keeping stop a message
        logger.exception("could not note a sent message")


def _vol_idle(u: dict) -> bool:
    """Stamp this update; True when a question was left open for more than
    STEP_IDLE and has just been dropped (the update is then handled as if
    from the menu). Sign-up and a Yes/No to another volunteer never expire."""
    now = _utcnow()
    last = u.get("_at")
    u["_at"] = now.isoformat(timespec="seconds")
    step = u.get("step")
    if (step in (None, "", "entry", "trade_answer") or step in SIGNUP_STEPS or "_np" in u
            or not has_profile(u) or needs_last_name(u) or not last):
        return False
    try:
        then = datetime.datetime.fromisoformat(last)
    except (TypeError, ValueError):
        return False
    if (then.tzinfo is None) != (now.tzinfo is None):
        then, now = then.replace(tzinfo=None), now.replace(tzinfo=None)
    if now - then <= STEP_IDLE:
        return False
    if step == "swap_how" and now - then <= UNSENT_KEEP and (u.get("_swap") or {}).get("retry"):
        return False  # "I couldn't reach the coordinators ... try again": Try again must still work
    if step == "swap_who" and now - then <= UNSENT_KEEP:
        return False  # "Who are you swapping with?": looking up a phone number takes longer than half an hour
    reset_answers(u)
    return True


def _tap_repeat(chat_id, message_id, data) -> bool:
    """is_double_tap without recording the tap."""
    key = (chat_id, message_id, data)
    step = (users.get(chat_id) or {}).get("step")
    if str(data).startswith("cal:pick") and step in ("first_day", "last_day"):
        key += (step,)
    with _tap_lock:
        at = _recent_taps.get(key)
    return at is not None and time.monotonic() - at <= DOUBLE_TAP_SECONDS


def _tap_fits(u: dict, step, kind: str, value: str) -> bool:
    """This answer button belongs to the question that is open right now."""
    if kind == "sickday":
        return step in ("sickday", "sickpart")
    if kind == "sickpart":
        return step == "sickpart"
    if kind == "part":
        return step == "part_of_day"
    if kind == "time":
        return step == "time_text"
    if kind in ("reasonquick", "reason"):
        return step == "reason"
    if kind == "days":
        if SIMPLE and value == "until" and step == "part_of_day":
            return True
        return step in (("range", "last_day") if SIMPLE else ("range",)) if value in ("just", "until") else step in ("days", "single_day", "first_day")
    if kind == "far":
        return step in _CAL_STEPS and bool(u.get("_far"))
    if kind == "td":
        td = u.get("_td") or {}
        return bool(td) and value.partition(":")[2] == str(td.get("n")) and td.get("step") == step
    if kind == "early":
        return step == "early"
    if kind == "swgive":
        return step == "swap_give_part"
    if kind == "swwant":
        return step == "swap_want_part" or (value in ("same", "backday") and step == "swap_want_day")
    if kind == "swhow":
        return step == "swap_how"
    if kind == "swok":
        return step == "swap_ok"
    return True


def _vol_tap_gate(chat_id, u: dict, cq: dict, message_id) -> bool:
    """Runs before every private-chat tap. True when the tap was answered
    here: a question left open too long, a calendar from an earlier question,
    or a button of an older message while a question is open (the work in
    progress is kept and the tap gets a one-line answer)."""
    data = cq.get("data", "")
    kind, _, value = data.partition(":")
    if _tap_repeat(chat_id, message_id, data):
        return False
    idle = _vol_idle(u)
    if kind == "goback" and not (idle or _back_ok(u, value, _lang_twin(u, message_id))):
        # ⬅️ Back on an older message: what is in progress now is not touched, its question is shown again.
        answer_callback(cq["id"], T_dyn(NOTE_NEWEST))
        if u.get("step") in (None, "", "entry") and has_profile(u) and "_np" not in u:
            if not is_double_tap(chat_id, message_id, data):
                _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        else:
            _newest_again(chat_id, u, cq, message_id)
        return True
    if not has_profile(u) or needs_last_name(u) or "_np" in u or u.get("step") in SIGNUP_STEPS:
        return False
    if idle and kind in _ANSWER_KINDS + ("goback",) and data != "cal:noop":
        answer_callback(cq["id"])
        _menu_with_note(chat_id, u, T_dyn(NOTE_IDLE))
        return True
    step = u.get("step")
    if data in _MENU_TAPS or data == "cal:noop" or kind in ("goback", "trade", "swdrop", "swcancel", "appr", "fc"):
        return False
    if step == "confirm":
        if kind in _ANSWER_KINDS:  # a second tap on a question that is already answered
            answer_callback(cq["id"], T_dyn(NOTE_NEWEST))
            _newest_again(chat_id, u, cq, message_id)
            return True
        return False
    if step not in _OPEN_STEPS:
        return False
    message_id = _lang_twin(u, message_id)  # the same question in the other language is not an "older" message
    known = message_id is not None and message_id in (u.get("_m") or [])
    if kind == "cal":
        other_cal = known and message_id != u.get("_cal")
        days_open = step in _ALL_CAL_STEPS or (SIMPLE and step == "sickday")
        if days_open and not other_cal:
            return False
        if days_open:
            answer_callback(cq["id"])
            _old_calendar(chat_id, u)
            return True
        answer_callback(cq["id"], T_dyn(NOTE_NEWEST))
        _newest_again(chat_id, u, cq, message_id)
        return True
    older = known and isinstance(u.get("_q"), int) and isinstance(message_id, int) and message_id < u["_q"]
    if older or (kind in _ANSWER_KINDS and not _tap_fits(u, step, kind, value)):
        answer_callback(cq["id"], T_dyn(NOTE_NEWEST))
        _newest_again(chat_id, u, cq, message_id)
        return True
    return False


def _newest_again(chat_id, u: dict, cq: dict, message_id) -> None:
    """r5 vol (reality a #3): a tap on an older button used to get only a
    toast (a grey line for two seconds, easily missed: "the bot is dead").
    The question that is open is sent again, as the newest message. Nothing
    they chose is lost. (A double tap gets it once.)"""
    if is_double_tap(chat_id, message_id, cq.get("data", "")):
        return
    u["_at"] = _utcnow().isoformat(timespec="seconds")
    resend_current(chat_id, u, cq.get("from", {}))


def _old_calendar(chat_id, u: dict) -> None:
    """A calendar that was sent for an earlier question: its day is never
    used. One sentence, then the first question of what is in progress."""
    step = u.get("step")
    if str(step or "").startswith("swap_"):
        _say_first(chat_id, T_dyn(NOTE_OLD_CAL))
        ask_swap_give_day(chat_id, u)
        return
    if step == "early_day" and u.get("_early"):
        start_back_in_from(chat_id, u, u["_early"], lead=T_dyn(NOTE_OLD_CAL) + "\n")
        return
    keep = {k: v for k, v in (u.get("answers") or {}).items() if k.startswith("_")}
    u["answers"] = keep
    for key in ("_range_start", "_td", "_far"):
        u.pop(key, None)
    if SIMPLE and not u.get("_cancel") and not keep:
        _say_first(chat_id, T_dyn(NOTE_OLD_CAL))
        ask_sick_day(chat_id, u)
        return
    ask_absence_start(chat_id, T_dyn(NOTE_OLD_CAL) + "\n" + (T_dyn(_STEP2_OF_2) + "\n" if keep.get("_step2") else ""))


def _passed_note(u: dict) -> str:
    """Step 2 of 'Change dates': nobody has to report days that are over."""
    if (u.get("answers") or {}).get("_step2"):
        return T("Days that have passed stay as they were.")
    return T_dyn(NOTE_PASSED)


def _cal_kb(year: int, month: int, min_date=None, u=None) -> dict:
    """The calendar with ⬅️ Back (when a question came before it) and a Menu
    button under it (absence questions)."""
    if SIMPLE:
        u = u or {}
        rows = _day_rows(u, year, month, min_date)
        if u.get("step") == "last_day" and _range_start(u) and _back_to(u) != "part_of_day":  # (there "just one day" is ⬅️ Back)
            rows = [[(T("Just {day}", day=_nice(_range_start(u))), "days:just")]] + rows
        return kb(rows + [_nav_row(u)])
    markup = build_calendar_kb(year, month, min_date=min_date)
    markup["inline_keyboard"] += kb([_nav_row(u or {})])["inline_keyboard"]
    return markup


# ---- ⬅️ Back: one step back, everything chosen before it is kept --------------
#
# u["_hist"]: the questions of the report in progress, oldest first, the open one last. Each is what the
# conversation looked like when that question was asked (its step and the answers given BEFORE it), written
# by _mark when the question goes out. Back drops the open one and asks the one before it again. It is
# plain data in the saved record, so it works after a restart; reset_answers clears it. The first question
# of a flow has nothing before it and gets no Back (🏠 Menu is right there).
# A Back button carries the step it was shown at (goback:<step>): on an older message it changes nothing
# (_vol_tap_gate). The swap questions are not part of this list.
_HIST_KEYS = ("_range_start", "_early", "_cancel", "_cancels", "_change", "_change_summary", "_undo", "cal_year", "cal_month")
_HIST_FIRST = ("sickday", "cancel_pick", "mine")  # always the first question of a flow
_LIST_STEPS = ("cancel_pick", "mine", "early", "early_day")


def _mark(u: dict, page: int = 0) -> None:
    """The question of u["step"] is being asked (again)."""
    step = u.get("step")
    hist = u.get("_hist") if isinstance(u.get("_hist"), list) else []
    at = next((i for i, h in enumerate(hist) if h.get("step") == step), None)
    if at is not None:
        hist = hist[:at]
    elif step in _HIST_FIRST or (step == "first_day" and not (hist and hist[-1].get("step") == "sickday")):
        hist = []
    u.pop("_calm", None)
    entry = {"step": step, "answers": dict(u.get("answers") or {}), "page": page}
    entry.update({k: str(u[k]) if k == "_range_start" else u[k] for k in _HIST_KEYS if u.get(k) is not None})
    u["_hist"] = hist + [entry]


def _came_from(u: dict) -> dict:
    """What a list button keeps over reset_answers: the list itself is the
    question before the next one. {} when the button was on another screen."""
    hist = u.get("_hist")
    if not (isinstance(hist, list) and hist and u.get("step") in _LIST_STEPS and hist[-1].get("step") == u["step"]):
        return {}
    hist[-1].update({k: u[k] for k in ("cal_year", "cal_month") if u.get(k)})
    return {"_hist": hist}


def _name_mark(u: dict) -> None:
    """Sign-up: the name questions asked so far (u["_nh"]), with the name each one showed."""
    if u.get("step") not in _NAME_STEPS:
        return
    seen = u.get("_nh") if isinstance(u.get("_nh"), list) else []
    if seen and seen[-1][0] == u["step"]:
        seen = seen[:-1]
    u["_nh"] = (seen + [[u["step"], u.get("_guess_first") or "", u.get("_guess_last") or ""]])[-8:]


def _back_to(u: dict) -> "str | None":
    """The step ⬅️ Back leads to from the open question; None: nothing before it."""
    step = u.get("step")
    if step in SIGNUP_STEPS:
        seen = u.get("_nh") or []
        if step in _NAME_STEPS and len(seen) > 1 and seen[-1][0] == step:
            return seen[-2][0]
        if not _draft(u).get("phone") or (has_profile(u) and "_np" not in u):
            return None
        return "phone_check" if step == "side" else "side" if step in _NAME_STEPS else None
    hist = u.get("_hist")
    if SIMPLE and step == "first_day" and u.get("_calm") and isinstance(hist, list) and [h.get("step") for h in hist] == [step]:
        return step  # "Change dates", step 2: from the whole month back to the next days
    return hist[-2].get("step") if isinstance(hist, list) and len(hist) > 1 and hist[-1].get("step") == step else None


def _back_btn(u: dict) -> tuple:
    return (T_dyn(BACK), f"goback:{u.get('step')}")


def _nav_row(u: dict) -> list:
    """The last row of a question: [⬅️ Back] [🏠 Menu], or [🏠 Menu] alone."""
    return ([_back_btn(u)] if _back_to(u) else []) + [(T_dyn(_MENU_BTN[0]), _MENU_BTN[1])]


def _back_ok(u: dict, value: str, message_id=None) -> bool:
    """This ⬅️ Back belongs to the question that is open right now."""
    if value.startswith("td."):
        td = u.get("_td") or {}
        return value[3:] == str(td.get("n")) and td.get("step") == u.get("step")
    newest = u.get("_q")
    return (value == u.get("step") and _back_to(u) is not None
            and not (isinstance(message_id, int) and isinstance(newest, int) and message_id < newest))


def _kept(u: dict, key: str) -> str:
    """What they typed at a question they have since gone back over (one tap gives it again)."""
    return str((u.get("_kept") or {}).get(key) or "").strip()


def _same_reason(u: dict) -> str:
    return _kept(u, "reason") or str((_old_absence(u) or {}).get("reason") or "").strip()


def _left_last_step(chat_id, u: dict) -> bool:
    """⬅️ Back on the last-step screen: its form is off the list from now on, exactly like a form that was
    replaced by a newer one (_after_new_request), so nobody is asked "Did you press Submit?" about it.
    False (answered here) when that form was already sent, as far as anybody told the bot: nothing to go back to."""
    ref = u.get("_last_ref")
    with _req_lock:
        rec = next((r for r in u.get("requests") or [] if ref and r.get("ref") == ref), None)
        sent = tracking_enabled() and (rec is None or rec.get("status") != "opened" or rec.get("rid")
                                       or (rec.get("fc") or {}).get("claimed"))
        if not sent and rec is not None:
            rec["gone"] = True
            rec.pop("form_url", None)
    if sent:
        if rec is None:
            _back_to_menu(chat_id, u)
        else:
            reset_answers(u)
            send_message(chat_id, _status_line(u, rec), _menu_kb())
        return False
    u.pop("_last_ref", None)
    return True


def _go_back(chat_id, u: dict, value: str, from_user=None) -> None:
    """⬅️ Back: the question before the open one, with everything chosen before it."""
    if not _back_ok(u, value):
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return
    if value.startswith("td."):  # "Which one?" after a typed date: the question it answered
        u.pop("_td", None)
        resend_current(chat_id, u, from_user)
        return
    step, to = u["step"], _back_to(u)
    if to == step:  # (the same question: only the month goes)
        u.pop("_calm", None)
        resend_current(chat_id, u, from_user)
        return
    if step in SIGNUP_STEPS:
        d = _draft(u)
        for key in ("_guess_first", "_guess_last"):
            u.pop(key, None)
        u["step"] = to
        if to == "phone_check":
            u["_guess_phone"] = d.pop("phone")  # shown back: one tap keeps it
        elif to == "side":
            d.pop("side", None)
        else:
            u["_nh"].pop()
            _step, first, last = u["_nh"][-1]
            u.update({k: v for k, v in (("_guess_first", first), ("_guess_last", last)) if v})
        resume_signup(chat_id, u, from_user)
        return
    if step == "confirm" and not _left_last_step(chat_id, u):
        return
    a = u.get("answers") or {}
    kept = dict(u.get("_kept") or {})
    kept.update({k: a[k] for k in ("reason", "time_text") if k in a})
    u["_kept"] = kept
    u["_hist"].pop()
    was = u["_hist"][-1]
    u["step"], u["answers"] = was["step"], dict(was.get("answers") or {})
    for key in ("_td", "_far"):
        u.pop(key, None)
    for key in _HIST_KEYS:
        if key.startswith("cal_") and u.get(key):
            continue  # the month they were looking at
        if key in was:
            u[key] = was[key]
        else:
            u.pop(key, None)
    page = was.get("page") or 0
    if u["step"] == "mine":
        show_my_absences(chat_id, u, page)
    elif u["step"] == "cancel_pick":
        ask_cancel_pick(chat_id, u, page)
    else:
        resend_current(chat_id, u, from_user)


# ---- how one request is worded ------------------------------------------------

def _rec_dates(rec):
    try:
        return datetime.date.fromisoformat(rec["first"]), datetime.date.fromisoformat(rec["last"])
    except (KeyError, TypeError, ValueError):
        return None, None


def _rec_when(rec: dict, button=False) -> str:
    """'Wed, Dec 30 · Morning (AM)' / 'Mon, Dec 28, 2026 to Sun, Jan 10, 2027',
    always from the request's own dates (weekday, and the year when it is not
    this year; see _nice_range). On a button a whole day is just the date.
    button="line": the button's short wording inside a sentence."""
    first, last = _rec_dates(rec)
    if first is None:
        return _old_words(rec.get("summary", ""), rec)
    if first != last:
        return _nice_range(first, last, button)
    text = _nice(first, button)
    glue = (lambda day, part: Tb("{day} · {part}", day=day, part=part)) if button else (
        lambda day, part: T("{day} · {part}", day=day, part=part))
    part = rec.get("part_of_day") or ""
    if part == PART_LABELS["after"] and rec.get("time_text"):
        text = glue(text, Tb("From {time}", time=rec['time_text']) if button else T("From {time}", time=rec['time_text']))
    elif part in (PART_LABELS["am"], PART_LABELS["pm"]):
        text = glue(text, _part_short(part, button))
    elif part == PART_LABELS["full"] and not button and rec.get("kind") != "back_in":
        text = glue(text, _part_short(part))
    return text


def _waiting_back(u: dict, rec: dict) -> "dict | None":
    """The cancel for this absence that a coordinator (or next month's
    schedule) still has to deal with, whole or from a later day on."""
    if rec.get("status") == "cancelled":
        return None
    return next((r for r in reversed(u.get("requests") or []) if r.get("kind") == "back_in"
                 and rec.get("ref") and rec.get("ref") in (r.get("cancels"), r.get("trims"))
                 and r.get("status") in ("pending", "review") and not (SIMPLE and r.get("trimmed"))), None)


def _status_line(u: dict, r: dict) -> str:
    """One short line of plain words: what is true for this shift right now."""
    when = _esc(_rec_when(r))
    status = r.get("status")
    if SIMPLE and status in ("applied", "pending", "review"):  # (what the schedule or a coordinator still has to do is not theirs)
        return result_text("back_in" if _coming_after_all(u, r) else r.get("kind"), "", _rec_when(r))
    if r.get("kind") == "back_in":
        if status == "applied":
            return T("✅ {when}: you're back on the schedule", when=when)
        if status == "review":
            return T("🟡 {when}: you said you can come. A coordinator is checking", when=when)
        if status == "pending":
            return T("🟡 {when}: you said you can come. Saved until the schedule is ready", when=when)
        return T("🟡 {when}: you said you can come. Waiting for the form", when=when)
    back = _waiting_back(u, r)
    if back is not None:
        first, _last = _rec_dates(back)
        pending = back.get("status") == "pending"
        if back.get("trims") and first:
            if pending:
                return T("🟡 {when}: you said you can come from {day}. Saved until the schedule is ready",
                         when=when, day=_nice(first))
            return T("🟡 {when}: you said you can come from {day}. A coordinator is checking", when=when, day=_nice(first))
        if pending:
            return T("🟡 {when}: you said you can come. Saved until the schedule is ready", when=when)
        return T("🟡 {when}: you said you can come. A coordinator is checking", when=when)
    if status == "applied":
        return T("✅ {when}: you're marked off", when=when)
    if status == "review" and _rows_changed(r):
        return T("🟡 {when}: marked on the schedule. A coordinator still has to check it", when=when)
    if status == "review":
        return T("🟡 {when}: NOT marked off yet. A coordinator has to do it by hand", when=when)
    if status == "pending":
        return T("🟡 {when}: saved, NOT marked off yet (that month's schedule isn't made)", when=when)
    return T("🟡 {when}: waiting for the form", when=when)


def _part_of(rec: dict) -> str:
    return _PART_KEY.get(rec.get("part_of_day") or "", "full")


def _same_shift(a: dict, b: dict) -> bool:
    return (a.get("first") == b.get("first") and a.get("last") == b.get("last")
            and (a.get("first") != a.get("last") or _overlap(0, _part_of(a), 0, _part_of(b))))


def _covers(a: dict, b: dict) -> bool:
    """The two requests share at least one shift."""
    if not (a.get("first", "") <= b.get("last", "") and b.get("first", "") <= a.get("last", "")):
        return False
    one_day = a.get("first") == a.get("last") == b.get("first") == b.get("last")
    return not one_day or _overlap(0, _part_of(a), 0, _part_of(b))


def active_shifts(u: dict, only=None) -> list:
    """Upcoming absences that count right now: each shift (dates + part of
    day) once, the newest request for it, ordered by date."""
    reqs = u.get("requests") or []
    where = {id(r): i for i, r in enumerate(reqs)}
    recs = [r for r in upcoming_absences(u, limit=None) if r.get("status") != "cancelled" and not _off_untouched(r) and (only is None or only(r))]
    out = []
    for r in sorted(recs, key=lambda r: -where.get(id(r), 0)):
        if not any(_same_shift(r, x) and (not SIMPLE or _halves(r) <= _halves(x)) and _own(u, r, x) for x in out):  # (a whole day under a newer morning: both count)
            out.append(r)
    out.sort(key=lambda r: (r.get("first", ""), r.get("last", ""), {"am": 0, "full": 1, "pm": 2}[_part_of(r)]))
    return out


def _already_off(u: dict, first, last, part: str, skip=None) -> "dict | None":
    """An absence whose form went through and that already covers these dates."""
    probe = {"first": first.isoformat(), "last": last.isoformat(),
             "part_of_day": PART_LABELS.get(part, PART_LABELS["full"])}
    for r in active_shifts(u):
        if ((r.get("status") in ("applied", "pending", "review") or _nf_on(r)) and r.get("ref") != skip
                and _same_shift(r, probe) and _waiting_back(u, r) is None and _own(u, r)):
            return r
    return None


def _already_reported(chat_id, u: dict) -> bool:
    """As soon as the day (and, where it matters, the part of the day) is
    known: already off for it? Then one sentence and the menu, before any
    further question. While the part is still unknown only an absence that
    covers the whole day counts."""
    a = u.get("answers") or {}
    dup = _duplicate_absence(u)
    if dup is None or (not a.get("part_of_day") and a.get("one_or_multiple") == "Just one day"
                       and dup.get("first") == dup.get("last") and _part_of(dup) != "full"):
        return False
    if SIMPLE and dup.get("first") == dup.get("last") and _part_of(dup) != "full" and a.get("part_of_day") != dup.get("part_of_day"):
        # Half of that day is reported and they want more of it: asked again, so the other half is one tap away.
        for key in ("part_of_day", "time_text"):
            a.pop(key, None)
        u["step"] = "part_of_day"
        _next_lead[chat_id] = _off_note(dup) + "\n\n"
        try:
            ask_part_of_day(chat_id)
        finally:
            _next_lead.pop(chat_id, None)
        return True
    _menu_with_note(chat_id, u, _off_note(dup))
    return True


def _off_note(rec: dict) -> str:
    when = _esc(_rec_when(rec))
    if SIMPLE:
        return (T("⚠️ You already told me: {when}.", when=when) if _comes_later(rec)
                else T("⚠️ You already said you can't come: {when}.", when=when))
    if rec.get("status") == "applied":
        return T("You are already marked off for {when}.", when=when)
    return T("You already reported {when}. Nothing more to do.", when=when)


def _still_note(rec: dict) -> str:
    """Under "You can come: ...": another absence of theirs holds one of those days, and that one still counts."""
    when = _esc(_rec_when(rec))
    return T("⚠️ But you will still come later: {when}.", when=when) if _comes_later(rec) else T("⚠️ But you still can't come: {when}.", when=when)


def cancelled_recently(u: dict, active: list) -> list:
    """Up to three upcoming shifts that were cancelled and not reported again."""
    today, out = _today(), []
    reqs = u.get("requests") or []
    for r in reversed(reqs):
        if r.get("kind") == "back_in" and r.get("status") == "applied":
            src = r
        elif (r.get("kind") == "absence" and r.get("status") == "cancelled" and not r.get("superseded")
              and not any(b.get("kind") == "back_in" and b.get("cancels") == r.get("ref")
                          and b.get("status") == "applied" for b in reqs)):
            src = r
        else:
            continue
        _first, last = _rec_dates(src)
        if last is None or last < today or any(_covers(src, a) for a in active):
            continue
        when = _rec_when(src, button="line")
        if when not in out:
            out.append(when)
        if len(out) == 3:
            break
    return out


# ---- a form that was shown but (as far as the bot knows) never submitted -------

def unsent_forms(u: dict) -> list:
    """Requests whose last-step screen was shown and for which no result has
    come: newest first. Gone when the form clock closes it (with a message:
    form_tick), when the dates pass, when the volunteer starts the same kind
    of report again or taps Forget it. (Approved swaps have their own line.)"""
    now, today, out = _utcnow(), _today(), []
    for r in reversed(u.get("requests") or []):
        if (r.get("status") != "opened" or r.get("rid") or r.get("gone") or r.get("swap") or r.get("swap_aid")
                or not r.get("form_url") or (r.get("fc") or {}).get("closed")):
            continue
        created = _created(r)
        first, last = _rec_dates(r)
        if created is None or last is None or last < today or (r.get("kind") == "absence" and first < today):
            continue  # never offer a form for a day that is over
        if created.tzinfo is not None and now.tzinfo is None:
            created = created.replace(tzinfo=None)
        if abs(now - created) > FORM_LEGACY and not SIMPLE:  # (simple: on the menu until its day is over)
            continue  # (r5 vol: no silent end after 24 hours any more; the form clock closes it with a message)
        out.append(r)
    return out


def _unsent_line(r: dict) -> str:
    when = _esc(_rec_when(r))
    if SIMPLE and _of_swap(r):
        return T("🟡 <b>Swap not cancelled yet:</b> {when}", when=when)
    if SIMPLE:
        return (T("🟡 <b>Not finished:</b> you can come {when}", when=when) if r.get("kind") == "back_in"
                else T("🟡 <b>Not finished:</b> {when}", when=when))
    if r.get('kind') == 'back_in':
        return T("🟡 <b>Waiting for the form:</b> you can come {when}", when=when)
    return T("🟡 <b>Waiting for the form:</b> {when}", when=when)


def _unsent_rows(r: dict, when: str = "") -> list:
    """The form button and "Forget it" of a form not sent yet; `when` names
    the shift on both when there is more than one form on the screen."""
    go = {"callback_data": f"nf:go:{r['ref']}"} if _nf_ask(r) else {"url": r["form_url"]}
    if SIMPLE and _of_swap(r):
        return [[{"text": T("❌ Finish cancelling"), **go}], [{"text": T("🔁 Keep my swap"), "callback_data": f"unsent:no:{r['ref']}"}]]
    return [[{"text": _form_label(when), **go}],
            [{"text": _forget_label(when), "callback_data": f"unsent:no:{r['ref']}"}]]


def _form_label(when: str = "") -> str:
    """'👉 Open form and press Submit', with the shift after it only when the
    whole label still fits on the button (the line above the buttons always
    names the shift; a label that is cut loses the date anyway)."""
    if SIMPLE:
        return _short_btn(T_dyn(_FINISH), when)
    if when:
        label = T("👉 Open form and press Submit · {when}", when=when)
        if _fits_button(label):
            return label
    return T_dyn(_FORM_BTN)


def _forget_label(when: str = "") -> str:
    if SIMPLE:
        return _short_btn(T_dyn(FORGET_BTN), when)
    if when:
        label = T("❌ Forget it · {when}", when=when)
        if _fits_button(label):
            return label
    return T_dyn(FORGET_BTN)


def _after_new_request(u: dict, ref) -> None:
    """Right after a last-step screen made a request: keep what is needed to
    show it again (same link, reason), retire an older unsent form for the
    same shift, and note a cancel that only covers the later part."""
    reqs = u.get("requests") or []
    rec = next((r for r in reqs if r.get("ref") == ref), None) if ref else None
    if rec is None:
        return
    if not rec.get("swap"):
        rec["form_url"] = build_prefill_url(u, ref)
        if NO_FORM:
            rec["nf"] = {"s": "ask"}
    reason = ((u.get("answers") or {}).get("reason") or "").strip()
    if reason and not rec.get("swap"):
        rec["reason"] = reason[:MAX_REASON]
    for r in reqs:
        # Started over: an older form of the same kind that was never sent is not reminded about any more.
        if (r is not rec and r.get("status") == "opened" and not r.get("rid") and r.get("kind") == rec.get("kind")
                and not r.get("swap") and not r.get("swap_aid") and not rec.get("swap")):
            r["gone"] = True
            r.pop("form_url", None)
    _mark_partial_cancel(reqs, rec)


def _mark_partial_cancel(reqs: list, rec: dict) -> None:
    """A cancel that starts after the absence's first day only shortens it:
    the earlier days stay reported (see _absence_after_result)."""
    if rec.get("kind") != "back_in" or not rec.get("cancels"):
        return
    target = next((r for r in reqs if r.get("ref") == rec["cancels"] and r.get("kind") == "absence"), None)
    if (target is not None and not target.get("swap") and target.get("first") and rec.get("first")
            and target["first"] < rec["first"] <= target.get("last", "")):
        rec["trims"] = rec.pop("cancels")


def _trim_absence(reqs: list, rec: dict) -> None:
    """A partial cancel went through: the absence now ends the day before."""
    if (rec.get("kind") != "back_in" or not rec.get("trims") or rec.get("trimmed")
            or rec.get("status") not in (("applied", "review", "pending") if SIMPLE else ("applied",))):
        return  # (simple: "needs review" is also the answer when they were not on the schedule those days: the cancel is in)
    rec["trimmed"] = True
    target = next((r for r in reqs if r.get("ref") == rec["trims"] and r.get("kind") == "absence"), None)
    first, _last = _rec_dates(target or {})
    cut, _x = _rec_dates(rec)
    if target is None or first is None or cut is None or target.get("status") == "cancelled":
        return
    end = cut - datetime.timedelta(days=1)
    if SIMPLE and target.get("last") and end >= _rec_dates(target)[1]:
        return  # (a later tap has shortened it more already)
    if end < first:
        target["status"] = "cancelled"
        return
    target["last"] = end.isoformat()
    if end == first:
        target.update(one_or_multiple="Just one day", single_day=_fmt_date(first), first_day="", last_day="",
                      part_of_day=PART_LABELS["full"])
    else:
        target["last_day"] = _fmt_date(end)
    with use_lang("en"):
        target["summary"] = _form_summary("absence", first, end, target.get("part_of_day", ""), "")
    target["sum"] = _sum_data(first, end, target.get("part_of_day", ""), "")


def _set_absence_days(r: dict, first, last, part=None) -> None:
    """Rewrite an absence record to these days (and part of day for one day)."""
    r["first"], r["last"] = first.isoformat(), last.isoformat()
    if first == last:
        if part is None:
            part = r.get("part_of_day") if r.get("one_or_multiple") == "Just one day" else ""
        r.update(one_or_multiple="Just one day", single_day=_fmt_date(first), first_day="", last_day="",
                 part_of_day=part or PART_LABELS["full"])
    else:
        r.update(one_or_multiple="Multiple days", single_day="", first_day=_fmt_date(first), last_day=_fmt_date(last),
                 part_of_day="")
    with use_lang("en"):
        r["summary"] = _form_summary("absence", first, last, r.get("part_of_day", ""), r.get("time_text", ""))
    r["sum"] = _sum_data(first, last, r.get("part_of_day", ""), r.get("time_text", ""))


def _apply_edited_cancel(reqs: list, rec: dict) -> None:
    """A cancel whose days or part of day were changed on the form went
    through: it takes back exactly what it names, from whichever absence(s)
    hold those shifts. What is still off stays listed, with its own button:
    Jan 5-15 minus Jan 5-13 leaves Jan 14-15; a whole day minus the afternoon
    leaves the morning; a morning is untouched by an afternoon-only cancel.
    Caller holds _req_lock."""
    if rec.get("kind") != "back_in" or not rec.get("edited") or rec.get("status") != "applied" or rec.get("trimmed"):
        return
    rec["trimmed"] = True
    c_first, c_last = _rec_dates(rec)
    if c_first is None:
        return
    c_part = _part_of(rec) if c_first == c_last else "full"
    one = datetime.timedelta(days=1)
    for r in list(reqs):
        a_first, a_last = _rec_dates(r)
        if (r.get("kind") != "absence" or r.get("superseded") or a_first is None
                or r.get("status") not in ("applied", "pending", "review") or a_last < c_first or c_last < a_first):
            continue
        if c_part != "full":
            if a_first != a_last:
                # final review: half a day inside a longer absence. That half comes back; the other half
                # of that day and every other day stay off, each as a line (and a button) of its own.
                parts = []
                if a_first < c_first:
                    parts.append((a_first, c_first - one, None))
                parts.append((c_first, c_first, PART_LABELS["pm" if c_part == "am" else "am"]))
                if a_last > c_first:
                    parts.append((c_first + one, a_last, None))
                at = reqs.index(r)
                owner = _ref_index.get(r.get("ref"))
                for n, (p_first, p_last, p_part) in enumerate(parts[1:], 1):
                    piece = {k: v for k, v in r.items() if k not in ("rid", "ref", "form_url", "seen")}
                    piece["ref"] = _new_ref()
                    piece["seen"] = list(r.get("seen") or [])
                    piece["one_or_multiple"] = "Multiple days"  # (so a one-day piece is a whole day unless a part is given)
                    _set_absence_days(piece, p_first, p_last, p_part)
                    reqs.insert(at + n, piece)
                    if owner is not None:
                        _ref_index[piece["ref"]] = owner
                _set_absence_days(r, *parts[0])
                continue
            a_part = _part_of(r)
            if a_part == c_part:
                r["status"] = "cancelled"
            elif a_part == "full":
                _set_absence_days(r, a_first, a_last, PART_LABELS["pm" if c_part == "am" else "am"])
            continue
        before = (a_first, min(a_last, c_first - one)) if a_first < c_first else None
        after = (max(a_first, c_last + one), a_last) if a_last > c_last else None
        if before is None and after is None:
            r["status"] = "cancelled"
            continue
        if before is not None and after is not None:
            # The middle was taken out: the later days become a record of their own.
            tail = {k: v for k, v in r.items() if k not in ("rid", "ref", "form_url", "seen")}
            tail["ref"] = _new_ref()
            tail["seen"] = list(r.get("seen") or [])
            _set_absence_days(tail, after[0], after[1])
            reqs.insert(reqs.index(r) + 1, tail)
            owner = _ref_index.get(r.get("ref"))
            if owner is not None:
                _ref_index[tail["ref"]] = owner
        keep = before or after
        _set_absence_days(r, keep[0], keep[1])


def _day_month_flipped(rec: dict, first, last) -> bool:
    """The form's dates are the picked ones with day and month swapped (a phone
    that reads 1/12 as December 1). In a range one of the two may be unchanged."""
    def swapped(day):
        try:
            return day.replace(month=day.day, day=day.month)
        except ValueError:
            return day
    a, b = _rec_dates(rec)
    return a is not None and (first, last) != (a, b) and first in (a, swapped(a)) and last in (b, swapped(b))


def _near_dates(rec: dict, first, last) -> bool:
    """The form's dates overlap the picked dates or lie within 3 days of them."""
    a, b = _rec_dates(rec)
    if a is None:
        return False
    gap = datetime.timedelta(days=3)
    return first <= b + gap and a <= last + gap


# ---- "Change dates": step 1 is in, the new dates are not ----------------------

def change_waiting(u: dict, unsent: bool = False) -> "dict | None":
    """The step-1 cancel of a 'Change dates' whose form went through while no
    new dates were reported (24 hours at most, or until 'No new dates').
    unsent=True also counts a step 1 whose form has not come back yet."""
    now = _utcnow()
    reqs, found = u.get("requests") or [], []
    for i in range(len(reqs) - 1, -1, -1):
        r = reqs[i]
        if (r.get("kind") != "back_in" or not r.get("change") or r.get("no_new")
                or r.get("status") not in ("sent", "applied", "pending", "review") + (("opened",) if unsent else ())):
            continue
        created = _created(r)
        if created is None:
            continue
        if created.tzinfo is not None and now.tzinfo is None:
            created = created.replace(tzinfo=None)
        old = r.get("cancels") or r.get("trims")
        went = ("sent", "applied", "pending", "review", "cancelled")
        if abs(now - created) > UNSENT_KEEP or any(
                x.get("kind") == "absence" and x.get("status") in went
                and (x.get("replaces") == old and old or x in reqs[i + 1:]) for x in reqs):
            continue  # too long ago, or an absence was reported since (the new dates, an undo, any other day)
        found.append(r)
    return max(found, key=lambda r: str(r.get("created"))) if found else None  # (an answer moves a request to the end: that is not the newest)


def _old_absence(u: dict) -> "dict | None":
    """Step 2 of 'Change dates': the absence that is being replaced."""
    ref = (u.get("answers") or {}).get("_replaces")
    return next((r for r in u.get("requests") or [] if r.get("ref") == ref and r.get("kind") == "absence"), None) if ref else None


# ---- the menu ------------------------------------------------------------------

def _not_done(u: dict, swaps: list, every: bool = False) -> list:
    """What is not done yet, as (line, button rows): swaps in progress, forms not sent, new dates still missing."""
    out = list(swaps)
    # (they said "I pressed Submit", or it was handed on: nothing to tap)
    unsent = [r for r in unsent_forms(u) if not (r.get("fc") or {}).get("claimed") or (r["fc"].get("esc") and not r["fc"].get("told"))]
    for r in unsent if every else unsent[:1]:
        out.append((_unsent_line(r), _unsent_rows(r, _rec_when(r, button=True) if swaps or (every and len(unsent) > 1) else "")))
    waiting = change_waiting(u)
    if waiting is not None and not any(x.get("kind") == "absence" for x in unsent):
        line = T("⚠️ <b>New dates not reported yet.</b>")
        out.append((line, [[(T_dyn(REPORT_NEW), "change:new")], [(T("❌ No new dates"), f"change:none:{waiting['ref']}")]]))
    return out


def _simple_swaps(chat_id, u: dict) -> bool:
    """🔁 Swap my shift, while a swap is going on: what it is and one Cancel. (Owner, Dec 26: not on the menu, no "More…":
    "If it's not in front of them they won't click it.") False: there is none, ask for the day at once."""
    items = _swap_menu(chat_id, u, parts=True) if SWAP_ENABLED else []
    if not items:
        return False
    reset_answers(u)
    u["step"] = "entry"
    send_message(chat_id, "\n".join(ln for ln, _rows in items),
                 kb([row for _ln, rows in items for row in rows] + [[(T("🔁 New swap"), "entry:swapnew")], [_menu_btn()]]))
    return True


def _simple_menu(u: dict, hello: str, _lines: str, swaps: list, top=None):
    """Three buttons. Above them at most ONE thing, and only when THEY have to do something now: another volunteer's question,
    a form not finished, new dates still missing. A swap that only waits is under 🔁 Swap my shift."""
    note = u.pop("_menu_note", "")
    lines, rows = [list(x) for x in top] if top else ([], [])
    if not lines and not rows:
        must = [x for x in _not_done(u, swaps) if any(isinstance(b, dict) and "t.me/share" not in str(b.get("url")) for row in x[1] for b in row)
                or any(not isinstance(b, dict) and str(b[1]).startswith("change:") for row in x[1] for b in row)]
        if must:
            lines, rows = [must[0][0]], list(must[0][1])
            if note in (T("Nothing was sent."), T("Nothing was sent unless you pressed Submit on the form.")):
                note = ""
    forgot = u.pop("_forgot", None)
    if forgot and note:
        rows.insert(0, [(T("↩️ Undo"), f"unsent:undo:{forgot}")])
    rows += [[(T("🤒 Can't come"), "entry:sick")]] + ([[(T_dyn(MENU_SWAP), "entry:swap")]] if SWAP_ENABLED else [])
    rows += [[(T_dyn(MENU_MINE), "mine:list")]]
    test = "\n" + T("<i>Test mode: today is treated as {date}.</i>", date=_nice_y(_TEST_TODAY)) if _TEST_TODAY else ""
    text = (hello + (note + "\n" if note else "") + ("\n".join(lines) + "\n\n" if lines else "")
            + T("<b>What do you need?</b>") + test)
    return text, rows


def _menu_parts(u: dict, hello: str, swap_lines: str, swap_rows: list, top=None):
    """Text and buttons of the menu: one status block of at most three short
    lines (things that need a tap first), at most seven buttons, never the
    same label twice. Everything that does not fit is in My absences."""
    if SIMPLE:
        return _simple_menu(u, hello, swap_lines, swap_rows, top)
    note = u.pop("_menu_note", "")
    lines, ctx, soft = [], [], []
    if top:
        # swap direct: another volunteer's question is the first line and the first button until it is answered
        lines += top[0]
        ctx += top[1]
    unsent = unsent_forms(u)
    if unsent:
        twin = any(isinstance(b, dict) and b.get("url") for row in swap_rows for b in row)
        lines.append(_unsent_line(unsent[0]))
        ctx += _unsent_rows(unsent[0], _rec_when(unsent[0], button=True) if twin else "")
        if note in (T("Nothing was sent."), T("Nothing was sent unless you pressed Submit on the form.")):
            note = ""  # the line above says it
    lines += [ln for ln in swap_lines.split("\n") if ln.strip()]
    ctx += swap_rows
    waiting = change_waiting(u)
    if any(x.get("kind") == "absence" for x in unsent):
        waiting = None  # the new dates are the form in the first line
    if waiting is not None:
        lines.append(T("⚠️ <b>New dates not reported yet.</b>"))
        ctx += [[(T_dyn(REPORT_NEW), "change:new")], [(T("❌ No new dates"), f"change:none:{waiting['ref']}")]]
    can_cancel = cancel_enabled()
    for old in _half_changed(u) if can_cancel else []:
        if any(x.get("kind") == "back_in" and old["ref"] in (x.get("cancels"), x.get("trims")) for x in unsent):
            continue  # its cancel form is the "Not sent yet" line above
        lines.append(T("⚠️ You are also still marked off for {when}.", when=_esc(_rec_when(old, button="line"))))
        soft.append([(T("↩️ I can come · {when}", when=_rec_when(old, button=True)), f"latest:cancel:{old['ref']}")])
    latest = latest_absence(u)
    back = latest_back_in(u)
    reqs = u.get("requests") or []
    if back is not None and (latest is None or reqs.index(back) > reqs.index(latest)):
        # The newest thing they did was a cancel: show that, with a way back.
        lines.append(_status_line(u, back))
        if latest is not None and _waiting_back(u, latest) is None and not _covers(back, latest):
            lines.append(_status_line(u, latest))  # e.g. back early from a trip: the days still off
        latest = None
        if waiting is None:
            soft.append([(T("🤒 Undo: I can't come · {when}", when=_rec_when(back, button=True)), f"latest:undo:{back['ref']}")])
    tail = []
    if latest is not None:
        lines.append(_status_line(u, latest))
        if can_cancel and _waiting_back(u, latest) is None:
            soft.append([(T("↩️ I can come · {when}", when=_rec_when(latest, button=True)), f"latest:cancel:{latest['ref']}")])
            if not latest.get("swap"):  # (a swap's dates were agreed and approved: it is cancelled, not changed)
                tail.append([(T_dyn(LATEST_CHANGE), f"latest:change:{latest['ref']}")])
    soft += tail
    base = [[(T_dyn(MENU_SICK), "entry:sick")], [(T_dyn(MENU_PLANNED), "entry:planned")]]
    if SWAP_ENABLED:
        base.append([(T_dyn(MENU_SWAP), "entry:swap")])
    if can_cancel and any(r is not latest and _waiting_back(u, r) is None for r in active_shifts(u)):
        # The general one opens the list of the other absences. Nothing to cancel: no button that leads nowhere.
        base.append([(T_dyn(MENU_CANCEL), "entry:cancel")])
    if SHOW_MY_ABSENCES:
        base.append([(T_dyn(MENU_MINE), "mine:list")])
    base.append([(T("👤 My details"), "profile:show")])
    # final review: the five core actions (can't come, away later, swap, My
    # absences, My details) are ALWAYS on the menu. Only the general "I can
    # come after all" gives way (My absences has one per shift). Context
    # buttons that do not fit are behind My absences, and the menu says so.
    if len(ctx) + len(base) > MENU_MAX_BUTTONS:
        base = [row for row in base if row[0][1] != "entry:cancel"]
    room = max(0, MENU_MAX_BUTTONS - len(base))

    def split(space):
        kept, cut, i = [], [], 0
        while i < len(ctx):
            # a form button and the stop button under it stay together: both on the menu, or both behind it
            pair = isinstance(ctx[i][0], dict) and ctx[i][0].get("url") and i + 1 < len(ctx)
            if not pair and not isinstance(ctx[i][0], dict) and ctx[i][0][1] == "change:new" and i + 1 < len(ctx):
                pair = True  # "Report the new dates" and "No new dates"
            group = ctx[i:i + (2 if pair else 1)]
            i += len(group)
            if cut or len(kept) + len(group) > space:
                cut += group
            else:
                kept += group
        return kept, cut

    kept, cut = split(room)
    more = []
    if cut and not SHOW_MY_ABSENCES:
        # open items: no My absences to put the rest behind -> one "📋 More…" button that opens the list of
        # what is waiting (forms not sent, swaps in progress). It takes one of the menu's seven places.
        room = max(0, room - 1)
        kept, cut = split(room)
        more = [[(T_dyn(MENU_MORE), "mine:todo")]]
    seen, rows = set(), []
    for row in (kept + soft)[:room] + more + base:
        # (the same label twice only for two different forms whose date did not fit on the button:
        #  they stand in the order of the lines above)
        label = ((row[0]["text"], row[0].get("url") or row[0].get("callback_data")) if isinstance(row[0], dict)
                 else row[0][0])
        if label not in seen:
            seen.add(label)
            rows.append(row)
    who = ""
    if u.get("first_name") and u.get("side") in SIDE_LABELS:
        name = html.escape(f"{u['first_name']} {u.get('last_name', '')}".strip(), quote=False)
        who = "\n<i>" + T("{name} · {side}", name=name, side=T_dyn(SIDE_SHORT[u['side']])) + "</i>"
    test = ""
    if _TEST_TODAY:  # UAT only
        test = "\n" + T("<i>Test mode: today is treated as {date}.</i>",
                        date=_nice_y(_TEST_TODAY))  # (open items 9: was 'Thu Dec 24, 2026', not the bot's date format)
    block = "\n".join(lines[:MENU_MAX_LINES])
    if SHOW_MY_ABSENCES and (cut or len(lines) > MENU_MAX_LINES):
        # (still at most three lines: the last one says where the rest is)
        block = "\n".join(lines[:MENU_MAX_LINES - 1] + [T("👉 More is waiting in 🗓 My absences.")])
    elif more:
        block = "\n".join(lines[:MENU_MAX_LINES - 1] + [T("👉 More is waiting: tap 📋 More…")])
    text = (hello + (note + "\n" if note else "") + (block + "\n\n" if block else "")
            + T("What do you need to do?") + who + test)
    return text, rows


# ---- My absences -----------------------------------------------------------------

def _mine_rows(u: dict, start: int, twin: bool = False, absences: bool = True):
    """Lines and buttons of My absences: forms not sent yet, then one row per
    shift with what is true for it now (absences=False: the forms only).
    Returns (lines, rows, start, more)."""
    recs = active_shifts(u) if absences else []
    total = len(recs)
    start = start if 0 <= start < total else 0
    recs = recs[start:start + MY_ABSENCES_MAX]
    more = total - start - len(recs)
    lines, rows = [], []
    unsent = unsent_forms(u) if start == 0 else []
    for r in unsent:
        lines.append(_unsent_line(r))
        rows += _unsent_rows(r, _rec_when(r, button=True) if len(unsent) > 1 or twin else "")
    for r in recs:
        line = _status_line(u, r)
        if SWAP_ENABLED and r.get("swap"):
            line = T("{line} · 🔁 swap for {shift}", line=line, shift=_esc(_take_words(r.get("swap_take"), r['swap'], r)))
        lines.append(line)
        if not cancel_enabled():
            continue
        when = _rec_when(r, button=True)
        if _waiting_back(u, r) is not None:
            rows.append([(T("🤒 Undo: I can't come · {when}", when=when), f"mine:undo:{r['ref']}")])
        else:
            rows.append([(T("↩️ I can come · {when}", when=when), f"mine:in:{r['ref']}")])
    return lines, rows, start, more


# ---- typed dates ---------------------------------------------------------------

_MONTH_FULL_RE = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
                  r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_WEEKDAY_RE = (r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|"
               r"sat(?:urday)?|sun(?:day)?)")
_ORD = r"(?:st|nd|rd|th)?"
_JOIN = r"\s*(?:-|–|to|till|until|and|&)\s*"
_DATE_TOKEN_RE = re.compile(
    rf"(?P<r1>\b(?P<r1a>\d{{1,2}}){_ORD}{_JOIN}(?P<r1b>\d{{1,2}}){_ORD}\s+(?:of\s+)?(?P<r1m>{_MONTH_FULL_RE})\b\.?)"
    rf"|(?P<r2>\b(?P<r2m>{_MONTH_FULL_RE})\b\.?\s+(?P<r2a>\d{{1,2}}){_ORD}{_JOIN}(?P<r2b>\d{{1,2}}){_ORD}\b"
    rf"(?!\s*(?:of\s+)?{_MONTH_FULL_RE}\b)(?!\s*[/.\-]\s*\d))"
    r"|(?P<num>(?<![\d/.\-])(?P<n1>\d{1,2})\s*[/\-.]\s*(?P<n2>\d{1,2})(?:\s*[/\-.]\s*(?P<ny>\d{4}|\d{2}))?(?![\d/])(?!\s*[ap]m\b))"
    rf"|(?P<dm>\b(?P<dmd>\d{{1,2}}){_ORD}\s+(?:of\s+)?(?P<dmm>{_MONTH_FULL_RE})\b\.?(?:\s*,?\s+(?P<dmy>\d{{4}})\b)?)"
    rf"|(?P<md>\b(?P<mdm>{_MONTH_FULL_RE})\b\.?\s+(?P<mdd>\d{{1,2}}){_ORD}\b(?:\s*,?\s+(?P<mdy>\d{{4}})\b)?)"
    r"|(?P<dat>\bday after (?:tomorrow|tmrw)\b)"
    r"|(?P<tod>\b(?:today|tonight)\b)"
    r"|(?P<tom>\b(?:tomorrow|tmrw|tomorow|tommorow|tommorrow)\b)"
    rf"|(?P<wd>\b(?:(?P<wdp>this|next|coming)\s+)?(?P<wdn>{_WEEKDAY_RE})\b)"
    r"|(?P<ord>\b(?P<od>\d{1,2})(?:st|nd|rd|th)\b(?!\s+half))"
    r"|(?P<bare>^\s*(?P<bd>\d{1,2})\s*$)")
# "Dec 28, 29, 30": every number after a comma or "and" is a day of the same month.
_DAY_LIST_RE = re.compile(rf"\b({_MONTH_FULL_RE})\b\.?\s+(\d{{1,2}}){_ORD}\s*(?:,|\band\b|&)\s*(?:and\s+)?(\d{{1,2}}){_ORD}(?![\d/:.])(?!\s*(?:[ap]\.?m\b|(?:of\s+)?{_MONTH_FULL_RE}\b))")
_LIST_DAY_RE = re.compile(rf"(?<![\d/:.\-])\b(\d{{1,2}}){_ORD}\s*(?:,|\band\b|&)\s*(?:and\s+)?(?=(\d{{1,2}}){_ORD}\s+(?:of\s+)?({_MONTH_FULL_RE})\b)")  # "28, 29 Dec"
_WEEKDAY_NUM = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_ABSENT_WORDS = _QUICK_ABSENCE_TRIGGERS + (
    "away", "india", "out of town", "out of station", "leave", "off", "fever", "not well", "unwell", "ill",
    "trip", "travel", "vacation", "holiday", "can't make", "cant make", "cannot make", "not able", "unable",
    "not be there", "not be in", "hospital", "doctor", "appointment")
_SICK_WORDS = ("sick", "fever", "not well", "unwell", "ill")
_COME_BACK_RE = re.compile(r"\b(?:can come|will come|coming|back early|am back|i'm back|im back|come after all|cancel)\b")
_FUZZY_DAY_RE = re.compile(r"\b(?:not|after|before|next|till|until|through|thru|week|weekend)\b")
_GREETINGS = {"hi", "hello", "hey", "menu", "start", "jai swaminarayan", "jsn", "jay swaminarayan", "help", "?"}
_THANKS_RE = re.compile(r"^(?:ok\s+)?(?:thanks?(?:\s+you)?|thank\s*u|thx|ty|ok|okay|great|good|done|🙏|👍)[\s.!🙏]*$")


def _has_word(t: str, words) -> bool:
    return any(re.search(r"(?<![a-z])" + re.escape(k) + r"(?![a-z])", t) for k in words)


def _next_day_of_month(n: int, base):
    d = base
    for _ in range(366):
        if d.day == n:
            return d
        d += datetime.timedelta(days=1)
    return None


def _month_day(month: int, day: int, year, base):
    for y in ([year] if year else [base.year, base.year + 1]):
        try:
            d = datetime.date(y, month, day)
        except ValueError:
            continue
        if year or d >= base:
            return d
    return None


def _just_over(day) -> bool:
    """This day, a year earlier, was in the last weeks."""
    try:
        return 0 < (_today() - day.replace(year=day.year - 1)).days <= 60
    except ValueError:  # (Feb 29)
        return False


_CLOCK_RE = re.compile(r"(?<![\d:./\-])(\d{1,2})(?:\s*[:.]\s*([0-5]\d))?(?![\d/])(?:\s*[ap]\.?\s?m\b\.?)?")


def _typed_time(text, day) -> "str | None":
    """What they typed at "What time will you come?", as they typed it; None when it is not a time (a date, a phone number)."""
    t = _norm(text)
    if re.fullmatch(r"(?:[01]\d|2[1-3])[0-5]\d", t):  # 1730 (not 2027)
        return t
    sure = lambda m: re.search(r"[:.]\s*\d|m\b", m.group(0))  # noqa: E731 (5:30, 5pm; a bare 5 is not enough next to a date)
    clock = [m for m in _CLOCK_RE.finditer(t) if sure(m)]
    alone = re.fullmatch(r"\d{1,2}(?:\s*(?:-|–|to|or)\s*\d{1,2})?", t)
    named = None if alone else read_dates(_CLOCK_RE.sub(lambda m: " " if sure(m) else m.group(0), t))
    if named is not None:  # "tomorrow 5pm" is a time when it is that very day, "Dec 30" is not
        if not clock or named["kind"] != "one" or named["first"] != day:
            return None
        return clock[0].group(0).strip()
    nums = [int(x) for x in re.findall(r"\d+", re.sub(r"(\d)\s*[:.]\s*[0-5]\d(?!\d)", r"\1", t))]
    return text.strip()[:40] if nums and max(nums) <= 24 and "/" not in t else None


def _token_dates(m, base, day_first):
    """The date(s) one matched piece stands for, on or after base. Returns a
    list of dates; two entries with the flag 'either' mean day/month order is
    unclear; [] when it is no real date."""
    g = m.groupdict()
    today = _today()
    month_of = lambda word: _MONTH_WORDS.get(word[:3])  # noqa: E731
    if g["r1"] or g["r2"]:
        a, b, word = (g["r1a"], g["r1b"], g["r1m"]) if g["r1"] else (g["r2a"], g["r2b"], g["r2m"])
        first = _month_day(month_of(word), int(a), None, base)
        last = _month_day(month_of(word), int(b), None, first) if first else None
        return [first, last] if first and last else [], "range"
    if g["num"]:
        a, b = int(g["n1"]), int(g["n2"])
        year = int(g["ny"]) + (2000 if len(g["ny"]) == 2 else 0) if g["ny"] else None
        us, intl = _month_day(a, b, year, base) if a <= 12 else None, _month_day(b, a, year, base) if b <= 12 else None
        if us and intl and us != intl:
            if day_first is None:
                return [us, intl], "either"
            return [intl if day_first else us], ""
        return [d for d in (us or intl,) if d], ""
    if g["dm"] or g["md"]:
        word, day, year = (g["dmm"], g["dmd"], g["dmy"]) if g["dm"] else (g["mdm"], g["mdd"], g["mdy"])
        d = _month_day(month_of(word), int(day), int(year) if year else None, base)
        return ([d] if d else []), ""
    if g["dat"]:
        return [today + datetime.timedelta(days=2)], ""
    if g["tod"]:
        return [today], "plain"
    if g["tom"]:
        return [today + datetime.timedelta(days=1)], "plain"
    if g["wd"]:
        want = _WEEKDAY_NUM[g["wdn"][:3]]
        start = base + datetime.timedelta(days=1) if g["wdp"] == "next" and base == today else base
        return [start + datetime.timedelta(days=(want - start.weekday()) % 7)], ""
    d = _next_day_of_month(int(g["od"] or g["bd"]), base) if 1 <= int(g["od"] or g["bd"]) <= 31 else None
    return ([d] if d else []), ""


def read_dates(text, base=None) -> "dict | None":
    """What a typed message says about days. None when it names no day, else
    {"kind": "one", "first"} / {"kind": "range", "first", "last"} /
    {"kind": "either", "first", "other"} (5/1: May 1 or Jan 5?) /
    {"kind": "past", "first"} / {"kind": "unclear"}; "plain" is set for a bare
    today / tomorrow and "part" (am / pm / full) when one day names its half.
    Without a year a date is the next such day on or after base (today)."""
    t = _norm(text)
    while _DAY_LIST_RE.search(t):
        t = _DAY_LIST_RE.sub(r"\1 \2 & \1 \3", t, count=1)
    while (m := _LIST_DAY_RE.search(t)) and not re.search(rf"\b{_MONTH_FULL_RE}\.?\s*$", t[:m.start()]):
        t = f"{t[:m.start()]}{m.group(1)} {m.group(3)} & {t[m.end():]}"
    t = t.replace(",", " , ")
    t = re.sub(r"(\d/\d{1,2}(?:/\d{2,4})?)\s*[-–]\s*(?=\d{1,2}/\d)", r"\1 to ", t)  # 12/31-1/2
    t = re.sub(r"(?<![\d/.\-])(\d{1,2})/(\d{1,2})\s*[-–]\s*(\d{1,2})(?![\d/.\-])", r"\1/\2 to \1/\3", t)  # 1/5-9
    today, start = _today(), base
    base = base or today
    found = list(_DATE_TOKEN_RE.finditer(t))
    if not found:
        return None
    day_first = None
    for m in found:
        if m.group("num"):
            a, b = int(m.group("n1")), int(m.group("n2"))
            if a > 12 >= b:
                day_first = True
            elif b > 12 >= a and day_first is None:
                day_first = False
    days, flags, joins, cursor, prev_end = [], [], [], base, None
    for m in found:
        got, flag = _token_dates(m, cursor, day_first)
        if not got:
            return {"kind": "unclear"}
        if prev_end is not None:
            joins.append(t[prev_end:m.start()].strip(" ,"))
        prev_end = m.end()
        if flag == "range":
            days += got
            joins.append("to")
            flags += ["", ""]
        elif flag == "either":
            ahead = [d for d in got if d >= today and (d.year, d.month) <= _cal_limit()]
            if len(found) == 1 and len(ahead) == 2:
                return {"kind": "either", "first": min(got), "other": max(got)}
            got = ahead[:1] or got[:1]
            days += got
            flags.append("")
        else:
            days += got
            flags.append(flag)
        cursor = days[-1]
    limit = _cal_limit()
    if any(d < today for d in days):
        return {"kind": "past", "first": min(days)}
    if SIMPLE and start is None and _just_over(days[0]) and not re.search(r"\b20\d\d\b|/\d\d?/\d\d\b", t):
        return {"kind": "past", "first": days[0]}  # ("Dec 23" on Dec 24 is yesterday, not next year)
    if any((d.year, d.month) > limit for d in days):
        return {"kind": "unclear"}
    rest = _DATE_TOKEN_RE.sub(" ", t)
    if len(days) == 1:
        if start is None and (re.search(r"\b(?:until|till|til|upto|up to|through|thru)\s*$", t[:found[0].start()]) or re.match(r"\s*until\b", t[found[0].end():])):
            return {"kind": "unclear"}  # ("until Jan 5": the last day, and nobody said the first one)
        out = {"kind": "one", "first": days[0], "plain": flags[0] == "plain"}
        part = _part_word(rest, sentence=True)
        if part:
            out["part"] = part
        return out
    step_ok = True
    for i, join in enumerate(joins):
        a, b = days[i], days[i + 1]
        if re.fullmatch(r"(?:to|till|til|until|through|thru|upto|up to|-|–|—)", join):
            step_ok = step_ok and b >= a
        elif re.fullmatch(r"(?:and|&|\+|or|)", join):
            step_ok = step_ok and b == a + datetime.timedelta(days=1)
        else:
            step_ok = False
    if not step_ok:
        return {"kind": "unclear"}
    if days[0] == days[-1]:
        return {"kind": "one", "first": days[0], "plain": False}
    return {"kind": "range", "first": days[0], "last": days[-1]}


def _ask_typed(chat_id, u: dict, step, got: dict, src: str, text: str = "") -> None:
    """Show what was understood from a typed date and ask before going on."""
    n = int(u.get("_tdn") or 0) % 1000 + 1
    u["_tdn"] = n
    td = {"n": n, "step": step, "src": src, "first": got["first"].isoformat(),
          "last": got["last"].isoformat() if got.get("last") else "", "part": got.get("part") or ""}
    if src == "menu":
        td["sick"] = _has_word(_norm(text), _SICK_WORDS)
    if got["kind"] == "either":
        td["other"] = got["other"].isoformat()
    u["_td"] = td
    if SIMPLE and not td.get("other"):
        _typed_answer(chat_id, u, "yes")  # ("Is this right?" with the days on it is the last question anyway)
        return
    send_message(chat_id, *_typed_screen(td))


def _typed_screen(td: dict):
    """(text, buttons) of "Is that right?" / "Which one?" for the typed date
    kept in u["_td"] (dates only: worded when shown)."""
    n = td.get("n")
    first = datetime.date.fromisoformat(td["first"])
    if td.get("other"):
        other = datetime.date.fromisoformat(td["other"])
        # (step "td": typed at the menu, so 🏠 Menu is the way back)
        nav = ([(T_dyn(BACK), f"goback:td.{n}")] if td.get("step") != "td" else []) + [(T("🏠 Menu"), "latest:menu:")]
        return T("Which one?"), kb([[(_nice(first, True), f"td:a:{n}")], [(_nice(other, True), f"td:b:{n}")], nav])
    when = _nice_range(first, datetime.date.fromisoformat(td["last"])) if td.get("last") else _nice(first)
    if td.get("part") in ("am", "pm"):
        when = T("{day} · {part}", day=when, part=_part_name(td["part"]))
    if td.get("src") == "menu":
        ask = T("<b>{when}</b>: you can't come. Is that right?", when=when)
    elif td.get("src") == "early":
        ask = T("You can come from <b>{when}</b>. Is that right?", when=when)
    else:
        ask = T("📅 <b>{when}</b>. Is that right?", when=when)
    rows = [[(T("✅ Yes"), f"td:yes:{n}")], [(T("❌ No"), f"td:no:{n}")]]
    if td.get("step") == "range":
        # Here "No" starts again at the calendar; Back keeps the day they had tapped. (Elsewhere "No" IS one step back.)
        rows.append([(T_dyn(BACK), f"goback:td.{n}"), (T("🏠 Menu"), "latest:menu:")])
    return ask, kb(rows)


def _typed_date(chat_id, u: dict, step, text: str) -> None:
    """A typed answer at a calendar question."""
    td = u.get("_td") if (u.get("_td") or {}).get("step") == step else None
    if td and (typed_yes(text) or typed_no(text)):
        _typed_answer(chat_id, u, "yes" if typed_yes(text) else "no")
        return
    u.pop("_far", None)
    u.pop("_td", None)
    start = _range_start(u) if step in ("last_day", "range") else None
    got = read_dates(text, start)
    if got is None or got["kind"] == "unclear" or (got["kind"] == "range" and step != "first_day"):
        _ask_again(chat_id, u, T_dyn(DATE_NOT_UNDERSTOOD))
    elif got["kind"] == "past":
        _ask_again(chat_id, u, _passed_note(u) + " " + T_dyn(DATE_HELP))
    elif got["kind"] == "either":
        _ask_typed(chat_id, u, step, got, "cal")
    elif start and got["first"] < start:
        _ask_again(chat_id, u, T("The last day must be {day} or later.", day=_nice(start)))
    elif got["kind"] == "one" and step in _CAL_STEPS and got["first"] > _today() + FAR_AHEAD:
        u["_far"] = got["first"].isoformat()
        send_message(chat_id, *_far_screen(got["first"]))
    elif got["kind"] == "one" and got.get("plain") and _just_day(_norm(text)):
        _date_chosen(chat_id, u, "last_day" if step == "range" else step, got["first"])
    else:
        if step == "range":
            got = {"kind": "range", "first": start, "last": got["first"]} if got["first"] > start else got
        _ask_typed(chat_id, u, step, got, "cal")


def _far_screen(day):
    """(text, buttons) of "Did you mean <date>?" for a typed date far ahead."""
    return (T("Did you mean <b>{day}</b>?", day=_nice_y(day)),
            kb([[(T("✅ Yes"), "far:yes")], [(T("❌ No"), "far:no")]]))


def _typed_answer(chat_id, u: dict, value: str) -> None:
    """Yes / No (or one of the two dates) under 'Is that right?'."""
    td = u.pop("_td", None) or {}
    step, src = td.get("step"), td.get("src")
    first = datetime.date.fromisoformat(td["other"] if value == "b" else td["first"])
    last = datetime.date.fromisoformat(td["last"]) if td.get("last") else None
    if first < _today():
        _menu_with_note(chat_id, u, T_dyn(NOTE_PASSED))
        return
    yes = value in ("yes", "a", "b")
    if src == "menu":
        if not yes:
            _menu_with_note(chat_id, u, T("OK. Please tap what you need:"))
            return
        reset_answers(u)
        reason = "Sick" if td.get("sick") else ""
        if last and last != first:
            u["answers"] = {"one_or_multiple": "Multiple days", "first_day": _fmt_date(first),
                            "last_day": _fmt_date(last), "part_of_day": "", "reason": reason}
            u["step"] = "confirm"
            ask_confirm(chat_id, u)
            return
        u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(first), "reason": reason, "_quick": True}
        part = td.get("part") or ("" if TODAY_ASK_PART else "full")
        if part:
            _part_chosen(chat_id, u, "sickpart", part)
        else:
            u["step"] = "sickpart"
            ask_today_part(chat_id)
        return
    if src == "early":
        if yes:
            start_back_in_from(chat_id, u, u.get("_early"), from_day=first)
        else:
            start_back_in_from(chat_id, u, u.get("_early"))
        return
    if src == "sick":
        if not yes:
            ask_sick_day(chat_id, u)
            return
        if last and last != first:
            u["answers"] = {"one_or_multiple": "Multiple days", "first_day": _fmt_date(first),
                            "last_day": _fmt_date(last), "part_of_day": ""}
            after_dates(chat_id, u)
            return
        u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(first)}
        part = td.get("part") or ("" if TODAY_ASK_PART else "full")
        if part:
            _part_chosen(chat_id, u, "sickpart", part)
        else:
            u["step"] = "sickpart"
            ask_today_part(chat_id)
        return
    # At a calendar question.
    if not yes:
        lead = T("OK. Tap it on the calendar, or type it like: <b>Dec 26</b>") + "\n"
        if step == "single_day":
            _next_lead[chat_id] = lead
            ask_single_day(chat_id, u)
        elif step == "last_day" and _range_start(u):
            _next_lead[chat_id] = lead
            ask_last_day(chat_id, u, min_date=_range_start(u))
        else:
            keep = {k: v for k, v in (u.get("answers") or {}).items() if k.startswith("_")}
            u["answers"] = keep
            u.pop("_range_start", None)
            ask_absence_start(chat_id, lead)
        return
    a = u["answers"]
    if last and last != first:
        a.pop("single_day", None)
        a.update(one_or_multiple="Multiple days", first_day=_fmt_date(first), last_day=_fmt_date(last), part_of_day="")
        u.pop("_range_start", None)
        after_dates(chat_id, u)
        return
    _date_chosen(chat_id, u, "last_day" if step == "range" else step, first, echo=False)


def _menu_typed(chat_id, u: dict, text: str) -> bool:
    """A message typed while nothing is in progress. True when answered here
    (False: the plain menu follows)."""
    t = _norm(text)
    if any(k in t for k in _QUICK_NOT_ANYWHERE) or text.startswith("/"):
        return False
    rest = t
    for k in _QUICK_ABSENCE_TRIGGERS:
        rest = rest.replace(k, " ")
    absent = _has_word(t, _ABSENT_WORDS)
    if _COME_BACK_RE.search(rest) or re.fullmatch(r"(?:i am |i'm |im )?back", t):
        # "I can come from Wednesday": their own absences, as buttons.
        reset_answers(u)
        mine = [r for r in active_shifts(u) if _waiting_back(u, r) is None] if cancel_enabled() else []
        named = read_dates(text)
        if (len(mine) == 1 and mine[0].get("first") != mine[0].get("last") and named and named["kind"] == "one"
                and max(mine[0]["first"], _today().isoformat()) < named["first"].isoformat() <= mine[0]["last"]):
            # "I can come from Wednesday" during a trip: ask about exactly that day.
            u["step"], u["_early"] = "early", mine[0]["ref"]
            _ask_typed(chat_id, u, "early", named, "early")
        elif mine:
            ask_cancel_pick(chat_id, u)
        else:
            _menu_with_note(chat_id, u, T_dyn(NOTE_NOT_UNDERSTOOD))
        return True
    got = read_dates(text)
    if got is None:
        word = t.strip(" .!")
        if absent:
            reset_answers(u)
            ask_sick_day(chat_id, u)
        elif _THANKS_RE.match(word):
            reset_answers(u)
            send_message(chat_id, "🙏", _menu_kb())
        elif word in _GREETINGS or not word or text.startswith("/"):
            return False
        else:
            _menu_with_note(chat_id, u, T_dyn(NOTE_NOT_UNDERSTOOD))
        return True
    reset_answers(u)  # a stale cancel / change / swap flag must never leak in
    if got["kind"] == "unclear":
        if absent:
            ask_absence_start(chat_id, T("Please tap the day on the calendar.") + "\n")
        else:
            _menu_with_note(chat_id, u, T_dyn(NOTE_NOT_UNDERSTOOD))
    elif got["kind"] == "past":
        _menu_with_note(chat_id, u, T_dyn(NOTE_PASSED))
    elif (got["kind"] == "one" and got.get("plain") and any(k in t for k in _QUICK_ABSENCE_TRIGGERS)
          and not _FUZZY_DAY_RE.search(rest)):
        # "sick today pm": today / tomorrow cannot be misread, straight on.
        u["answers"] = {"one_or_multiple": "Just one day", "single_day": _fmt_date(got["first"]),
                        "reason": "Sick" if "sick" in t else "", "_quick": True}
        part = _part_word(t, sentence=True) if TODAY_ASK_PART else "full"
        if part:
            _part_chosen(chat_id, u, "sickpart", part)
        else:
            u["step"] = "sickpart"
            ask_today_part(chat_id)
    else:
        u["step"] = "td"
        _ask_typed(chat_id, u, "td", got, "menu", text)
    return True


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

_SWAP_PART = {"am": N("Morning (AM)"), "pm": N("Afternoon (PM)"), "full": N("Whole day")}
_PART_KEY = {PART_LABELS[k]: k for k in ("am", "pm", "full")}
# An approved swap's form result is matched on its exact date for this long.
SWAP_MATCH_WINDOW = datetime.timedelta(days=7)
_YES_WORDS = ("yes", "y", "ok", "okay", "sure", "fine", "haan", "ha", "haa", "👍")
_NO_WORDS = ("no", "n", "na", "nahi", "👎")
_MENU_BTN = (N("🏠 Menu"), "latest:menu:")
_TRADE_MENU = (N("🏠 Menu"), "trade:menu")
# Optional allow-list: only these Telegram user ids may answer in the
# coordinators' group. Empty = anyone in the group (as before).
SWAP_APPROVERS = {int(x) for x in re.split(r"[,;\s]+", os.environ.get("SWAP_APPROVERS", "")) if x.lstrip("-").isdigit()}
_FORM_BTN = N("👉 Open form and press Submit")
_LAST_STEP = N("Tap 👉 below, then press the <b>Submit</b> button at the very bottom of the form. Nothing changes before that.")
_STALE_BUTTON = N("That button is from an earlier step.")
_STEP1_TEXT = N("<b>Step 1 of 3.</b> Which day is the shift you <b>can't do</b>? Tap the date:")
_FINISH = N("✅ Finish")
_SEND_HOW = N("👉 <b>Not sent.</b> Tap below, choose them, press <b>Send</b>.")
_FINISH_HOW = N("👉 Tap <b>✅ Finish</b>, then press <b>Submit</b> on the form.")
# (the other volunteer's form came in, then this one cancelled)
_S_BACK_OUT = N("❌ {name} cancelled the swap.\n🔴 Don't come: {given}\nCan you come {shift}?")
_S_CAN_YOU = N("Can you come {shift}?")
_S_HELD = N("🟡 <b>Your swap is not approved yet.</b>")
_S_COME = N("Please come: {shift}")  # their own shift is on after all
_S_NOT_YET = N("⏰ <b>Swap not approved yet.</b>")
_S_NOT_OK = N("❌ <b>Swap not approved.</b>")
_S_CANCELLED = N("❌ Swap cancelled.")
_S_THEY_CANCELLED = N("❌ {name} cancelled the swap.")
_S_THEY_CANT = N("❌ {name} can't swap.")
_S_ON_AGAIN = N("🎉 <b>Your swap is on again.</b>")
_S_TRY_AGAIN = N("⚠️ <b>Not sent.</b> Please try again.")
_ASKS_YOU = N("🟡 <b>{name}</b> asks to swap shifts with you.")
LEAD_SIMPLE = N("🎉 <b>Your swap is approved.</b>")
_WAIT_OK = N("I'll message you when it's approved.")
_STEP2_TEXT = N("<b>Step 2 of 3.</b> Which day do you want <b>instead</b>? Tap the date:")
# First words of the message that hands a volunteer the form button of a swap (see _swap_deliver).
LEAD_APPROVED = N("⚠️ <b>Approved by {name}, but NOT done yet:</b> one more step.")
LEAD_NOT_SENT = N("⚠️ <b>NOT done yet:</b> one more step.")
LEAD_SAID_YES = N("🤝 {name} said <b>Yes</b>.")


BACK = N("⬅️ Back")      # one step back; everything chosen before it is kept


def _menu_btn() -> tuple:
    return (T_dyn(_MENU_BTN[0]), _MENU_BTN[1])


def _trade_menu() -> tuple:
    return (T_dyn(_TRADE_MENU[0]), _TRADE_MENU[1])


def _part_name(part, button: bool = False) -> str:
    """'Morning (AM)' / 'Afternoon (PM)' / 'Whole day' in the current language
    (button=True: as worded on a button)."""
    if part not in _SWAP_PART:
        return str(part or "")
    return Tb_dyn(_SWAP_PART[part]) if button else T_dyn(_SWAP_PART[part])
_bot_username_cache = {}
_unmatched_rids: list = []


def bot_username() -> str:
    if BOT_USERNAME:
        return BOT_USERNAME
    if "name" not in _bot_username_cache:
        try:
            name = ((call("getMe", {}) or {}).get("result") or {}).get("username", "") or ""
        except Exception:  # noqa: BLE001
            name = ""
        if not name:
            return ""  # (Telegram did not answer: asked again next time)
        _bot_username_cache["name"] = name
    return _bot_username_cache["name"]


def _esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def _shift_text(day_text: str, part: str, button: bool = False) -> str:
    """'Sat, Jan 9 · Morning (AM)' from M/D/YYYY text and am/pm/full, in the
    current language (button=True: as worded on a button)."""
    if button:
        return Tb("{day} · {part}", day=_nice(day_text, True), part=_part_name(part, True))
    return T("{day} · {part}", day=_nice(day_text), part=_part_name(part))


# ---- shifts that EARLIER builds stored as English words -------------------------
# Records made before "sum" / "swap_take" / "want_day" existed hold their shift
# as the text that build showed ("Tue, Dec 29 · Afternoon (PM)", "Wed, Dec 30 ·
# AM", "Mon, Jan 4 to Sun, Jan 10, 2027", "Wed, Dec 30 Morning → Afternoon",
# "... (swap with Mina Desai)"). Shown as stored, that is English inside a
# Gujarati screen and a date without its year after New Year. So: read the
# text back into dates and parts and word it now, for whoever reads it. A
# text that cannot be read is shown exactly as it was stored.
_OLD_DATE = (r"(?P<wd{n}>Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,? (?P<mon{n}>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* "
             r"(?P<day{n}>\d{{1,2}})(?:,? (?P<year{n}>20\d\d))?")
_OLD_PART_WORDS = {"am": "am", "morning (am)": "am", "morning": "am", "am only": "am",
                   "pm": "pm", "afternoon (pm)": "pm", "afternoon": "pm", "pm only": "pm",
                   "whole day": "full", "full day": "full"}
_OLD_PART = r"(?:Morning \(AM\)|Afternoon \(PM\)|Morning|Afternoon|Whole day|Full day|AM only|PM only|AM|PM)"
_OLD_SHIFT_RE = re.compile(
    "^" + _OLD_DATE.format(n="") + rf"(?:(?: ·)? (?P<part>{_OLD_PART})| · From (?P<time>.+?))?(?: \(swap with (?P<with>.+)\))?$")
_OLD_RANGE_RE = re.compile("^" + _OLD_DATE.format(n="1") + r" (?:to|–|-) " + _OLD_DATE.format(n="2") + "$")
_OLD_SWAP_RE = re.compile(rf"^(?P<give>.+?) → (?P<take>.+)$")
_OLD_BARE_PART_RE = re.compile(rf"^{_OLD_PART}$")
_OLD_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_OLD_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _old_near(near=None) -> "datetime.date":
    """The day a stored text's year is worked out from: the record's own
    date (a date, ISO or M/D/YYYY text, or a record with first / created)."""
    if isinstance(near, dict):
        for key in ("first", "last", "created", "at"):
            try:
                return datetime.date.fromisoformat(str(near.get(key) or "")[:10])
            except ValueError:
                continue
        return _today()
    if isinstance(near, datetime.datetime):
        return near.date()
    if isinstance(near, datetime.date):
        return near
    if isinstance(near, str) and near:
        try:
            return datetime.date.fromisoformat(near[:10])
        except ValueError:
            return _parse_mdy(near) or _today()
    return _today()


def _old_date(m, n: str, near) -> "datetime.date | None":
    """One 'Wed, Dec 30[, 2026]' of a stored text as a date. Without a year:
    the year (the record's own, the one before or the one after) in which
    that day falls on that weekday, the one nearest the record's date."""
    month = _OLD_MONTHS.index(m.group("mon" + n)[:3].lower()) + 1
    day, wd = int(m.group("day" + n)), _OLD_WEEKDAYS.index(m.group("wd" + n)[:3].lower())
    if m.group("year" + n):
        years = [int(m.group("year" + n))]
    else:
        years = sorted((near.year - 1, near.year, near.year + 1), key=lambda y: abs((datetime.date(y, 6, 30) - near).days))
    found = []
    for y in years:
        try:
            d = datetime.date(y, month, day)
        except ValueError:
            continue
        if d.weekday() == wd:
            found.append(d)
    if not found:
        return None  # the weekday fits no year near the record: not a text of ours, leave it alone
    return min(found, key=lambda d: abs((d - near).days))


def _old_shift(text, near=None) -> "dict | None":
    """A stored shift text as data: {"first", "last" (dates), "part" (am / pm
    / full / ""), "time", "with"}; None when it is not one of the wordings
    an earlier build produced."""
    text = " ".join(str(text or "").split())
    if not text or len(text) > 160:
        return None
    near = _old_near(near)
    m = _OLD_RANGE_RE.match(text)
    if m:
        last = _old_date(m, "2", near)
        first = _old_date(m, "1", last or near)
        if first is None or last is None or last < first:
            return None
        return {"first": first, "last": last, "part": "", "time": "", "with": ""}
    m = _OLD_SHIFT_RE.match(text)
    if not m:
        return None
    day = _old_date(m, "", near)
    if day is None:
        return None
    return {"first": day, "last": day, "part": _OLD_PART_WORDS.get((m.group("part") or "").lower(), ""),
            "time": (m.group("time") or "").strip(), "with": (m.group("with") or "").strip(),
            "short": bool(m.group("part")) and " · " not in text}


def _old_words(text, near=None) -> str:
    """A shift text stored by an earlier build, worded NOW in the current
    language (dates with today's rule for the year). Anything that cannot be
    read comes back exactly as stored."""
    raw = str(text or "")
    try:
        m = _OLD_SWAP_RE.match(" ".join(raw.split()))
        if m:
            # "Wed, Dec 30 Morning → Afternoon" / "Wed, Dec 30 Morning → Sat, Jan 2 Afternoon"
            give = _old_shift(m.group("give"), near)
            if give is None or not give["part"] or give["first"] != give["last"]:
                return raw
            take_text = m.group("take").strip()
            g = (_fmt_date(give["first"]), give["part"])
            if _OLD_BARE_PART_RE.match(take_text):
                return _short_swap(g, (g[0], _OLD_PART_WORDS[take_text.lower()]))
            take = _old_shift(take_text, give["first"])
            if take is None or not take["part"] or take["first"] != take["last"]:
                return raw
            return _short_swap(g, (_fmt_date(take["first"]), take["part"]))
        got = _old_shift(raw, near)
        if got is None:
            return raw
        if got["first"] != got["last"]:
            return _nice_range(got["first"], got["last"])
        day = _fmt_date(got["first"])
        if got.get("short") and got["part"]:
            out = _short_shift(day, got["part"])
        elif got["part"]:
            out = _shift_text(day, got["part"])
        elif got["time"]:
            out = T("{day} · {part}", day=_nice(day), part=T("From {time}", time=got["time"]))
        else:
            out = _nice(day)
        return T("{shift} (swap with {name})", shift=out, name=got["with"]) if got["with"] else out
    except Exception:  # noqa: BLE001 -- wording an old record must never break a screen
        logger.exception("An old shift text could not be worded again; shown as stored")
        return raw


def _old_take(instead, near=None):
    """(M/D/YYYY, am|pm|full) of the shift an old solo-swap record took, from
    its stored English text; (None, None) when it cannot be read."""
    got = _old_shift(instead, near)
    if got is None or not got["part"] or got["first"] != got["last"] or got["with"]:
        return None, None
    return _fmt_date(got["first"]), got["part"]


def _take_words(take, fallback: str = "", near=None) -> str:
    """The shift somebody takes in a swap, from data ({"day": M/D/YYYY,
    "part": am|pm|full, "with": the other volunteer's name or ""}), in the
    current language: 'Sat, Jan 2 · Afternoon (PM) (swap with Mina Desai)'.
    `fallback` is the English text older records stored instead."""
    if isinstance(take, dict) and take.get("day") and take.get("part"):
        shift = _shift_text(take["day"], take["part"])
        return T("{shift} (swap with {name})", shift=shift, name=take["with"]) if take.get("with") else shift
    return _old_words(fallback, near) if fallback else ""


def _partner_shift_words(rec: dict) -> str:
    """The other volunteer's shift of a two-person swap (kept on a request
    record), in the current language."""
    if rec.get("partner_day") and rec.get("partner_part"):
        return _shift_text(rec["partner_day"], rec["partner_part"])
    return _old_words(rec.get("partner_shift") or "", rec)


def _full_name(u: dict) -> str:
    return f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()


# ---- whose is it? (Dec 27) People change their name, phone number or side, and a family shares one Telegram account. What was
# sent, asked or agreed before stays with the details it was made with: "who" = [first name, last name, phone, side] on every
# request, swap and swap question. Without it (an older version's): from its form, or else what the bot knows now.
_WHO = ("first_name", "last_name", "phone", "side")


def _who(u: dict) -> list:
    return [str(u.get(k) or "") for k in _WHO]


def _then(u: dict, rec) -> dict:
    """The volunteer with the details this request / swap / question was made with (a copy: only to read)."""
    rec = rec if isinstance(rec, dict) else {}
    who = rec.get("who")
    if not (isinstance(who, list) and len(who) == 4 and who[0]):
        who, q = _who(u), dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(rec.get("form_url") or "").query))
        sent = next((x["as"] for x in (rec.get("nf"), rec.get("auto"), rec.get("re")) if isinstance(x, dict) and x.get("as")), None)
        words = str(rec.get("name") or "").split()
        if q.get(FIELD_IDS["first_name"]):
            side = next((k for k, v in SIDE_LABELS.items() if _choice(v) == q.get(FIELD_IDS["side"])), who[3])
            who = [q[FIELD_IDS["first_name"]], q.get(FIELD_IDS["last_name"], ""), q.get(FIELD_IDS["phone"], ""), side]
        elif sent and sent[1] and (_digits(who[2])[-10:], who[0].lower()) != (sent[0], sent[1].lower()):
            who = [sent[1], who[1], sent[0], who[3]]
        elif words and rec.get("side"):  # (a swap's record)
            who = (who[:2] if rec["name"] == _full_name(u) else [" ".join(words[:-1]) or words[0], words[-1] if words[1:] else ""]) + [who[2], rec["side"]]
    return dict(u, **dict(zip(_WHO, (str(x or "") for x in who))))


def _one_person(a: dict, b: dict) -> bool:
    """The schedule takes them for one person (the script's rule: the first name decides; "Jay" / "Jayesh" or a typo is the same one)."""
    if a.get("side") != b.get("side"):
        return False
    (fa, la, pa, _s), (fb, lb, pb, _t) = ([re.sub(r"\s+", " ", x).strip().lower() for x in _who(v)] for v in (a, b))
    if _digits(pa)[-10:] != _digits(pb)[-10:] and la != lb:
        return False
    x, y = fa.split(" ")[0], fb.split(" ")[0]
    return fa == fb or x == y and len(x) > 1 or min(len(x), len(y)) >= 3 and x[:3] == y[:3] and (
        x.startswith(y) or y.startswith(x) or difflib.SequenceMatcher(None, x, y).ratio() >= 0.8)


def _own(u: dict, rec, like=None) -> bool:
    """This record is about the same person as `like` (another record of theirs; None: who they are now)."""
    return rec is like or _one_person(_then(u, rec), u if like is None else _then(u, like))


def _keep_who(chat_id, u: dict) -> None:
    """Their details are about to change: everything made before keeps the old ones. Caller holds _req_lock."""
    mine = [x for x in list(u.get("requests") or []) + list((u.get("approvals") or {}).values()) + list((u.get("trades") or {}).values()) if isinstance(x, dict)]
    for x in mine + [rec["partner"] for _c, _a, _aid, rec in _partner_swaps(chat_id)]:
        if not x.get("who"):
            x["who"] = _who(_then(u, x))


def _other_name(rec: dict) -> str:
    """The name on this request when it is somebody else's than the one they have now (only the side was wrong: that side), else ""."""
    u = users.get(_ref_index.get(rec.get("ref"))) or {}
    if not has_profile(u) or _own(u, rec):
        return ""
    v = _then(u, rec)
    return _full_name(v) if _full_name(v).lower() != _full_name(u).lower() else T_dyn(SIDE_SHORT[v["side"]]) if v["side"] in SIDE_SHORT else ""


def _overlap(day1, part1, day2, part2) -> bool:
    """Two shifts on the same day that share at least one half."""
    return day1 == day2 and (part1 == part2 or "full" in (part1, part2))


def _swap_days(rec: dict) -> list:
    """The days a coordinator's answer has to come before: the shift given up, the other one's, and while nobody has answered
    also the shift they take by themselves (Dec 28 for this afternoon: tomorrow there is nothing left to approve)."""
    days = [rec.get("give_day")] + ([rec["partner"].get("day")] if rec.get("partner") else [])
    return days + ([rec["want_day"]] if SIMPLE and rec.get("status") == "pending" and not rec.get("partner") and rec.get("want_day") else [])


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
    return _old_words(rec.get("summary", ""), rec)


def _say_first(chat_id, text) -> None:
    """A sentence whose next screen follows at once. v4 simple: on top of that screen, in one message."""
    if not SIMPLE:
        send_message(chat_id, text)
    elif text != T_dyn(NOTE_STALE):  # (an old button: the screen that follows is the answer)
        _next_lead[chat_id] = _next_lead.get(chat_id, "") + text + "\n\n"


def _say_then_menu(chat_id, u, text) -> None:
    """A button that no longer applies: say why, then the menu. Whatever the
    volunteer is in the middle of is kept (they get a Menu button instead)."""
    if u.get("step") in (None, "", "entry"):
        _say_first(chat_id, text)
        _back_to_menu(chat_id, u)
    else:
        # (the question they are in the middle of is kept: say where to go on)
        if SIMPLE:
            return _ask_again(chat_id, u, text)
        send_message(chat_id, text + " " + T_dyn(STALE_NEXT), kb([[_menu_btn()]]))


def _busy_elsewhere(u: dict, code=None) -> bool:
    """The volunteer is in the middle of something other than answering this
    swap link: their step and answers must be left alone."""
    step = u.get("step")
    if step in (None, "", "entry", "profile_view"):
        return False
    return not (step == "trade_answer" and (code is None or u.get("_trade") == code))


def _come_on(chat, day, part=None) -> bool:
    """v4 simple: "Please come: <their own shift>" is said only for a day still ahead, and never to somebody who reported
    that they can't come that day."""
    when, u = _parse_mdy(day), users.get(chat) or {}
    return when is not None and when >= _today() and _away_on(u, day, part, plain=True) is None and not (NO_FORM and _taken_back(chat, day, part))


def _own_shift(chat, day, part) -> bool:
    """The schedule said it once: that shift is theirs anyway, whatever swap they took it in."""
    own = lambda rec: {*(rec.get("own") or []), *(k for k, j in (rec.get("jobs") or {}).items() if j.get("had") or j.get("own"))}  # noqa: E731
    return any(p["key"] in own(rec) and p["chat"] == chat and p["take"][0] == day and p["take"][1] in (part, "full")
               for owner, u in list(users.items()) if isinstance(u, dict) for rec in list((u.get("approvals") or {}).values())
               if isinstance(rec, dict) and own(rec) for p in _swap_people(owner, rec))


def _L_back_out(name, target: dict, rec, give) -> list:
    """The other one cancelled after their form had gone in. "Don't come" only for a shift that was theirs through this swap alone."""
    chat, day, part = target["partner_chat"], target.get("single_day"), _part_of(target)
    p = next((x for x in _swap_people(target.get("swap_owner"), rec) if x["chat"] == chat), None) if rec else None
    if p is None or not (_own_shift(chat, day, part) or _taken_again(target.get("swap_aid"), p)):
        return _L(_S_BACK_OUT, name=name, shift=give, given=_L_esc(_L_req_shift(target)))
    head = _L(_S_THEY_CANCELLED, name=name)
    return (_L_come(head, chat, day, part) if part != "full" else [head]) + ["\n", _L(_S_CAN_YOU, shift=give)]


def _taken_back(chat, day, part) -> bool:
    """That shift was theirs only through another swap, and that one is off."""
    with _req_lock:
        if _own_shift(chat, day, part):
            return False
        mine = [(rec, p) for owner, u in users.items() if isinstance(u, dict) for rec in (u.get("approvals") or {}).values()
                if rec.get("by") and (owner == chat or (rec.get("partner") or {}).get("chat") == chat) for p in _swap_people(owner, rec)
                if p["chat"] == chat and p["take"][0] == day and _overlap(0, p["take"][1], 0, part)]
        return bool(mine) and all(rec.get("back") or rec.get("status") != "approved" for rec, _p in mine)


def _L_come(head: dict, chat, day, part) -> list:
    """What happened to the swap + the one thing that follows from it for them, as data."""
    return [head] + (["\n", _L(_S_COME, shift=_L_shift(day, part))] if _come_on(chat, day, part) else [])


def _T_come(head: str, chat, day, part) -> str:
    return head + ("\n" + T_dyn(_S_COME, shift=_shift_text(day, part)) if _come_on(chat, day, part) else "")


def _req_come(rec: dict, head: str) -> str:
    """_T_come for the shift a swap's form gives up (rec: the form, or the form that cancels it)."""
    first, _last = _rec_dates(rec)
    return _T_come(head, _ref_index.get(rec.get("ref")), _fmt_date(first) if first else "", _part_of(rec))


def _swap_cal_markup(u, year, month) -> dict:
    """The calendar of a swap question, on any month: "Same day" above it and
    "Back" under it stay there when the volunteer turns the page."""
    if SIMPLE:
        rows = kb(_day_rows(u, year, month))["inline_keyboard"]
        nav = ([(T_dyn(BACK), "swwant:backday")] if u.get("step") == "swap_want_day"
               else ([(T_dyn(BACK), "entry:swapnew")] if u.get("_calm") else []) + [_menu_btn()])  # Back: the short list of days again
        return {"inline_keyboard": rows + kb([nav])["inline_keyboard"]}
    rows = build_calendar_kb(year, month)["inline_keyboard"]
    sw = u.get("_swap") or {}
    if u.get("step") == "swap_want_day":
        if sw.get("give_part") in ("am", "pm"):
            other = _part_name("pm" if sw["give_part"] == "am" else "am", True)
            rows = [[{"text": T("Same day, {part} instead", part=other), "callback_data": "swwant:same"}]] + rows
        rows = rows + [[{"text": T_dyn(BACK), "callback_data": "swwant:backday"}]]
    return {"inline_keyboard": rows}


def _swap_calendar(chat_id, u, text, around=None, keep_month=False):
    today = _today()
    day = around if around and around > today else today
    if not keep_month:
        u.pop("_calm", None)
    if keep_month and u.get("cal_year") and u.get("cal_month"):
        day = datetime.date(u["cal_year"], u["cal_month"], 1)  # shown again: the month they were looking at
    u["cal_year"], u["cal_month"] = day.year, day.month
    send_message(chat_id, text, _swap_cal_markup(u, day.year, day.month))


def _part_rows(prefix: str, whole: bool = True):
    if SIMPLE:  # one under the other: "Afternoon (PM)" is cut on half a row
        return [[(T_dyn(PART_BUTTONS[k]), f"{prefix}:{k}")] for k in SIMPLE_PARTS[:3 if whole else 2]]
    rows = [[(T_dyn(PART_BUTTONS["am"]), f"{prefix}:am"), (T_dyn(PART_BUTTONS["pm"]), f"{prefix}:pm")]]
    if whole:
        rows.append([(T("Whole day"), f"{prefix}:full")])
    return rows


def _swap_q(u: dict) -> str:
    """v4 simple: the two calendar questions of a swap."""
    sw = u.get("_swap") or {}
    if u.get("step") == "swap_give_day":
        return T("<b>Which shift can't you do?</b>")
    return T("<b>Which day instead?</b>") + "\n" + T("🔴 You give up: {shift}", shift=_shift_text(sw["give_day"], sw["give_part"]))


def _by_noon(time_text) -> bool:
    """"I'll come later that day", and it is 12 noon or earlier (only when the time says so beyond doubt)."""
    m = re.fullmatch(r"\s*(\d{1,2})(?:[:.]([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?|noon)\s*", i18n.gu_digits(str(time_text or "")).lower())
    if not m or not 1 <= int(m[1]) <= 12:
        return False
    return int(m[1]) < 12 if m[3][0] == "a" else int(m[1]) == 12 and not int(m[2] or 0)


def _away_on(u: dict, day, part=None, plain: bool = False) -> "dict | None":
    """The absence this volunteer already reported for that shift (part None: for that whole day). plain: not a swap's."""
    d = _parse_mdy(day)
    if d is None:
        return None
    for r in active_shifts(u):
        if r.get("status") not in ("sent", "applied", "pending", "review") or _coming_after_all(u, r) or plain and r.get("swap_aid") or not _own(u, r) \
                or any(b.get("cancels") == r.get("ref") for b in _nf_backs(u, r)):  # (they said a moment ago that they can come)
            continue
        first, last = _rec_dates(_still_away(u, r))
        back = _waiting_back(u, r)
        if back is not None and _rec_dates(back)[0]:
            last = min(last, _rec_dates(back)[0] - datetime.timedelta(days=1))  # back early from a trip
        if first is None or not first <= d <= last:
            continue
        mine = "full" if first != last else _part_of(r)
        if first == last and r.get("part_of_day") == PART_LABELS["after"] and _by_noon(r.get("time_text")):
            mine = "am"  # they come at 10am: the afternoon is still theirs to swap
        if mine == "full" or (part and _overlap(0, mine, 0, part)):
            return r
    return None


def _swap_away(chat_id, u: dict, key: str, part=None) -> bool:
    """A swap for a day they already said they can't come: said at once, and the calendar stays."""
    sw = u["_swap"]
    if not SIMPLE or _away_on(u, sw[key + "_day"], part) is None and not (
            NO_FORM and key == "want" and part and (_swap_conflict(chat_id, u, sw["want_day"], part) or _approved_hit(u, sw["want_day"], part))):  # (they are just giving that shift away)
        return False
    day = _nice(sw[key + "_day"])
    for k in (key + "_day", key + "_part"):
        sw.pop(k, None)
    u["step"] = f"swap_{key}_day"
    _swap_calendar(chat_id, u, T("⚠️ <b>You already said you can't come on {day}.</b> Pick another day.", day=day) + "\n\n" + _swap_q(u),
                   keep_month=True)
    return True


def ask_swap_give_day(chat_id, u):
    if SIMPLE:
        reset_answers(u)
        u["_swap"], u["step"] = {}, "swap_give_day"
        _swap_calendar(chat_id, u, _swap_q(u))
        return
    reset_answers(u)
    u["_swap"] = {}
    u["step"] = "swap_give_day"
    _swap_calendar(chat_id, u, T_dyn(_STEP1_TEXT))


def _simple_half(chat_id, u, key: str) -> None:
    send_message(chat_id, T("<b>Morning or afternoon?</b>") + "\n" + _nice(u["_swap"][key + "_day"]),
                 kb(_part_rows("sw" + key) + [[(T_dyn(BACK), f"sw{key}:back")]]))


def _ask_swap_give_part(chat_id, u):
    if SIMPLE:
        _simple_half(chat_id, u, "give")
        return
    day = u["_swap"]["give_day"]
    send_message(chat_id, T("Is your shift on {day} in the <b>morning (AM)</b> or the <b>afternoon (PM)</b>?", day=_nice(day)),
                 kb(_part_rows("swgive") + [[(T_dyn(BACK), "swgive:back")]]))


def _ask_swap_want_part(chat_id, u):
    if SIMPLE:
        _simple_half(chat_id, u, "want")
        return
    day = u["_swap"]["want_day"]
    send_message(chat_id, T("On {day}, do you want the <b>morning (AM)</b> or the <b>afternoon (PM)</b>?", day=_nice(day)),
                 kb(_part_rows("swwant") + [[(T_dyn(BACK), "swwant:back")]]))


def swap_day_picked(chat_id, u, step, picked, message_id):
    if picked < _today():
        # (never reached from a tap: _absence_button answers a day that is over first. Kept as a guard,
        #  with the same words.)
        _ask_again(chat_id, u, _passed_note(u) + " " + T("Please tap a date on the calendar."))
        return
    day = _fmt_date(picked)
    sw = u.get("_swap")
    if step == "swap_give_day":
        sw = u.setdefault("_swap", {})
        sw["give_day"] = day
        if _swap_away(chat_id, u, "give"):
            return
        u["step"] = "swap_give_part"
        if message_id:
            edit_message(chat_id, message_id, T("Shift I can't do: <b>{day}</b>", day=_nice(picked)))
        _ask_swap_give_part(chat_id, u)
        return
    if step == "swap_want_day":
        if not sw or not sw.get("give_day") or sw.get("give_part") not in _SWAP_PART:
            _back_to_menu(chat_id, u)
            return
        if day == sw["give_day"] and sw["give_part"] == "full":
            _say_first(chat_id, T("That's the same day you can't do. Please pick a different day."))
            ask_swap_want_day(chat_id, u)
            return
        sw["want_day"] = day
        if _swap_away(chat_id, u, "want"):
            return
        if message_id:
            edit_message(chat_id, message_id, T("Day I want instead: <b>{day}</b>", day=_nice(picked)))
        if day == sw["give_day"]:
            # Same day: it can only be the other half, so don't ask.
            sw["want_part"] = "pm" if sw["give_part"] == "am" else "am"
            if _swap_away(chat_id, u, "want", sw["want_part"]):
                return
            ask_swap_how(chat_id, u)
            return
        u["step"] = "swap_want_part"
        _ask_swap_want_part(chat_id, u)
        return
    _back_to_menu(chat_id, u)


def ask_swap_want_day(chat_id, u, keep_month=False):
    sw = u["_swap"]
    u["step"] = "swap_want_day"
    _swap_calendar(chat_id, u, _swap_q(u) if SIMPLE else T_dyn(_STEP2_TEXT), around=_parse_mdy(sw.get("want_day") or sw["give_day"]), keep_month=keep_month)


def _swap_ready(sw: dict) -> bool:
    return bool(sw.get("give_day") and sw.get("want_day") and sw.get("give_part") in _SWAP_PART
                and sw.get("want_part") in _SWAP_PART)


def ask_swap_how(chat_id, u):
    """Both shifts are chosen. One question left: is another volunteer taking
    the shift, or not."""
    if SIMPLE:
        sw = u["_swap"]
        for k in ("who", "who_name", "solo"):
            sw.pop(k, None)
        u["step"] = "swap_how"
        send_message(chat_id, T("<b>Are you swapping with someone?</b>"),
                     kb([[(T("👥 Yes, pick them"), "swhow:person")], [(T("🙋 No, it's just me"), "swhow:solo")],
                         [(T_dyn(BACK), "swhow:back")]]))
        return
    sw = u["_swap"]
    u["step"] = "swap_how"
    send_message(
        chat_id,
        T("<b>Step 3 of 3.</b>\n"
          "🔴 You give up: <b>{give}</b>\n"
          "🟢 You take: <b>{take}</b>\n\n"
          "Is another volunteer swapping shifts with you?",
          give=_shift_text(sw['give_day'], sw['give_part']), take=_shift_text(sw['want_day'], sw['want_part'])),
        kb([[(T("👥 Yes, swapping with someone"), "swhow:person")],
            [(T("🙋 No, it's just me"), "swhow:solo")],
            [(T_dyn(BACK), "swhow:back")]]),
    )


def ask_swap_ok(chat_id, u) -> None:
    """v4 simple: the last question of a swap. Nothing is sent before ✅ Confirm."""
    sw = u["_swap"]
    u["step"] = "swap_ok"
    with_ = ""
    if sw.get("who"):
        b = users.get(sw["who"][0]) or {}
        name = (_full_name(b) if has_profile(b) else "") or sw.get("who_name") or (_pretty_phone(sw["who"][1]) if sw["who"][1] else "")
        with_ = "\n" + T("👥 With: {name}", name=_esc(name or T("the other volunteer")))
    send_message(chat_id, T("<b>Is this right?</b>") + "\n" + _swap_two(sw) + with_,
                 kb([[(T("✅ Confirm"), "swok:go")], [(T_dyn(BACK), "swok:back")]]))


def _swap_two(sw: dict) -> str:
    return (T("🔴 You give up: {shift}", shift=_shift_text(sw["give_day"], sw["give_part"])) + "\n"
            + T("🟢 You take: {shift}", shift=_shift_text(sw["want_day"], sw["want_part"])))


def _swap_ok_tap(chat_id, u, value: str) -> None:
    sw = u.get("_swap") or {}
    if u.get("step") != "swap_ok" or not _swap_ready(sw) or value not in ("go", "back"):
        _swap_stale(chat_id, u)
        return
    if value == "back":
        if sw.get("code") and not sw.get("who"):
            code = sw["code"]
            reset_answers(u)
            _trade_manage(chat_id, u, code)
            return
        ask_swap_who(chat_id, u) if sw.get("who") else ask_swap_how(chat_id, u)
        return
    if not _dates_ok(sw["give_day"], sw["want_day"]):
        reset_answers(u)
        _say_then_menu(chat_id, u, T_dyn(NOTE_PASSED))
        return
    if sw.get("who"):
        b_chat, phone_key = sw["who"]
        if b_chat is None and phone_key:
            b_chat = _who_by_phone(chat_id, phone_key)  # (they signed up while "Is this right?" was open)
        _who_picked(chat_id, u, b_chat, phone_key=phone_key, sure=True)
        return
    if sw.get("code"):
        _trade_to_solo(chat_id, u, sw["code"])
        return
    u["step"] = "swap_how"  # (when the coordinators can't be reached the question stays open)
    _swap_solo(chat_id, u)


def _swap_reask(chat_id, u, keep_month=False) -> bool:
    """Show the current question of the swap in progress again."""
    sw = u.get("_swap") or {}
    step = u.get("step")
    if step == "swap_give_day":
        _swap_calendar(chat_id, u, _swap_q(u) if SIMPLE else T_dyn(_STEP1_TEXT), keep_month=keep_month)
    elif step == "swap_give_part" and sw.get("give_day"):
        _ask_swap_give_part(chat_id, u)
    elif step == "swap_want_day" and sw.get("give_day") and sw.get("give_part") in _SWAP_PART:
        ask_swap_want_day(chat_id, u, keep_month=keep_month)
    elif step == "swap_want_part" and sw.get("want_day"):
        _ask_swap_want_part(chat_id, u)
    elif step == "swap_how" and _swap_ready(sw):
        ask_swap_how(chat_id, u)
    elif step == "swap_who" and _swap_ready(sw):
        ask_swap_who(chat_id, u)
    elif step == "swap_ok" and _swap_ready(sw):
        ask_swap_ok(chat_id, u)
    else:
        return False
    return True


def _swap_stale(chat_id, u) -> None:
    """A swap button from an earlier attempt: the swap in progress (if any)
    is kept and its current question is shown again."""
    if str(u.get("step") or "").startswith("swap_"):
        if SIMPLE:
            return _ask_again(chat_id, u, T_dyn(_STALE_BUTTON))
        send_message(chat_id, T_dyn(_STALE_BUTTON))
        if not _swap_reask(chat_id, u):
            _back_to_menu(chat_id, u)
        return
    _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))


def swap_typed(chat_id, u, text) -> None:
    """Typed text where a swap button is expected. Nothing is thrown away."""
    step = u.get("step")
    if step == "trade_answer":
        word = re.sub("[\U0001F3FB-\U0001F3FF\uFE0F]", "", text.strip().lower()).strip(".! ")
        code = u.get("_trade")
        found = _find_trade(code) if code else None
        closed = _trade_closed_text(chat_id, found) if code else None
        if closed and not (found and found[2].get("status") == "agreed"):
            # The link is gone (cancelled, expired ...): there is nothing to answer.
            reset_answers(u)
            send_message(chat_id, closed, kb([[_menu_btn()]]))
            return
        if code and (word in _YES_WORDS or i18n.yes_no(text) == "yes"):
            handle_swap_callback(chat_id, u, "trade", f"yes:{code}")
        elif code and (word in _NO_WORDS or i18n.yes_no(text) == "no"):
            handle_swap_callback(chat_id, u, "trade", f"no:{code}")
        else:
            _ask_again(chat_id, u, T("👇 Please tap a button.") if SIMPLE else T("Please tap ✅ Yes or ❌ No above."), kb([[_menu_btn()]]))
        return
    if step in ("swap_give_day", "swap_want_day"):
        got = read_dates(text) if SIMPLE else None
        if got and got["kind"] == "one" and _today() <= got["first"] <= _today() + datetime.timedelta(days=120):
            swap_day_picked(chat_id, u, step, got["first"], None)  # typed instead of tapped: "Jan 9"
            return
        _ask_again(chat_id, u, T("👇 Please tap a day.") if SIMPLE else T_dyn(TAP_CALENDAR), kb([[_menu_btn()]]))
        return
    if step == "swap_who":
        _who_typed(chat_id, u, text)
        return
    if step == "swap_ok" and (typed_yes(text) or typed_no(text)):
        _swap_ok_tap(chat_id, u, "go" if typed_yes(text) else "back")
        return
    if SIMPLE and step in ("swap_give_part", "swap_want_part"):
        half = _part_word(_norm(text))
        if half:
            handle_swap_callback(chat_id, u, "swgive" if step == "swap_give_part" else "swwant", half)
            return
    _ask_again(chat_id, u, T("Please tap one of the buttons above."), kb([[_menu_btn()]]))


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


def _swap_conflict(chat_id, u, day, part, links=True, skip=None):
    """This volunteer's request already in progress for an overlapping shift:
    (cancel callback, that shift's text), else None. links=False ignores
    links nobody has answered (a new link replaces those) -- but never a
    question the bot delivered to a volunteer who has not answered yet:
    that one is (cancel callback, shift, their first name). skip: the code of
    the question being answered / attached right now."""
    for code, t in (u.get("trades") or {}).items():
        b = users.get(t.get("to")) if _is_chat_id(t.get("to")) else None
        if (code != skip and b is not None and has_profile(b) and _trade_open(t) and _own(u, t)
                and _overlap(t.get("give_day"), t.get("give_part"), day, part)):
            return f"trade:cancel:{code}", _shift_text(t["give_day"], t["give_part"]), _esc(b.get("first_name") or "")
    for aid, rec in pending_swaps(u):
        if _overlap(rec.get("give_day"), rec.get("give_part"), day, part) and _own(u, rec):
            return f"swdrop:{aid}", _shift_text(rec["give_day"], rec["give_part"])
    for _a_chat, _a, _aid, rec in _partner_swaps(chat_id):
        p = rec["partner"]
        if rec.get("status") == "pending" and rec.get("trade") and _overlap(p.get("day"), p.get("part"), day, part) and _own(u, p):
            return f"trade:out:{rec['trade']}", _shift_text(p["day"], p["part"])
    if links:
        for code, t in (u.get("trades") or {}).items():
            if _trade_open(t) and _overlap(t.get("give_day"), t.get("give_part"), day, part) and _own(u, t):
                return f"trade:cancel:{code}", _shift_text(t["give_day"], t["give_part"])
    return None


def _reshow_offer(chat_id, u, closed_code=None) -> None:
    """The volunteer was answering a swap link and just cancelled their own
    older request that was in the way: ask the Yes / No question again."""
    code = u.get("_trade")
    if u.get("step") == "trade_answer" and code and code != closed_code:
        show_trade_offer(chat_id, u, code)


def _swap_dup_screen(chat_id, hit) -> None:
    cancel_cb, shift = hit[0], hit[1]
    text = ((T("You already asked {name}: {shift}", name=hit[2], shift=shift) if SIMPLE else
             T("You already asked {name} about {shift}. Wait for their answer, or cancel that swap first.", name=hit[2], shift=shift))
            if len(hit) > 2 and hit[2] else T("You already have a swap for {shift}.", shift=shift))
    change = ([[(T_dyn(SWAP_CHANGE), "trade:change:" + cancel_cb.rpartition(":")[2])]] if cancel_cb.startswith("trade:cancel:") and not SIMPLE else [])
    send_message(chat_id, text, kb(change + [[(T_dyn(SWAP_CANCEL), f"swstop:{cancel_cb}")], [_menu_btn()]]))


def _post_to_group(group, text, markup):
    """sendMessage to the coordinators' group. Follows Telegram's 'group was
    upgraded' answer once (the id changes when a group becomes a supergroup).
    Returns (group id used, message id) or (None, None)."""
    payload = {"chat_id": group, "text": _tag(text), "parse_mode": "HTML", "reply_markup": markup}
    result = _gcall("sendMessage", payload) or {}  # r5 group: follows an upgraded group (and remembers the new id)
    wait = _retry_after(result)
    if wait is not None and wait <= POST_WAIT_MAX:
        _pause(wait)  # 429 with a short wait: once more, the volunteer is still here
        result = _gcall("sendMessage", payload) or {}
    _crash_tls.refused = None if result.get("ok") else result
    if result.get("ok"):
        return _gid(group), (result.get("result") or {}).get("message_id")
    return None, None


def _swap_submit(chat_id, u, give_day, give_part, kind, instead, reason, partner=None, trade=None, want=None, took_back=None, who=None):
    """Make the swap's record and post it to the coordinators' group.
    partner (trade only) is (chat id, user, day, part, instead, reason) for
    the other volunteer; want is (day, part) of the shift taken instead.
    Returns (id, record). With no group set the record is 'approved' straight
    away. (None, None) when the group could not be reached: nothing is stored
    and nobody is messaged (the caller does that). who: the question it comes from (their details then)."""
    store, u = u, _then(u, who) if who else u
    groups = [approval_chat(u)]
    with _req_lock:
        while True:
            aid = secrets.token_urlsafe(8)[:10].replace("-", "x").replace("_", "y")
            if aid not in _appr_index:
                break
    # "instead" and "reason" are English (the coordinators and the form read them). What a
    # volunteer reads is worded from the days and parts kept next to them (_take_data).
    rec = {"kind": kind, "give_day": give_day, "give_part": give_part, "instead": instead,
           "reason": reason, "status": "pending", "created": _utcnow().isoformat(timespec="seconds"),
           "name": _full_name(u), "side": u.get("side"), "who": _who(u)}
    if want:
        rec["want_day"], rec["want_part"] = want
    if took_back:
        rec["took_back"] = took_back  # (saved with the swap: after a restart the asked volunteer is still told)
    if partner:
        p_chat, p_user, p_day, p_part, p_instead, p_reason = partner
        rec["partner"] = {"chat": p_chat, "day": p_day, "part": p_part, "instead": p_instead, "reason": p_reason,
                          "name": _full_name(p_user), "side": p_user.get("side"), "who": _who(p_user)}
        groups.append(approval_chat(p_user))  # the two sides may have their own group: one post in each
    groups = [g for i, g in enumerate(groups) if g is not None and g not in groups[:i]]
    text, markup = _post_render(chat_id, aid, rec)
    rec["text"] = text
    if trade:
        rec["trade"] = trade
    if not groups:
        rec["status"] = "approved"
    else:
        _swap_store(chat_id, store, aid, rec)  # r3 robust: saved to disk before the post goes out
        posts = []
        for group in groups:
            used, msg_id = _post_to_group(group, text, markup)
            if used is not None:
                posts.append([used, msg_id])
        if not posts:
            if rec.get("held"):
                # r5 group: the group refuses the bot (removed, no rights). The swap is KEPT and posted
                # as soon as the group can be reached again; the caller says so, honestly.
                logger.error("Swap approval post refused by the group; the swap is kept and posted later")
                return aid, rec
            logger.error("Swap approval post failed; nothing sent")
            return None, None
        rec.pop("held", None)
        rec.pop("_posting", None)
        rec["posts"] = posts
        rec["group"], rec["msg"] = posts[0]
        if _group_pending:
            _flush_group_outbox()  # the group is reachable again
    with _req_lock:
        appr = store.setdefault("approvals", {})
        appr[aid] = rec
        _appr_index[aid] = chat_id
        while len(appr) > MAX_APPROVALS_PER_USER:
            # Drop the oldest finished swap. A swap that is waiting for an answer, for its
            # form or for a coordinator's Done is never dropped (the list may then be longer).
            old = next((k for k, r in appr.items() if k != aid and not _swap_in_use(r)), None)
            if old is None:
                break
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


def _swap_form(chat_id, u, day, part, kind, instead, reason, by=None, group=None, extra=None, take=None, who=None):
    """Remember the request for the shift given up and build its pre-filled
    form link. The volunteer's conversation (answers, step) is not touched.
    instead / reason are English; take is the shift taken as data (_take_words); who: the swap's record (their details then).
    Returns (request record or None, url)."""
    u.setdefault("requests", [])
    tmp = _swap_view(_then(u, who) if who else u, day, part, reason)
    tmp["_swap"] = {"kind": kind, "instead": instead, "give_day": day, "give_part": part}
    if isinstance(take, dict):
        tmp["_swap"]["take"] = take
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
                with use_lang("en"):  # compared with the form's answer and shown to the coordinators
                    req.update({"swap_reason": reason, "swap_shift": _shift_text(day, part)})
                req.update(extra or {})
    return req, build_prefill_url(tmp, ref)


SWAP_CANCEL = N("❌ Cancel this swap")
SWAP_CHANGE = N("✏️ Change this swap")          # somebody was asked: change who, or nobody after all (_trade_manage)
JUST_ME = N("🙋 No one, it's just me")


def _form_markup(url: str, aid=None) -> dict:
    rows = [[{"text": T_dyn(_FINISH if SIMPLE else _FORM_BTN), "url": url}]]
    if aid:
        rows.append([{"text": T_dyn(SWAP_CANCEL), "callback_data": f"swstop:swcancel:{aid}"}])
    rows.append([{"text": T_dyn(_MENU_BTN[0]), "callback_data": _MENU_BTN[1]}])
    return {"inline_keyboard": rows}


def _unsent_url(u: dict, r: dict) -> str:
    """The form link of an approved swap request that was not submitted yet."""
    return build_prefill_url(_swap_view(u, r["single_day"], _PART_KEY[r["part_of_day"]], r.get("swap_reason", "")),
                             r.get("ref"))


def _approved_hit(u: dict, day, part) -> "dict | None":
    """This volunteer's approved-but-not-submitted swap for an overlapping shift."""
    for r in _approved_unsent(u):
        if _overlap(r["single_day"], _PART_KEY[r["part_of_day"]], day, part) and _own(u, r):
            return r
    return None


def _approved_screen(chat_id, u, r) -> None:
    """Asking again for a swap that is already approved: one step is left."""
    if SIMPLE:
        mid = _sent_id(_send_now(chat_id, T_dyn(LEAD_SIMPLE) + "\n" + T("🔴 You give up: {shift}", shift=_esc(_rec_when(r))) + "\n"
                                 + T("🟢 You take: {shift}", shift=_esc(_take_words(r.get("swap_take"), r.get("swap") or "", r)))
                                 + _say(_L_cant_take(chat_id, r.get("swap_owner"), r.get("swap_aid")))
                                 + ("" if r.get("auto") else "\n\n" + T_dyn(_FINISH_HOW)),
                                 kb([[(T_dyn(SWAP_CANCEL), f"swstop:swcancel:{r['swap_aid']}")], [_menu_btn()]]) if r.get("auto")
                                 else _form_markup(_unsent_url(u, r), r["swap_aid"]), retry=True))
        _note_form_screen(chat_id, r, mid)
        owner = users.get(r.get("swap_owner")) or {}
        _tag_screen(chat_id, _sw_tag(r["swap_aid"], (owner.get("approvals") or {}).get(r["swap_aid"])), mid)
        return
    send_message(chat_id,
                 T("This swap is already approved. One step left:") if r.get("swap_group")
                 else T("This swap is already ready. One step left:"), _form_markup(_unsent_url(u, r), r["swap_aid"]))


@english
def _group_mark(group, msg_id, text: str, line: str) -> None:
    """Kept for old callers: a closing line for the coordinators' group as a
    new message (the swap's own post is edited by _refresh_post)."""
    if not group:
        return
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
        appr, other, other_sent, owner_chat = None, None, False, None
        if mine is not None:
            mine["swap_off"] = True
            owner_chat = mine.get("swap_owner")
            owner = users.get(owner_chat) or {}
            appr = (owner.get("approvals") or {}).get(aid)
            if appr is not None and appr.get("status") == "approved":
                appr["status"] = "cancelled"
                appr["cancelled_by"] = _full_name(_then(u, mine))
                appr.pop("undo_btn", None)
            if mine.get("partner_chat") is not None:
                other = _swap_partner_req(mine)
                other_sent = other is not None and bool(other.get("rid") or other.get("status") != "opened")
                if SIMPLE and other_sent and other.get("status") != "cancelled" and _on_schedule(other) == "no":
                    other_sent, other["swap_off"] = False, True  # their form came back, but nothing was changed on the schedule
                if other is not None and not other_sent:
                    other["swap_off"] = True
    if mine is None:
        _say_then_menu(chat_id, u, T("That swap was already sent or cancelled."))
        return
    _unhand(mine, other)
    u = _then(u, mine)
    name = _esc(_full_name(u))
    # Through the durable queue (flushed below): a restart in the middle sends each message once.
    _queue_say(chat_id, _L_come(_L(_S_CANCELLED), chat_id, mine.get("single_day"), _part_of(mine)) if SIMPLE else
               _L(N("❌ Swap cancelled. Your shift {shift} is unchanged."), shift=_L_esc(_L_req_shift(mine))),
               ([[[_L(N("↩️ Undo")), f"swundo:{aid}"]]] if SIMPLE and mine.get("partner_chat") is None else []) + _L_MENU_ROW,
               tag=_sw_tag(aid, appr))
    extra = ""
    if mine.get("partner_chat") is not None and mine.get("partner_chat") in users:
        p_shift = _esc(mine.get("partner_shift"))  # English: for the coordinators
        theirs = _L_esc(_L_partner_shift(mine))  # worded in the other volunteer's own language when it is sent
        if other_sent and other.get("status") != "cancelled":
            rows = [[[_L(LATEST_CANCEL), f"latest:cancel:{other['ref']}"]]] if cancel_enabled() else []
            _queue_say(mine["partner_chat"], _L_back_out(_esc(_full_name(u).split(" ")[0]), mine, appr, theirs) if SIMPLE else
                       _L(N("❌ {name} cancelled this swap before sending the form.\nYou are still marked off {shift}. "
                            "If you can come, tap ↩️ I can come after all."), name=name, shift=theirs),
                       rows + _L_MENU_ROW, tag=_sw_tag(aid, appr))
            extra = _partner_cancel_line(_esc(mine.get('partner_name')), p_shift, _on_schedule(other) if SIMPLE and _on_schedule(other) != "yes" else True).strip()
        else:
            _queue_say(mine["partner_chat"], _L_come(_L(_S_THEY_CANCELLED, name=_esc(_full_name(u).split(" ")[0])), mine["partner_chat"], *_partner_day(mine))
                       if SIMPLE else
                       _L(N("❌ {name} cancelled this swap before sending the form.\nYour shift {shift} is unchanged."),
                          name=name, shift=theirs), _L_MENU_ROW, tag=_sw_tag(aid, appr))
    if appr is None:
        _flush_group_outbox()
        return
    if SIMPLE:
        _void_form_screens(appr, (chat_id,) + ((mine["partner_chat"],) if mine.get("partner_chat") is not None and not other_sent else ()))
    with _req_lock:
        todo = appr.get("todo") or {}
        if SIMPLE:
            _swap_call_off(owner_chat, aid, appr, [])
        elif todo.get("state") == "open":
            todo["state"] = "void"
            for g, m in todo.get("posts") or []:
                _group_outbox.append((g, "", None, {"aid": aid, "slot": "todo", "edit": m}))
        if extra and not SIMPLE:
            # The other volunteer's form already went through: something to put right on the schedule.
            _slot_open(owner_chat, aid, appr, "undo",
                       [f"👤 {name} cancelled the swap before their own shift was changed.", extra,
                        f"👉 By hand: if you already added anyone because of this swap, please remove them. If not, just tap Done."])
    _refresh_post(owner_chat, aid, appr)
    _flush_group_outbox()


def _take_data(a_chat, rec: dict, key: str) -> "dict | None":
    """The shift volunteer 'a' / 'b' of a swap takes, as data for _take_words
    (None for an old record that only has the English text)."""
    people = _swap_people(a_chat, rec)
    me = next((p for p in people if p["key"] == key), None)
    other = next((p for p in people if p["key"] != key), None)
    if me is None or not (me["take"][0] and me["take"][1]):
        return None
    return {"day": me["take"][0], "part": me["take"][1], "with": str(other["name"]) if other else ""}


def _L_cant_take(chat, a_chat, aid) -> list:
    """Approved, but since they asked they said that they can't come on the day they take: "You take ..." is not said without
    that. Worked out when it is sent (it may have waited behind a question)."""
    return [{"f": "canttake", "a": [chat, a_chat, aid]}] if NO_FORM else []


def _cant_take_say(chat, a_chat, aid) -> str:
    rec, u = ((users.get(a_chat) or {}).get("approvals") or {}).get(aid) or {}, users.get(chat) or {}
    p = next((x for x in _swap_people(a_chat, rec) if x["chat"] == chat), None) if rec else None
    return "".join("\n" + _off_note(r) for r in [_still_away(u, x) for x in _live_off(u, p)] if p and _halves(r) & _take_halves(p))


def _swap_deliver(a_chat, a, aid, rec, lead_a, lead_b=None) -> None:
    """The swap may go ahead (a coordinator approved it, or there is no
    coordinators' group): each volunteer gets one message with their own form
    button, in their own language. Nobody's conversation is reset.
    lead_a / lead_b: (LEAD_... key, its placeholders) for the first sentence."""
    by = rec.get("by")
    group = rec.get("group") if by else None
    tail = f" Approved by {by} in Telegram." if by else ""
    marker = {"swap_aid": aid, "swap_owner": a_chat}
    with use_lang("en"):  # kept on the records for the coordinators
        give = _shift_text(rec["give_day"], rec["give_part"])
    take_a = _take_data(a_chat, rec, "a")
    req_a, url_a = _swap_form(a_chat, a, rec["give_day"], rec["give_part"], rec["kind"], rec["instead"],
                              rec["reason"] + tail, by, group, marker, take=take_a, who=rec)
    partner = rec.get("partner")
    p_user = users.get(partner["chat"]) if partner else None
    out = [(a_chat, lead_a, (rec["give_day"], rec["give_part"]), take_a, rec["instead"], url_a)]
    with _req_lock:
        if req_a is not None:
            rec["ref"] = req_a["ref"]
    if partner and p_user is not None and has_profile(p_user):
        with use_lang("en"):
            p_shift = _shift_text(partner["day"], partner["part"])
        take_b = _take_data(a_chat, rec, "b")
        req_b, url_b = _swap_form(partner["chat"], p_user, partner["day"], partner["part"], rec["kind"],
                                  partner["instead"], partner["reason"] + tail, by, group, marker, take=take_b, who=partner)
        with _req_lock:
            if req_b is not None:
                partner["ref"] = req_b["ref"]
                req_b.update({"partner_chat": a_chat, "partner_name": _full_name(_then(a, rec)), "partner_shift": give,
                              "partner_day": rec["give_day"], "partner_part": rec["give_part"],
                              "partner_ref": (req_a or {}).get("ref", "")})
            if req_a is not None:
                req_a.update({"partner_chat": partner["chat"], "partner_name": _full_name(_then(p_user, partner)),
                              "partner_shift": p_shift, "partner_day": partner["day"], "partner_part": partner["part"],
                              "partner_ref": (req_b or {}).get("ref", "")})
        out.append((partner["chat"], lead_b or lead_a, (partner["day"], partner["part"]), take_b, partner["instead"], url_b))
    auto = SWAP_AUTO
    with _req_lock:
        rec.pop("auto_sent", None)
        rec["auto"] = auto
        for c in {x[0] for x in out} if auto else ():
            for r in (users.get(c) or {}).get("requests") or []:
                if r.get("ref") in (rec.get("ref"), (partner or {}).get("ref")) and r.get("status") == "opened":
                    r["auto"] = {"s": "wait", "at": _utcnow().isoformat(timespec="seconds"), "n": 0}
        rec["form_msgs"] = []  # filled as each one goes out, so the buttons can be taken away if the tap is undone
        rec.pop("_tap", None)  # from here on the durable queue finishes the job after a restart, not a second tap
    for c, (lead_key, lead_kw), mine, take, instead, url in out:
        # worded for the volunteer it goes to, whoever caused it, when it goes out
        _queue_say(c, ([_L(LEAD_SIMPLE), "\n"] if SIMPLE else [_L(lead_key, **lead_kw), " ", _L(_LAST_STEP), "\n"])
                   + [_L(N("🔴 You give up: {shift}"), shift=_L_shift(*mine)), "\n",
                      _L(N("🟢 You take: {shift}"), shift=_L_esc(_L_take(take, instead)))]
                   + _L_cant_take(c, a_chat, aid)
                   + (["\n\n", _L(_FINISH_HOW)] if SIMPLE and not auto else []),
                   _auto_rows(aid) if auto else {"f": "form", "a": [url, aid]}, form_aid=aid, tag=_sw_tag(aid, rec))
    _flush_group_outbox()


def _auto_rows(aid) -> list:
    return [[[_L(SWAP_CANCEL), f"swstop:swcancel:{aid}"]]] + _L_MENU_ROW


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
        if any(x is not r and x.get("swap_aid") == r["swap_aid"] and x.get("kind") == "absence" and x.get("ref") != (r.get("undoes") or 0)
               and not x.get("superseded") and x.get("status") in ("sent", "applied", "pending", "review")
               for x in u.get("requests") or []):
            continue  # this shift's form already went through: never "not sent yet" next to "Done"
        out[r["swap_aid"]] = r
    return list(out.values())


_SEND_BTN = N("📤 Send the question to them")


def _share_url(u: dict, code, t: dict) -> str:
    """Opens the volunteer's own chats with the swap question ready to send."""
    name = bot_username()
    return "https://t.me/share/url?" + urllib.parse.urlencode(
        {"url": f"https://t.me/{name}?start=trade_{code}", "text": _share_text(u, t)}, quote_via=urllib.parse.quote) if name else ""


def _swap_menu(chat_id, u: dict, parts: bool = False):
    """Lines and button rows the menu shows for swaps in progress."""
    not_yet, approved = N("🟡 Not approved yet: {swap}"), N("🎉 Approved: {swap}")
    found = []  # (line, button row or None, cancel callback, shift for the cancel label)
    for r in _approved_unsent(u):
        part = _PART_KEY[r["part_of_day"]]
        shift = _shift_text(r["single_day"], part)
        # "approved" only when a coordinator really approved it (no group: "ready").
        hit = _swap_appr(r)
        short = (_my_short(hit[0], hit[2], hit[3]) if hit
                 else T("{give} → {take}", give=shift, take=_esc(_take_words(r.get("swap_take"), r.get("swap"), r))))
        if r.get("auto") or (SIMPLE and SWAP_AUTO and _claims(r)):
            found.append((T_dyn(approved, swap=short), None, f"swcancel:{r['swap_aid']}", _shift_text(r["single_day"], part, True)))
            continue
        if SIMPLE:
            found.append((T("🎉 <b>Your swap is approved.</b> One last step: {shift}", shift=short), [{"text": T_dyn(_FINISH), "url": _unsent_url(u, r)}],
                          f"swcancel:{r['swap_aid']}", _shift_text(r["single_day"], part, True)))
            continue
        found.append((T("🟡 Swap approved, NOT done yet. <b>Waiting for the form:</b> {swap}", swap=short) if r.get("swap_group")
                      else T("🟡 Swap NOT done yet. <b>Waiting for the form:</b> {swap}", swap=short),
                      [{"text": T_dyn(_FORM_BTN), "url": _unsent_url(u, r)}], f"swcancel:{r['swap_aid']}",
                      _shift_text(r["single_day"], part, True)))
    for r in _swaps_half(u) if SIMPLE else ():
        hit = _swap_appr(r)
        if hit is not None:
            found.append((T_dyn(approved, swap=_my_short(hit[0], hit[2], hit[3])), None, f"swcancel:{r['swap_aid']}", _esc(_rec_when(r, button=True))))
    for aid, rec in pending_swaps(u):
        found.append((T_dyn(not_yet, swap=_my_short(chat_id, rec, 'a')) if SIMPLE else
                      (T("⚠️ Swap <b>NOT sent yet</b>, I can't reach the coordinators: {swap}", swap=_my_short(chat_id, rec, 'a'))
                       if _swap_held(rec) else
                       T("🟡 Swap waiting for a coordinator: {swap}", swap=_my_short(chat_id, rec, 'a'))), None, f"swdrop:{aid}",
                      _shift_text(rec["give_day"], rec["give_part"], True)))
    for code, t in (u.get("trades") or {}).items():
        if not _trade_open(t):
            continue
        short = T("{mine} ↔ {theirs}", mine=_short_shift(t['give_day'], t['give_part']),
                  theirs=_short_shift(t['want_day'], t['want_part']))
        b = users.get(t.get("to")) if _is_chat_id(t.get("to")) else None
        if SIMPLE:
            # (the question is only sent when THEY press Send in the other chat: the button that does it stays here)
            share = b is None and t.get("link") and not t.get("shown") and not t.get("opened") and _share_url(u, code, t)
            found.append((T("🟡 No answer yet: {shift}", shift=_esc(_shift_text(t["give_day"], t["give_part"]))),
                          [{"text": T_dyn(_SEND_BTN), "url": share}] if share else None, f"trade:cancel:{code}", _shift_text(t["give_day"], t["give_part"], True)))
            continue
        found.append((T("🟡 Swap waiting for {name}: {swap}", name=_esc(b.get("first_name") or ""), swap=short)
                      if b is not None and has_profile(b) and b.get("first_name") else
                      T("🟡 Swap waiting for the other volunteer: {swap}", swap=short), None, f"trade:cancel:{code}",
                      _shift_text(t["give_day"], t["give_part"], True)))
    for a_chat, a, _aid, rec in _partner_swaps(chat_id):
        p = rec["partner"]
        if rec.get("status") != "pending" or not rec.get("trade") or not _dates_ok(rec.get("give_day"), p.get("day")):
            continue
        found.append((T_dyn(not_yet, swap=_my_short(a_chat, rec, 'b')) if SIMPLE else
                      (T("⚠️ Swap <b>NOT sent yet</b>, I can't reach the coordinators: {swap}", swap=_my_short(a_chat, rec, 'b'))
                       if _swap_held(rec) else
                       T("🟡 Swap with {name} waiting for a coordinator: {swap}", name=_esc(_full_name(a)),
                         swap=_my_short(a_chat, rec, 'b'))),
                      None, f"trade:out:{rec['trade']}", _shift_text(p["day"], p["part"], True)))
    lines, rows, groups = "", [], []
    forms = sum(1 for f in found if f[1] and "t.me/share" not in f[1][0]["url"])
    for line, row, cancel_cb, shift in found:
        groups.append((line, rows := []) if parts else (line, None))
        lines += line + "\n"
        if row:
            if forms > 1 and "t.me/share" not in row[0]["url"]:
                # two forms on one screen never carry the same label (the menu shows a label once)
                row = [dict(row[0], text=_form_label(shift))]  # (simple: ✅ Finish · <shift>)
            rows.append(row)
        rows.append([((_short_btn(T("❌ Cancel"), shift) if SIMPLE else T("❌ Cancel this swap · {shift}", shift=shift))
                      if len(found) > 1 else T_dyn(SWAP_CANCEL),
                      f"swstop:{cancel_cb}")])
    return groups if parts else (lines, rows)


def _at_the_phone(chat) -> None:
    """This volunteer just tapped and waits for the answer: older messages that
    still wait out a back-off for them must not hold it up (up to 6 hours)."""
    with _req_lock:
        for item in _group_pending:
            if item.get("chat") == chat:
                item.pop("next", None)


def _question_taken_back(a_chat, rec: dict) -> None:
    """'Just me' after somebody was asked: the swap is with the coordinators
    (or kept for them), so NOW the asked volunteer is told, once."""
    with _req_lock:
        code = rec.pop("took_back", None)
        a = users.get(a_chat) or {}
        t = (a.get("trades") or {}).get(code) if code else None
    if t is not None:
        # (through the durable queue, flushed by the caller: a restart in the middle neither loses it nor sends it for nothing)
        _trade_closed(a_chat, a, code, t, tell=lambda chat, spec, rows, key: _queue_say(chat, spec, rows, idem=key))


def _queue_swap_sent(a_chat, aid, rec: dict) -> None:
    """The swap's post is in the coordinators' group (and saved): queue the
    '🟡 Swap sent to the coordinators' confirmation for the volunteer(s). It
    goes through the durable queue, so a restart sends it, once
    (resume_after_restart calls this too when it had to post the swap itself)."""
    def sent_block(key, day, part, instead):
        # As data: worded in the reader's language when it goes out.
        return [_L(N("🟡 <b>Swap sent to the coordinators.</b>")), "\n",
                _L(N("🔴 You give up: {shift}"), shift=_L_shift(day, part)), "\n",
                _L(N("🟢 You take: {shift}"), shift=_L_esc(_L_take(_take_data(a_chat, rec, key), instead))), "\n\n",
                _L(N("I'll message you here when they answer. <b>Nothing has changed yet.</b>"))]

    def stop_rows(data):
        return [[[_L(SWAP_CANCEL), data]]] + _L_MENU_ROW

    partner = rec.get("partner")
    _question_taken_back(a_chat, rec)
    if SIMPLE and rec.get("held"):
        return  # (it was kept while the group refused the bot: they read "not approved yet", and that is what it still is)
    if SIMPLE:
        def sent(lead, key, day, part, instead):
            return [_L(lead), " ", _L(_WAIT_OK), "\n", _L(N("🔴 You give up: {shift}"), shift=_L_shift(day, part)), "\n",
                    _L(N("🟢 You take: {shift}"), shift=_L_esc(_L_take(_take_data(a_chat, rec, key), instead)))]
        if partner:  # (the one who asked was told "I'll message you when it's approved": a Yes alone asks nothing of them)
            _queue_say(partner["chat"], sent(N("✅ <b>Thank you.</b>"), "b", partner["day"], partner["part"], partner.get("instead")),
                       stop_rows(f"swstop:trade:out:{rec.get('trade')}"), tag=_sw_tag(aid, rec))
        else:
            _queue_say(a_chat, sent(N("✅ <b>Sent.</b>"), "a", rec["give_day"], rec["give_part"], rec.get("instead")),
                       stop_rows(f"swstop:swdrop:{aid}"), tag=_sw_tag(aid, rec))
        return
    if not partner:
        _queue_say(a_chat, sent_block("a", rec["give_day"], rec["give_part"], rec.get("instead")),
                   stop_rows(f"swstop:swdrop:{aid}"))
        return
    _queue_say(a_chat, [_L(N("🤝 {name} said <b>Yes</b> to the swap."), name=_esc(partner.get('name'))), "\n",
                        _L(N("🟡 <b>Swap sent to the coordinators.</b>")), "\n",
                        _L(N("I'll message you here when they answer. <b>Nothing has changed yet.</b>"))],
               stop_rows(f"swstop:swdrop:{aid}"))
    _queue_say(partner["chat"], sent_block("b", partner["day"], partner["part"], partner.get("instead")),
               stop_rows(f"swstop:trade:out:{rec.get('trade')}"))


def _swap_solo(chat_id, u, code=None) -> bool:
    """Step 3, 'just me': to the coordinators (or straight to the form when
    there is no coordinators' group). code: the question to somebody that this
    replaces (_trade_to_solo). True when the swap went on; False: the reason
    is on screen and nothing was sent."""
    if u.get("_rk"):  # straight from "Who are you swapping with?": the answer goes through the queue, so the key is taken away here
        _who_kb_gone(chat_id, {"inline_keyboard": []})
    sw = u["_swap"]
    give_day, give_part = sw["give_day"], sw["give_part"]
    asked = (u.get("trades") or {}).get(code) if code else None
    me = _then(u, asked) if asked else u  # (the question they had asked: as whoever asked it)
    ready = _approved_hit(me, give_day, give_part)
    if ready is not None:
        reset_answers(u)
        _approved_screen(chat_id, u, ready)
        return False
    hit = _swap_conflict(chat_id, me, give_day, give_part)
    if hit:
        _swap_dup_screen(chat_id, hit)
        return False
    with use_lang("en"):  # what the coordinators and the form read
        instead = _shift_text(sw["want_day"], sw["want_part"])
        if sw["want_day"] == give_day:
            part = _SWAP_PART[sw["want_part"]]
            kind, reason = "same", f"SWAP: wants {part} the same day instead. Please add to {part}."
        else:
            kind, reason = "day", f"SWAP: wants {instead} instead. Please add to that shift."
    aid, rec = _swap_submit(chat_id, u, give_day, give_part, kind, instead, reason,
                            want=(sw["want_day"], sw["want_part"]), took_back=code, who=asked)
    if rec is not None and rec.get("held"):
        reset_answers(u)
        _question_taken_back(chat_id, rec)
        _flush_group_outbox()
        _held_screen(chat_id, aid, rec)
        if SIMPLE:
            _tag_last(chat_id, _sw_tag(aid, rec))
        return True
    if rec is None:
        # Step 3 again, one tap to retry; the swap in progress is kept (also
        # past the 30-minute step expiry: the message asks to come back later).
        sw["retry"] = _utcnow().isoformat(timespec="seconds")
        send_message(chat_id, (T_dyn(_S_TRY_AGAIN) if SIMPLE else
                               T("⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b>")) + "\n"
                     + T("🔴 You give up: {shift}", shift=_shift_text(give_day, give_part)) + "\n"
                     + T("🟢 You take: {shift}", shift=_shift_text(sw["want_day"], sw["want_part"]))
                     + ("" if SIMPLE else "\n" + T("Please try again in a few minutes.")),
                     kb([[(T("🔁 Try again"), f"trade:solo:{code}" if code else "swhow:solo")], [_menu_btn()]]))
        return False
    reset_answers(u)
    if rec["status"] == "approved":
        _question_taken_back(chat_id, rec)
        _swap_deliver(chat_id, u, aid, rec, (LEAD_NOT_SENT, {}))
        return True
    _at_the_phone(chat_id)
    _queue_swap_sent(chat_id, aid, rec)
    _flush_group_outbox()
    return True


def _held_screen(chat_id, aid, rec: dict) -> None:
    if SIMPLE:
        send_message(chat_id, T_dyn(_S_HELD) + "\n" + _swap_two(rec), kb([[(T_dyn(SWAP_CANCEL), f"swstop:swdrop:{aid}")], [_menu_btn()]]))
        return
    send_message(chat_id, T("⚠️ I can't reach the coordinators right now. Your swap is <b>NOT sent</b>.") + "\n"
                 + T("🔴 You give up: {shift}", shift=_shift_text(rec["give_day"], rec["give_part"])) + "\n"
                 + T("🟢 You take: {shift}", shift=_shift_text(rec["want_day"], rec["want_part"])) + "\n"
                 + T("Please contact a coordinator directly. I will keep trying, and I will message you here when it is sent."),
                 kb([[(T_dyn(SWAP_CANCEL), f"swstop:swdrop:{aid}")], [_menu_btn()]]))


def _stop_late(chat_id, u, aid) -> bool:
    """v4 simple: ❌ Cancel this swap on an older message, and the swap was approved meanwhile: it is cancelled the way
    it can be now, never answered with "already answered or cancelled" (they would believe it is off)."""
    if not SIMPLE or not aid:
        return False
    if any(r.get("swap_aid") == aid for r in _approved_unsent(u)):
        swap_stop_ask(chat_id, u, f"swcancel:{aid}")
        return True
    sent = next((r for r in active_shifts(u) if r.get("swap_aid") == aid and r.get("status") in ("sent", "applied", "pending", "review")
                 and _waiting_back(u, r) is None), None)
    if sent is None or not cancel_enabled():
        return False
    start_back_in_from(chat_id, u, sent["ref"])
    return True


def undo_swap_cancel(chat_id, u, aid) -> None:
    """v4 simple: '↩️ Undo' right after a one-tap cancel of a swap with nobody else in it: exactly as it was before."""
    with _req_lock:
        rec = (u.get("approvals") or {}).get(aid) or {}
        mine = next((r for r in u.get("requests") or [] if r.get("swap_aid") == aid and r.get("kind") == "absence"
                     and r.get("status") == "opened" and not r.get("rid") and r.get("swap_off")), None)
        was = rec.get("status")
        want = rec.get("want_day")
        ok = (was in ("withdrawn", "cancelled") and not rec.get("partner") and not rec.get("forms")
              and _dates_ok(rec.get("give_day"), rec.get("want_day") or rec.get("give_day")) and (was == "withdrawn" or mine is not None)
              and not _live_swap(chat_id, rec["give_day"], rec["give_part"], aid)
              and _swap_conflict(chat_id, _then(u, rec), rec["give_day"], rec["give_part"]) is None
              and _away_on(_then(u, rec), rec["give_day"], rec["give_part"]) is None
              and (not want or _away_on(_then(u, rec), want, rec.get("want_part")) is None))
        if ok:
            rec["status"] = "pending" if was == "withdrawn" else "approved"
            for key in ("withdrawn_by", "cancelled_by"):
                rec.pop(key, None)
            if was == "withdrawn":
                rec["since"] = _utcnow().isoformat(timespec="seconds")
                for key in ("rem_at", "urg_at", "eve_told"):
                    rec.pop(key, None)  # (an edited post notifies nobody: reminded like a new one)
            else:
                mine.pop("swap_off", None)
                _auto_again(mine)
    if not ok:
        if NO_FORM and was in ("withdrawn", "cancelled"):  # (e.g. they said since that they can't come on the new day: it stays off, and that is said)
            _say_then_menu(chat_id, u, _T_come(T_dyn(_S_CANCELLED), chat_id, rec.get("give_day"), rec.get("give_part")) + _cant_take_say(chat_id, chat_id, aid))
            return
        _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))
        return
    reset_answers(u)
    if was == "withdrawn" and not any(p[1] for p in _posts(rec)):
        # The coordinators' group never got it (it was kept): post it now, or say that it is still not sent.
        with _req_lock:
            rec["held"] = _utcnow().isoformat(timespec="seconds")
            rec["_posting"] = {"group": approval_chat(u), "markup": _post_render(chat_id, aid, rec)[1]}
        resume_after_restart()
        if _swap_held(rec):
            _held_screen(chat_id, aid, rec)
        else:
            rec.pop("held", None)
            _queue_swap_sent(chat_id, aid, rec)  # (they tapped Undo just now: this one is the answer to that)
            _flush_group_outbox()
        return
    _refresh_post(chat_id, aid, rec)
    if was == "cancelled":
        _approved_screen(chat_id, u, mine)
    else:
        _queue_swap_sent(chat_id, aid, rec)
        _flush_group_outbox()


def withdraw_swap(chat_id, u, aid) -> None:
    with _req_lock:
        rec = (u.get("approvals") or {}).get(aid)
        if not rec or rec.get("status") != "pending":
            rec = None
        else:
            rec["status"] = "withdrawn"
            rec["withdrawn_by"] = _full_name(_then(u, rec))
            t = (u.get("trades") or {}).get(rec.get("trade") or "")
            if t is not None:
                t["status"] = "withdrawn"
    if rec is None:
        if _stop_late(chat_id, u, aid):
            return
        gone = (u.get("approvals") or {}).get(aid) or {}
        if SIMPLE and gone.get("status") == "withdrawn" and gone.get("withdrawn_by") == _full_name(u) and not gone.get("partner"):
            send_message(chat_id, _T_come(T_dyn(_S_CANCELLED), chat_id, gone["give_day"], gone["give_part"]),  # (they tapped Cancel again)
                         kb([[(T("↩️ Undo"), f"swundo:{aid}")], [_menu_btn()]]))
            return
        send_message(chat_id, T("That swap was already answered or cancelled."), kb([[_menu_btn()]]))
        return
    _refresh_post(chat_id, aid, rec)
    undo = []
    if SIMPLE and u.get("step") in (None, "", "entry", "mine"):
        undo = [[(T("↩️ Undo"), f"swundo:{aid}")]] if not rec.get("partner") else (
            [[(T("🔁 Ask again"), f"trade:again:{rec['trade']}")]] if rec.get("trade") else [])
    send_message(chat_id, _T_come(T_dyn(_S_CANCELLED), chat_id, rec['give_day'], rec['give_part']) if SIMPLE else
                 T("❌ Swap cancelled. Your shift {shift} is unchanged.", shift=_shift_text(rec['give_day'], rec['give_part'])),
                 kb(undo + [[_menu_btn()]]))
    if SIMPLE:
        _tag_last(chat_id, _sw_tag(aid, rec))
    partner = rec.get("partner")
    if partner and partner.get("chat") in users:
        # (somebody who is not at the phone: kept and retried if Telegram refuses it, worded for them)
        name = html.escape(_full_name(_then(u, rec)), quote=False)
        _tell(partner["chat"], _L_come(_L(_S_THEY_CANCELLED, name=name), partner["chat"], partner["day"], partner["part"]) if SIMPLE else
              _L(N("❌ {name} cancelled the swap. Your shift is unchanged."), name=name),
              _L_MENU_ROW, key=f"swdrop:{aid}:b", **({"tag": _sw_tag(aid, rec)} if SIMPLE else {}))
    if u.get("step") == "swap_how" and _swap_ready(u.get("_swap") or {}):
        # Came from "You already have a swap": back to Step 3.
        ask_swap_how(chat_id, u)
    elif u.get("step") == "swap_give_part" and (u.get("_swap") or {}).get("give_part") in _SWAP_PART:
        ask_swap_want_day(chat_id, u)  # the check right after the first shift was chosen: carry on
    _reshow_offer(chat_id, u, rec.get("trade"))


def handle_approval_tap(group_chat, message_id, data, from_user) -> str:
    """A button tapped in the coordinators' group. First tap decides; a
    second tap never changes anything. Returns the short answer shown to the
    person who tapped (every tap gets one)."""
    _, _, rest = data.partition(":")
    verdict, _, aid = rest.partition(":")
    from_user = from_user or {}
    with _req_lock:
        v_chat = _appr_index.get(aid)
        u = users.get(v_chat) if v_chat is not None else None
        rec = (u.get("approvals") or {}).get(aid) if u else None
        if (not rec or verdict not in ("yes", "no", "undo", "done", "put", "redo", "reput")
                or group_chat not in _swap_groups(u, rec)):
            return "This swap is closed."
        if SWAP_APPROVERS and from_user.get("id") not in SWAP_APPROVERS:
            return "Only coordinators can answer this."
        if verdict in ("yes", "no") and rec.get("status") != "pending":
            # Already settled (or cancelled): make the post say so, so a
            # coordinator isn't left tapping a dead button.
            by = rec.get("by_first") or rec.get("by") or "a coordinator"
            stale_text = {"approved": f"Already approved by {by}.", "declined": f"Already declined by {by}.",
                          "withdrawn": "The volunteer cancelled this swap.",
                          "cancelled": "The volunteer cancelled this swap.",
                          "expired": "This swap expired: that date has passed."}.get(rec.get("status"), "This swap is closed.")
        else:
            stale_text = None
    if verdict in ("done", "put"):
        return _slot_done(v_chat, aid, rec, "todo" if verdict == "done" else "undo", from_user, group_chat, message_id)
    if verdict in ("redo", "reput"):
        return _slot_redo(v_chat, aid, rec, "todo" if verdict == "redo" else "undo", from_user)
    if verdict == "undo":
        return _undo_tap(v_chat, aid, rec, from_user, group_chat, message_id)
    if stale_text is not None:
        _refresh_post(v_chat, aid, rec, (group_chat, message_id))
        return stale_text
    partner = rec.get("partner")
    with _req_lock:
        if rec.get("status") != "pending":
            return "Somebody else just answered this."
        if not _dates_ok(*_swap_days(rec)):
            rec["status"] = "expired"
            expired = True
        else:
            expired = False
            who = f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip() or "a coordinator"
            rec["status"] = "approved" if verdict == "yes" else "declined"
            rec["auto"] = SWAP_AUTO  # (the post says "updating the schedule", not "waiting for a form")
            rec["by"] = who
            rec["by_first"] = _by_first(from_user, who)  # r5 group: + last initial when two share a first name
            rec["by_id"] = from_user.get("id")
            rec["at"] = _utcnow().isoformat(timespec="seconds")
            rec["undo_btn"] = True
    people = [(v_chat, rec["give_day"], rec["give_part"])]
    if partner and partner.get("chat") in users:
        people.append((partner["chat"], partner["day"], partner["part"]))
    _refresh_post(v_chat, aid, rec, (group_chat, message_id))
    if expired and SIMPLE:
        for c, day, part in people:
            if _come_on(c, day, part):
                _tell(c, _L_come(_L(_S_NOT_OK), c, day, part), _L_MENU_ROW, key=f"swexp:{aid}:{c}", tag=_sw_tag(aid, rec))
        return "This swap expired: that date has passed."
    if expired:
        for c, day, part in people:
            _tell(c, _L(N("Your swap for {shift} expired because nobody answered in time."), shift=_L_shift(day, part)),
                  _L_MENU_ROW, key=f"swexp:{aid}:{c}", tag=_sw_tag(aid, rec))
        return "This swap expired: that date has passed."
    safe_who = html.escape(who, quote=False)
    names = " and ".join(str(p["name"]).split(" ")[0] for p in _swap_people(v_chat, rec))
    if verdict == "no":
        with _req_lock:
            rec.pop("_tap", None)
        for c, day, part in people:
            _queue_say(c, _L_come(_L(_S_NOT_OK), c, day, part) if SIMPLE else
                       _L(N("❌ {name} did not approve your swap for {shift}. Your shift stays the same."),
                             shift=_L_shift(day, part), name=safe_who), _L_MENU_ROW, tag=_sw_tag(aid, rec))
        _flush_group_outbox()
        return f"Declined. {names} was told." if len(people) == 1 else f"Declined. {names} were told."
    _swap_deliver(v_chat, u, aid, rec, (LEAD_APPROVED, {"name": safe_who}))
    if rec.get("auto"):
        return f"Approved. {names} {'were' if ' and ' in names else 'was'} told."
    return f"Approved. {names} got the form to send."


def _expire_swaps(chat_id, u, here: bool = True) -> None:
    """Called on every update from a volunteer (and, r5 group, once a minute
    for everybody with here=False: nobody is at the phone): a swap of theirs (asked or
    agreed to) that is still waiting, or approved but never submitted, and
    whose day has passed is closed once. Both volunteers are told and the
    group's post is marked."""
    if not SWAP_ENABLED:
        return
    todo = [(chat_id, u, aid, rec) for aid, rec in list((u.get("approvals") or {}).items())] + _partner_swaps(chat_id)
    for a_chat, a, aid, rec in todo:
        partner = rec.get("partner")
        days = _ask_days(rec) if rec.get("status") == "pending" else [rec.get("give_day")] + ([partner.get("day")] if partner else [])
        if rec.get("status") not in ("pending", "approved") or _dates_ok(*days):
            continue
        if SIMPLE and rec.get("status") == "approved" and rec.get("auto"):
            if _swap_over(a_chat, rec):
                _close_over(a_chat, aid, rec)
            continue  # approved, and the bot sends its form: it never "expires", and the volunteers are told nothing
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
                if SIMPLE:
                    _unhand(*forms)
            elif was != "pending":
                continue
            rec["status"] = "expired"
            rec.pop("undo_btn", None)
        people = [(a_chat, rec["give_day"], rec["give_part"])]
        if partner and partner.get("chat") in users:
            people.append((partner["chat"], partner["day"], partner["part"]))
        for c, day, part in people:
            if SIMPLE and was == "pending":
                if not _come_on(c, day, part):
                    continue  # their own day is over too: nothing left to do or to know
                if c == chat_id and here:
                    with use_lang(lang_for(c)):
                        _say_first(c, _T_come(T_dyn(_S_NOT_OK), c, day, part))
                else:
                    _tell(c, _L_come(_L(_S_NOT_OK), c, day, part), _L_MENU_ROW, key=f"swexp:{aid}:{c}", tag=_sw_tag(aid, rec))
                continue
            if c == chat_id and here:  # the one who is here right now: one line above whatever they asked for
                with use_lang(lang_for(c)):
                    _say_first(c, T("Your swap for {shift} expired.", shift=_shift_text(day, part)))
            elif was == "pending" and not here:
                # (the minute tick: nobody answered and nobody is at the phone -- said plainly)
                _tell(c, [_L(N("Your swap for {shift} expired because nobody answered in time."), shift=_L_shift(day, part)), " ",
                          _L(N("Your shift is unchanged."))], _L_MENU_ROW, key=f"swexp:{aid}:{c}", tag=_sw_tag(aid, rec))
            else:
                _tell(c, _L(N("Your swap for {shift} expired."), shift=_L_shift(day, part)), _L_MENU_ROW, key=f"swexp:{aid}:{c}", tag=_sw_tag(aid, rec))
        _refresh_post(a_chat, aid, rec)


def _swap_over(a_chat, rec: dict) -> bool:
    """Every day of this swap (given up and taken) has passed."""
    days = [_parse_mdy(d) for p in _swap_people(a_chat, rec) for d in (p["day"], (p["take"] or ("",))[0])]
    return all(d < _today() for d in days if d is not None)


def _close_over(a_chat, aid, rec: dict) -> None:
    """An approved swap whose form never went through, and all its days are over: closed without a word to the volunteers;
    the coordinators need not send that form any more."""
    with _req_lock:
        if rec.get("over"):
            return
        rec["over"] = True
        forms = [r for p in _swap_people(a_chat, rec) for r in (users.get(p["chat"]) or {}).get("requests") or []
                 if r.get("swap_aid") == aid and r.get("kind") == "absence" and not r.get("superseded")]
        unsent = [r for r in forms if r.get("status") == "opened" and not r.get("rid") and not r.get("swap_off")]
        if unsent and len(unsent) == len(forms):
            rec["status"] = "expired"
            rec.pop("undo_btn", None)
        for r in unsent:
            r["swap_off"] = True
    _unhand(*unsent, note="That day has passed.")
    _refresh_post(a_chat, aid, rec)


def _again_rows(code) -> list:
    """[🔁 Ask someone else] [🏠 Menu] under a notice for the volunteer who asked, as data (worded when it is sent)."""
    return [[[_L(N("🔁 Ask someone else")), f"trade:again:{code}"]], [[_L(_TRADE_MENU[0]), _TRADE_MENU[1]]]]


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
        return T("That swap is no longer open.")
    _a_chat, a, t = found
    if SIMPLE:  # (why does not matter to them: there is nothing to answer any more)
        over = not _trade_open(t) and not (t.get("status") == "agreed" and t.get("with") == chat_id)
        return T("That swap is no longer open.") if over else None
    first = _esc(a.get("first_name") or T("They"))
    full = _esc(_full_name(a)) or T("This volunteer")
    status = t.get("status")
    if status == "agreed":
        if t.get("with") == chat_id:
            return None
        return T("{name} already arranged this swap with someone else, so it is no longer open.", name=first)
    if status == "said_no" and chat_id in (t.get("no") or []):
        return T("You already said No to this swap.")
    if status != "open":
        return T("This swap was cancelled.")
    if not _dates_ok(t.get("give_day"), t.get("want_day")):
        return T("{name}'s swap is no longer open: that day has passed.", name=full)
    if not _trade_fresh(t):
        return T("{name}'s swap is no longer open: nobody answered within 7 days. "
                 "Please ask {first} to send it again.", name=full, first=first)
    return None


def _trade_said_yes(chat_id, found, code) -> None:
    """This volunteer already said Yes: tell them where it stands, with the
    one button they need next."""
    a_chat, a, t = found
    aid = t.get("aid") or ""
    rec = (a.get("approvals") or {}).get(aid) or {}
    status = rec.get("status")
    me = users.get(chat_id) or {}
    if status == "pending":
        send_message(chat_id, T("✅ You already said Yes.") + " " + T_dyn(_WAIT_OK) if SIMPLE else
                     T("You already said Yes. Waiting for a coordinator."),
                     kb([[(T_dyn(SWAP_CANCEL), f"swstop:trade:out:{code}")], [_trade_menu()]]))
    elif status == "approved":
        mine = next((r for r in _approved_unsent(me) if r.get("swap_aid") == aid), None)
        if mine is not None and SIMPLE:
            _approved_screen(chat_id, me, mine)
        elif SIMPLE:
            if rec.get("back"):  # (one of the two cancelled it since)
                send_message(chat_id, T("That swap is no longer open."), kb([[_trade_menu()]]))
                return
            send_message(chat_id, T_dyn(LEAD_SIMPLE) + "\n" + T("🔴 You give up: {shift}", shift=_shift_text(t["want_day"], t["want_part"])) + "\n"
                         + T("🟢 You take: {shift}", shift=_shift_text(t["give_day"], t["give_part"])),
                         kb([[(T_dyn(SWAP_CANCEL), f"swstop:swcancel:{aid}")], [_trade_menu()]]))
        elif mine is not None:
            send_message(chat_id, T("You already said Yes. ⚠️ The swap is approved, but <b>NOT done yet</b>.") + " " + T_dyn(_LAST_STEP),
                         _form_markup(_unsent_url(me, mine), aid))
        elif (rec.get("todo") or {}).get("state") == "done":
            send_message(chat_id, T("✅ This swap is done. Your new shift is confirmed: {shift}.",
                                    shift=_shift_text(t['give_day'], t['give_part'])), kb([[_trade_menu()]]))
        else:
            send_message(chat_id, T("You already said Yes. The swap is approved."), kb([[_trade_menu()]]))
    elif status == "declined":
        send_message(chat_id, _T_come(T_dyn(_S_NOT_OK), chat_id, t["want_day"], t["want_part"]) if SIMPLE else
                     T("A coordinator did not approve this swap. Your shift stays the same."),
                     kb([[_trade_menu()]]))
    else:
        send_message(chat_id, T("That swap is no longer open.") if SIMPLE else T("This swap was cancelled."), kb([[_trade_menu()]]))


def _trade_precheck(chat_id, u, sw, fresh=True, skip=None) -> bool:
    """A two-person swap for these shifts may be started (or go on). False:
    the reason is on screen (already approved / already has a swap for that
    shift / already asked somebody)."""
    ready = _approved_hit(u, sw["give_day"], sw["give_part"])
    if ready is not None:
        if fresh:
            reset_answers(u)
        _approved_screen(chat_id, u, ready)
        return False
    hit = _swap_conflict(chat_id, u, sw["give_day"], sw["give_part"], links=False, skip=skip)
    if hit:
        _swap_dup_screen(chat_id, hit)
        return False
    return True


def _trade_create(chat_id, u, sw) -> str:
    """The record of a two-person swap that waits for the other volunteer's
    answer. Returns its code (the link is t.me/<bot>?start=trade_<code>)."""
    replaced = []
    with _req_lock:
        trades = u.setdefault("trades", {})
        for old, t in trades.items():
            # A second link for the same shift replaces the first.
            if t.get("status") == "open" and _overlap(t.get("give_day"), t.get("give_part"),
                                                      sw["give_day"], sw["give_part"]) and _own(u, t):
                t["status"] = "replaced"
                replaced.append((old, t))
        while True:
            code = secrets.token_urlsafe(8)[:10].replace("-", "x").replace("_", "y")
            if code not in _trade_index:
                break
        trades[code] = {
            "give_day": sw["give_day"], "give_part": sw["give_part"],
            "want_day": sw["want_day"], "want_part": sw["want_part"],
            "created": _utcnow().isoformat(timespec="seconds"), "status": "open", "who": _who(u),
        }
        _trade_index[code] = chat_id
        while len(trades) > MAX_TRADES_PER_USER:
            # The oldest one that is over. A question still open, or a swap still with the coordinators, is never dropped.
            old = next((k for k, x in trades.items() if k != code and not _trade_open(x)
                        and not _swap_in_use((u.get("approvals") or {}).get(x.get("aid") or "") or {})), None)
            if old is None:
                break
            trades.pop(old)
            _trade_index.pop(old, None)
    for old, t in replaced:
        _trade_closed(chat_id, u, old, t)
    return code


def _trade_manage(chat_id, u, code) -> None:
    """'✏️ Change this swap' while the other volunteer has not answered: the
    two shifts are kept, only the WHO is asked again. Nothing is taken back
    until one of the answers is tapped, and every answer works by itself
    (no step), so an old copy of this screen is harmless."""
    t = (u.get("trades") or {}).get(code)
    if not t or not _trade_open(t):
        if u.get("step") == "swap_who":
            reset_answers(u)
        send_message(chat_id, T("That swap was already answered or cancelled."), kb([[_menu_btn()]]))
        return
    if u.get("step") == "swap_who":
        reset_answers(u)
    b = users.get(t.get("to")) if _is_chat_id(t.get("to")) else None
    name = _esc(b.get("first_name") or "") if b is not None and has_profile(b) else ""
    send_message(chat_id, T("<b>Are you swapping with someone?</b>") + "\n" + _swap_two(t) if SIMPLE else
                 T("🔴 You give up: {shift}", shift=_shift_text(t["give_day"], t["give_part"])) + "\n"
                 + T("🟢 You take: {shift}", shift=_shift_text(t["want_day"], t["want_part"])) + "\n\n"
                 + (T("You asked <b>{name}</b>. No answer yet. What do you want to do?", name=name) if name else
                    T("Nobody has answered yet. What do you want to do?")),
                 kb([[(T_dyn(JUST_ME), f"trade:solo:{code}")],
                     [(T("👥 Swap with someone else"), f"trade:pick:{code}")], [_trade_menu()]] if SIMPLE else
                    [[(T_dyn(JUST_ME), f"trade:solo:{code}")],
                     [(T("👥 Swap with someone else"), f"trade:pick:{code}")],
                     [(T("⏳ Keep waiting"), f"trade:keep:{code}")],
                     [(T_dyn(SWAP_CANCEL), f"swstop:trade:cancel:{code}")],
                     [_trade_menu()]]))


def _trade_to_solo(chat_id, u, code) -> None:
    """Nobody to swap with after all: the same two shifts go on as 'just me',
    and the question is taken back (whoever got it is told). When the swap can
    NOT go on (coordinators unreachable, another swap for that shift) the
    question stays open: nothing the volunteer had is lost."""
    with _req_lock:
        t = (u.get("trades") or {}).get(code)
        ok = bool(t and _trade_open(t))
        if ok:
            t["status"] = "cancelled"  # (nobody can say Yes while it is being sent)
    if not ok:
        if u.get("step") == "swap_who":  # (an old button never costs them what they are in the middle of)
            reset_answers(u)
        send_message(chat_id, T("That swap was already answered or cancelled."), kb([[_menu_btn()]]))
        return
    reset_answers(u)
    u["_swap"] = {k: t[k] for k in ("give_day", "give_part", "want_day", "want_part")}
    u["step"] = "swap_how"
    done = False
    try:
        done = _swap_solo(chat_id, u, code)
    finally:
        if not done:
            with _req_lock:
                t["status"] = "open"
            reset_answers(u)


def _link_rows(u: dict, code: str, t: dict) -> tuple:
    """(button rows, how-to sentence) of the screen that hands the volunteer
    who asks the link to send: 📤 share, 👥 choose them here, ❌, 🏠."""
    name = bot_username()
    rows = []
    if name:
        link = f"https://t.me/{name}?start=trade_{code}"
        share = "https://t.me/share/url?" + urllib.parse.urlencode(
            {"url": link, "text": _share_text(u, t)},
            quote_via=urllib.parse.quote,
        )
        rows.append([{"text": T("📤 Send the question to them"), "url": share}])
        how = T("Tap the button below, choose the volunteer you're swapping with, <b>then press Send ➤</b>. "
                "Nothing is sent until you press Send. They only have to answer <b>Yes</b> or <b>No</b>.")
    else:
        how = T("Ask the other volunteer to send this to this bot:\n<code>/trade {code}</code>", code=code)
    if not SIMPLE:
        rows.append([{"text": T("👥 Didn't get it? Choose them"), "callback_data": f"trade:pick:{code}"}])
        rows.append([{"text": T_dyn(SWAP_CHANGE), "callback_data": f"trade:change:{code}"}])
    rows.append([{"text": T_dyn(SWAP_CANCEL), "callback_data": f"swstop:trade:cancel:{code}"}])
    rows.append([{"text": T("🏠 Menu"), "callback_data": "trade:menu"}])
    return rows, how


def start_trade_offer(chat_id, u, shifts=None, code=None):
    """Make the link the volunteer sends to the person they swap with (the
    fallback when the bot cannot deliver the question itself). shifts: reuse
    these two shifts instead of the swap being built; code: the link of this
    swap exists already (show its screen again)."""
    sw = shifts or u["_swap"]
    t = (u.get("trades") or {}).get(code) if code else None
    if t is None:
        if not _trade_precheck(chat_id, u, sw, fresh=shifts is None, skip=sw.get("code")):
            return
        code = _trade_create(chat_id, u, sw)
        t = u["trades"][code]
    with _req_lock:
        t["link"] = True
    give = _shift_text(t["give_day"], t["give_part"])
    want = _shift_text(t["want_day"], t["want_part"])
    rows, how = _link_rows(u, code, t)
    if shifts is None:
        reset_answers(u)
    send_message(
        chat_id,
        T("<b>Almost done.</b>") + "\n" + T("🔴 You give up: {shift}", shift=give) + "\n"
        + T("🟢 You take: {shift}", shift=want) + f"\n\n{how}\n\n"
        + T("I'll message you when they answer. <b>Nothing changes until then.</b>"),
        {"inline_keyboard": rows},
    )


# ---- swap direct: the bot delivers the question itself --------------------------------
# The link (t.me/<bot>?start=trade_<code>) only reaches the bot when the other
# volunteer taps Telegram's START button after opening it; somebody who already
# has a chat with the bot sees that chat and nothing else. So after "Yes, I'm
# swapping with someone" the bot asks WHO, and when that person is a signed-up
# volunteer of the same side it sends them the Yes / No question itself.
#   step "swap_who"; u["_swap"] holds the two shifts (and "code" when the
#   swap's record exists already: "Didn't get it? Choose them").
#   trade record: "to" = the asked volunteer's chat id (may be somebody who
#   has not signed up yet: they see the question right after sign-up),
#   "to_phone" = the typed number of somebody the bot does not know yet,
#   "to_at" = when they were asked, "asks" = how many times,
#   "reminded" / "late" = the one reminder to them / the one notice to the asker.
WHO_TRIES_MAX = 5                                  # phone numbers one volunteer may try ...
WHO_TRIES_WINDOW = datetime.timedelta(hours=1)     # ... within this long
ASK_REMIND_AFTER = datetime.timedelta(hours=3)     # one reminder to the asked volunteer
ASK_LATE_AFTER = datetime.timedelta(hours=24)      # the asker is told once: no answer yet
_OFFER_TEXT = N("<b>{name} asks: can you swap shifts?</b>\n\n"
                "🔴 You give up: <b>{give}</b> ({first} takes it)\n"
                "🟢 You take: <b>{take}</b> ({first}'s shift)\n\n"
                "Is that OK?")
_S_OFFER = N("<b>{name} asks: can you swap shifts?</b>\n\n"
             "🔴 You give up: <b>{give}</b>\n"
             "🟢 You take: <b>{take}</b>")
_WHO_BTN = N("👥 Choose from my contacts")
_YES_BTN = N("✅ Yes")
_NO_BTN = N("❌ No")
_ANSWER_BTN = N("👉 Answer")
_S_SIDE = N("⚠️ That volunteer is {theirs}, you are {yours}. You can only swap with your own side.")
_OTHER_SIDE = N("Sorry, this swap can't be done here. That volunteer is on the {theirs} schedule and you are on the "
                "{yours} schedule. The two schedules are separate, so a shift can only be swapped with a "
                "volunteer on your own side.")


def _phone_key(phone) -> str:
    """A phone number as it is compared: digits only, US numbers with their 1."""
    d = "".join(ch for ch in i18n.gu_digits(str(phone or "")) if ch in "0123456789")
    return "1" + d if len(d) == 10 else d


def _who_kb() -> dict:
    """The keyboard key that opens Telegram's own list of the volunteer's
    chats and contacts (KeyboardButtonRequestUsers): the bot is told who was
    picked (message.users_shared), nothing else."""
    if SIMPLE:
        return {"keyboard": [[{"text": T_dyn(_WHO_BTN), "request_users": {"request_id": 1, "user_is_bot": False,
                                                                          "max_quantity": 1, "request_name": True}}],
                             [{"text": T_dyn(BACK)}]], "resize_keyboard": True, "is_persistent": True}
    return {"keyboard": [[{"text": T_dyn(_WHO_BTN),
                           "request_users": {"request_id": 1, "user_is_bot": False, "max_quantity": 1}}]],
            "resize_keyboard": True, "is_persistent": True}


def ask_swap_who(chat_id, u, note: str = "") -> None:
    """Who are you swapping with? Two messages, because a message carries
    either the keyboard key or inline buttons: the question with the key
    👥 Choose from my contacts, then the other ways out as buttons."""
    if SIMPLE:
        u["step"] = "swap_who"
        u["_rk"] = True
        for k in ("who", "who_name"):
            u["_swap"].pop(k, None)
        old = u.pop("_who_mid", None)
        result = _send_now(chat_id, _with_note(note, T("<b>Who are you swapping with?</b>\nTap 👥 below, or type their phone number.")), _who_kb())
        if (_refusal(result) or {}).get("final"):
            logger.error("Telegram refused the keyboard key of the swap question (HTTP %s); asked without it", result.get("error_code"))
            u.pop("_rk", None)
            send_message(chat_id, _with_note(note, T("<b>Who are you swapping with?</b>\nType their phone number here.")),
                         kb([[(T_dyn(BACK), "swwho:back")]]))
        elif result.get("ok"):
            u["_who_mid"] = (result.get("result") or {}).get("message_id")
            _delete_message(chat_id, old)
        elif old:
            u["_who_mid"] = old  # (nothing went out: the question that is on the screen is still that one)
        return
    sw = u["_swap"]
    u["step"] = "swap_who"
    u["_rk"] = True
    code = sw.get("code")
    result = _send_now(chat_id, _with_note(note, T("<b>Who are you swapping with?</b>\n"
                                                   "Tap <b>👥 Choose from my contacts</b> at the bottom of the screen and pick them.\n"
                                                   "Or type their phone number here.")), _who_kb())
    if (_refusal(result) or {}).get("final"):
        # Telegram does not take the key (it answered 400): the question without it, so nobody is told to tap a key that is not there.
        logger.error("Telegram refused the keyboard key of the swap question (HTTP %s); asked without it", result.get("error_code"))
        u.pop("_rk", None)
        send_message(chat_id, _with_note(note, T("<b>Who are you swapping with?</b>\nType their phone number here.")))
    rows = [[(T("🔗 Send a link instead"), "swwho:link")],
            [(T_dyn(JUST_ME), "swwho:solo")],
            [(T_dyn(BACK), "swwho:back")],
            [(T_dyn(SWAP_CANCEL), f"swstop:trade:cancel:{code}" if code else "swstop:who")],
            [_trade_menu()]]
    send_message(chat_id, T("Can't find them? Send them a link instead."), kb(rows))


def _who_again(chat_id, u, note: str) -> None:
    """One sentence, and the question stays open (the keyboard key is still there)."""
    if SIMPLE:
        ask_swap_who(chat_id, u, note)
        return
    send_message(chat_id, note, kb([[(T("🔗 Send a link instead"), "swwho:link")], [(T_dyn(JUST_ME), "swwho:solo")],
                                    [(T_dyn(BACK), "swwho:back")], [_trade_menu()]]))


def _who_by_phone(chat_id, phone_key: str):
    """Chat id of the signed-up volunteer with this full phone number (the
    asker themself only when nobody else has it), else None."""
    hits = []
    with _req_lock:
        for c, x in list(users.items()):
            if has_profile(x) and _phone_key(x.get("phone")) == phone_key:
                hits.append(c)
    others = [c for c in hits if c != chat_id]
    me = users.get(chat_id) or {}
    same = [c for c in others if (users.get(c) or {}).get("side") == me.get("side")]
    return (same or others or hits or [None])[0]


def _who_try(u: dict) -> bool:
    """Count one phone number tried. False: too many within the hour (so the
    bot cannot be used to find out whose number is a volunteer's)."""
    now = _utcnow()
    tries = [t for t in (u.get("_who_tries") or []) if isinstance(t, str) and (_when(t) or now) > now - WHO_TRIES_WINDOW]
    ok = len(tries) < WHO_TRIES_MAX
    if ok:
        tries.append(now.isoformat(timespec="seconds"))
    u["_who_tries"] = tries
    return ok


def _back_labels() -> set:
    out = set()
    for code in i18n.LANGS:
        with use_lang(code):
            out.add(T_dyn(BACK))
    return out


def _who_typed(chat_id, u, text) -> None:
    """Typed while "Who are you swapping with?" is open: a phone number (all
    ten digits), or something the bot cannot use."""
    phone = _typed_phone(text)
    labels = set()
    for code in i18n.LANGS:
        with use_lang(code):
            labels.add(T_dyn(_WHO_BTN))
    if SIMPLE and (text.strip() in _back_labels() or _norm(text) in ("back", "no one", "nobody")):
        code = (u.get("_swap") or {}).get("code")
        _trade_manage(chat_id, u, code) if code else ask_swap_how(chat_id, u)
        return
    if text.strip() in labels:
        # The key came back as plain text: this Telegram app cannot open the list of contacts (a very old app).
        _who_again(chat_id, u, T("The list can't be opened on this phone. Please type their phone number.") if SIMPLE else
                   T("The list of contacts can't be opened on this phone. Type their phone number here, "
                                 "or send them a link instead."))
        return
    if not phone:
        digits = any(ch in "0123456789" for ch in i18n.gu_digits(text))
        _who_again(chat_id, u, T("Please type the full phone number, all 10 digits, like <b>929 555 0100</b>.") if digits else
                   "" if SIMPLE else T("Tap <b>👥 Choose from my contacts</b> at the bottom of the screen, or type their phone number."))
        return
    _who_phone(chat_id, u, _phone_key(phone))


def _who_phone(chat_id, u, phone_key: str) -> None:
    if not _who_try(u):
        _who_again(chat_id, u, T("That was too many phone numbers. Please use the button.") if SIMPLE else
                   T("That was too many phone numbers. Please try again in an hour, "
                     "or tap <b>👥 Choose from my contacts</b> at the bottom of the screen."))
        return
    _who_picked(chat_id, u, _who_by_phone(chat_id, phone_key), phone_key=phone_key)


def _who_contact(chat_id, u, contact: dict) -> None:
    """A contact card sent while "Who are you swapping with?" is open: it is
    the OTHER volunteer's (found by Telegram id, else by the full number)."""
    owner = contact.get("user_id")
    if _is_chat_id(owner) and (owner == chat_id or has_profile(users.get(owner) or {})):
        _who_picked(chat_id, u, owner)
        return
    phone_key = _phone_key(contact.get("phone_number"))
    if len(phone_key) < 10:
        _who_again(chat_id, u, T("Please type the full phone number, all 10 digits, like <b>929 555 0100</b>."))
        return
    if not _who_try(u):
        _who_again(chat_id, u, T("That was too many phone numbers. Please use the button.") if SIMPLE else
                   T("That was too many phone numbers. Please try again in an hour, "
                     "or tap <b>👥 Choose from my contacts</b> at the bottom of the screen."))
        return
    found = _who_by_phone(chat_id, phone_key)
    _who_picked(chat_id, u, found if found is not None else (owner if _is_chat_id(owner) else None), phone_key=phone_key)


def handle_users_shared(chat_id, u, message: dict, from_user=None) -> None:
    """Telegram's answer to the key 👥 Choose from my contacts: message.users_shared
    {"request_id", "users": [{"user_id", ...}]} (Bot API 7.2; 7.0 had
    "user_ids": [...]; before that message.user_shared {"request_id", "user_id"})."""
    picked = None
    shared = message.get("users_shared")
    if isinstance(shared, dict):
        people = shared.get("users")
        if isinstance(people, list) and people and isinstance(people[0], dict):
            picked = people[0].get("user_id")
            name = " ".join(str(people[0].get(k) or "").strip() for k in ("first_name", "last_name")).strip()
            if SIMPLE and name and isinstance(u.get("_swap"), dict):
                u["_swap"]["who_name"] = name[:60]  # (somebody the bot does not know yet: shown on "Is this right?")
        elif isinstance(shared.get("user_ids"), list) and shared["user_ids"]:
            picked = shared["user_ids"][0]
    one = message.get("user_shared")
    if picked is None and isinstance(one, dict):
        picked = one.get("user_id")
    if not has_profile(u) or "_np" in u or u.get("step") in SIGNUP_STEPS:
        resume_signup(chat_id, u, from_user)
        return
    if u.get("step") != "swap_who" or not SWAP_ENABLED or not _swap_ready(u.get("_swap") or {}):
        # The key of a question that is over: take it away, say so.
        u["_rk"] = True  # (it IS there: forgotten only once a message that removes it went out)
        if SIMPLE:
            _say_first(chat_id, T_dyn(_STALE_BUTTON))  # (the key goes with the next message: _who_kb_gone)
        else:
            send_message(chat_id, T_dyn(_STALE_BUTTON), remove_kb())
        if u.get("step") in (None, "", "entry"):
            _back_to_menu(chat_id, u)
        else:
            resend_current(chat_id, u, from_user or {})  # the question they are in the middle of, with its buttons
        return
    if not _is_chat_id(picked):
        _who_again(chat_id, u, T("Tap <b>👥 Choose from my contacts</b> at the bottom of the screen, or type their phone number."))
        return
    _who_picked(chat_id, u, picked)


def _who_recap(chat_id, t: dict) -> None:
    """The two shifts once more, as the message that takes the keyboard key away."""
    send_message(chat_id, T("🔴 You give up: {shift}", shift=_shift_text(t["give_day"], t["give_part"])) + "\n"
                 + T("🟢 You take: {shift}", shift=_shift_text(t["want_day"], t["want_part"])))


def _who_picked(chat_id, u, b_chat, phone_key: str = "", sure: bool = False) -> None:
    """The volunteer said who they swap with (b_chat: that person's Telegram
    id = their private chat with the bot, None when only a phone number
    nobody signed up with is known)."""
    sw = u["_swap"]
    code = sw.get("code")
    t = (u.get("trades") or {}).get(code) if code else None
    if code and (t is None or not _trade_open(t)):
        # (the swap this was about was answered, cancelled or ran out meanwhile)
        reset_answers(u)
        _say_first(chat_id, T("That swap was already answered or cancelled."))
        ask_entry_choice(chat_id)
        return
    if b_chat == chat_id:
        ask_swap_who(chat_id, u, T("That's you. Choose the other volunteer."))
        return
    b = users.get(b_chat) if b_chat is not None else None
    known = b is not None and has_profile(b)
    if known and b.get("side") != u.get("side") and b.get("side") in SIDE_NAMES and u.get("side") in SIDE_NAMES:
        ask_swap_who(chat_id, u, T_dyn(_S_SIDE if SIMPLE else _OTHER_SIDE, theirs=T_dyn(SIDE_SHORT[b["side"]]), yours=T_dyn(SIDE_SHORT[u["side"]])))
        return
    if known and t is not None and b_chat in (t.get("no") or []):
        ask_swap_who(chat_id, u, T("{name} already said No to this swap.", name=_esc(b.get("first_name") or "")))
        return
    if SIMPLE and not sure:
        sw["who"] = [b_chat, phone_key]
        ask_swap_ok(chat_id, u)  # nothing goes out before ✅ Confirm
        return
    said_no = []
    if t is not None and _is_chat_id(t.get("to")) and t["to"] != b_chat and has_profile(users.get(t["to"]) or {}):
        t, said_no = None, list(t.get("no") or [])  # somebody else instead: the first one is told (_trade_create -> _trade_closed)
    if t is None:
        if not _trade_precheck(chat_id, u, sw, skip=code):
            return
        code = _trade_create(chat_id, u, sw)
        t = u["trades"][code]
        if said_no:
            t["no"] = said_no
    with _req_lock:
        old = users.get(t.get("to")) if _is_chat_id(t.get("to")) else None
        asked_before = old is not None and has_profile(old)  # (the same volunteer again, or somebody else)
        if not asked_before:
            t.pop("to", None)
            t.pop("to_phone", None)
            if b_chat is not None:
                t["to"] = b_chat
            elif phone_key:
                t["to_phone"] = phone_key
            t["to_at"] = _utcnow().isoformat(timespec="seconds")
            t.pop("reminded", None)
            t.pop("late", None)
    if asked_before:
        reset_answers(u)
        _swap_dup_screen(chat_id, (f"trade:cancel:{code}", _shift_text(t["give_day"], t["give_part"]),
                                   _esc(old.get("first_name") or "")))
        return
    reset_answers(u)
    if not SIMPLE:
        _who_recap(chat_id, t)
    if not known:
        with _req_lock:
            t["link"] = True
        rows, _how = _link_rows(u, code, t)
        if SIMPLE:
            send_message(chat_id, T_dyn(_SEND_HOW)
                         + "\n" + _swap_two(t), {"inline_keyboard": rows})
            _tag_last(chat_id, f"sw:{code}")
            return
        send_message(chat_id, T("They haven't used this bot yet. Send them this link. They tap it, then tap <b>START</b> "
                                "at the bottom, and sign up; then they will see your question."), {"inline_keyboard": rows})
        return
    _ask_send(chat_id, u, code, t)


def _ask_spec(a: dict, code: str, t: dict) -> tuple:
    """The Yes / No question for the asked volunteer, as data (worded in THEIR
    language when it goes out): the same screen the link opens."""
    a = _then(a, t)
    first = _L_esc(a.get("first_name")) if a.get("first_name") else _L(N("They"))
    spec = _L(_S_OFFER if SIMPLE else _OFFER_TEXT, name=_esc(_full_name(a)), first=first,
              give=_L_shift(t["want_day"], t["want_part"]), take=_L_shift(t["give_day"], t["give_part"]))
    yes, no = [_L(_YES_BTN), f"trade:yes:{code}"], [_L(_NO_BTN), f"trade:no:{code}"]
    return spec, [[yes], [no]] if SIMPLE else [[yes, no]]


def _ask_drop_queued(code: str) -> None:
    """A question that still waits in the queue is not sent any more."""
    with _req_lock:
        _group_pending[:] = [i for i in _group_pending if i.get("ask") != code]
        _group_outbox[:] = [i for i in _group_outbox if not (len(i) > 3 and isinstance(i[3], dict) and i[3].get("ask") == code)]


def _ask_deliver(a: dict, code: str, t: dict, lead=None) -> bool:
    """Send the question to the volunteer in t["to"] (kept and retried when
    Telegram is down). False: Telegram refuses for good, or they have blocked
    the bot -- nothing is left in the queue."""
    b_chat = t["to"]
    spec, rows = _ask_spec(a, code, t)
    if lead is not None:
        spec = [lead, "\n\n", spec]
    with _req_lock:
        t["asks"] = n = int(t.get("asks") or 0) + 1
        blocked = any(i.get("chat") == b_chat and i.get("blocked") for i in _group_pending)
    key = f"ask:{code}:{n}"
    if blocked:
        return False
    if _tell(b_chat, spec, rows, key=key, ask=code, tag=f"sw:{code}", **({"quiet": True} if lead is not None else {})):
        t["got"] = key  # it is in their chat
        return True
    with _req_lock:
        item = next((i for i in _group_pending if i.get("idem") == key), None)
        if t.get("got") == key or (item is not None and not item.get("blocked")):
            return True  # it went out behind older messages for them / Telegram is down: it waits in the queue
    _ask_drop_queued(code)
    return False


def _ask_send(chat_id, u, code: str, t: dict) -> None:
    """Deliver the question and tell the volunteer who asked what happened."""
    b = users.get(t.get("to")) or {}
    name = _esc(b.get("first_name") or T("the other volunteer"))
    if _ask_deliver(u, code, t):
        if SIMPLE:
            send_message(chat_id, T("✅ <b>Sent to {name}.</b>", name=name) + " " + T_dyn(_WAIT_OK) + "\n" + _swap_two(t),
                         kb([[(T_dyn(SWAP_CANCEL), f"swstop:trade:cancel:{code}")], [_trade_menu()]]))
            _tag_last(chat_id, f"sw:{code}")
            return
        send_message(chat_id, T("✅ Sent to <b>{name}</b>. I'll message you here when they answer. "
                                "<b>Nothing changes until then.</b>", name=name),
                     kb([[(T_dyn(SWAP_CHANGE), f"trade:change:{code}")],
                         [(T_dyn(SWAP_CANCEL), f"swstop:trade:cancel:{code}")], [_trade_menu()]]))
        return
    with _req_lock:
        t.pop("to", None)
        t.pop("to_at", None)
        t["link"] = True
    rows, _how = _link_rows(u, code, t)
    if SIMPLE:
        send_message(chat_id, T("⚠️ I couldn't reach <b>{name}</b>.", name=name) + "\n" + T_dyn(_SEND_HOW),
                     {"inline_keyboard": rows})
        _tag_last(chat_id, f"sw:{code}")
        return
    send_message(chat_id, T("⚠️ I couldn't reach <b>{name}</b> on Telegram. <b>Nothing was sent.</b> "
                            "Send them this link instead. They tap it, then tap <b>START</b> at the bottom.", name=name),
                 {"inline_keyboard": rows})


def _ask_live(item: dict) -> bool:
    """A queued question is still worth sending: the swap is open and still
    addressed to this volunteer."""
    found = _find_trade(str(item.get("ask") or ""))
    return bool(found and _trade_open(found[2]) and found[2].get("to") == item.get("chat")
                and item.get("chat") not in (found[2].get("no") or []))


def _open_questions(chat_id) -> list:
    """(asker's chat, asker, code, record) of the swap questions delivered to
    this volunteer that still wait for their Yes / No, oldest first."""
    out = []
    with _req_lock:
        for a_chat, a in list(users.items()):
            if a_chat == chat_id:
                continue
            for code, t in (a.get("trades") or {}).items():
                if (isinstance(t, dict) and t.get("to") == chat_id and _trade_open(t)
                        and chat_id not in (t.get("no") or []) and has_profile(a)):
                    out.append((a_chat, a, code, t))
    out.sort(key=lambda x: str(x[3].get("to_at") or x[3].get("created") or ""))
    return out


def _question_menu(chat_id, u: dict) -> tuple:
    """(lines, button rows) at the top of the menu and of My absences while
    another volunteer's question waits for this volunteer's answer."""
    qs = _open_questions(chat_id) if SWAP_ENABLED and has_profile(u) else []
    lines, rows = [], []
    for _a_chat, a, code, _t in qs[:2]:
        a = _then(a, _t)
        lines.append(T_dyn(_ASKS_YOU, name=_esc(_full_name(a))))
        rows.append([(T_dyn(_ANSWER_BTN) if len(qs) == 1 else T("👉 Answer {name}", name=str(a.get("first_name") or "")[:16]),
                      f"trade:show:{code}")])
    return lines, rows


def _claim_questions(chat_id, u: dict) -> "str | None":
    """Sign-up just finished: questions that were waiting for this phone
    number (or this Telegram id) are theirs now. Returns the first one's code."""
    mine = _phone_key(u.get("phone"))
    now = _utcnow().isoformat(timespec="seconds")
    with _req_lock:
        for a_chat, a in list(users.items()):
            for t in (a.get("trades") or {}).values():
                if not isinstance(t, dict) or a_chat == chat_id or t.get("status") != "open":
                    continue
                if t.get("to_phone") and t.get("to_phone") == mine and len(mine) >= 10 and not _is_chat_id(t.get("to")):
                    t["to"] = chat_id
                    t.pop("to_phone", None)
                    t["to_at"] = now
                elif t.get("to") == chat_id:
                    t["to_at"] = now  # the reminder's three hours start when they can see it
    qs = _open_questions(chat_id)
    return qs[0][2] if qs else None


def _question_is_off(chat, u: dict, code, spec) -> bool:
    """v4 simple: they have not answered yet: the question itself becomes "cancelled", with no new message."""
    mid = next((e[0] for e in reversed(u.get("_chat") or []) if e[2] == code), None)
    if not mid:
        return False
    with use_lang(lang_for(chat)):
        text, markup = _say(spec), _say_kb(_L_MENU_ROW, chat)
    result = call("editMessageText", {"chat_id": chat, "message_id": mid, "text": _tag(text), "parse_mode": "HTML", "reply_markup": markup})
    if not (isinstance(result, dict) and result.get("ok")):
        return False
    _changed_under(chat, mid)
    if u.get("_asked") == code:
        u.pop("_asked")
    for e in u["_chat"]:
        if e[0] == mid:
            e[1:] = ["must", ""]
    return True


def _trade_closed(a_chat, a, code: str, t: dict, tell=None) -> None:
    """The asker cancelled (or replaced) a question the bot had delivered:
    the asked volunteer is told, and its line leaves their menu."""
    b_chat = t.get("to")
    _ask_drop_queued(code)
    b = users.get(b_chat) if _is_chat_id(b_chat) else None
    if b is None or not has_profile(b) or b_chat in (t.get("no") or []) or not (t.get("got") or t.get("shown")):
        return  # (nobody the bot asked, or the question never reached them: nothing to take back)
    if b.get("step") == "trade_answer" and b.get("_trade") == code:
        reset_answers(b)
    if SIMPLE:
        # (they had not answered: the question itself changes, and nothing new is sent. A Yes on an old copy: "no longer open")
        _question_is_off(b_chat, b, code, _L(_S_THEY_CANCELLED, name=_esc(_full_name(_then(a, t)))))
        return
    (tell or _tell)(b_chat, _L(N("{name} cancelled their question about swapping shifts. Nothing has changed for you."),
                     name=_esc(_full_name(a))), _L_MENU_ROW, key=f"askcx:{code}")


def _answer_typed(chat_id, u, code, text) -> bool:
    """A typed Yes / No as the FIRST thing a volunteer does after the bot
    delivered another volunteer's question (it is the newest message in
    their chat): that is their answer. Anything else: not handled here."""
    if not SWAP_ENABLED or not has_profile(u) or needs_last_name(u) or "_np" in u or u.get("step") not in (None, "", "entry"):
        return False
    word = re.sub("[\U0001F3FB-\U0001F3FF\uFE0F]", "", text.strip().lower()).strip(".! ")
    yes = word in _YES_WORDS or i18n.yes_no(text) == "yes"
    no = word in _NO_WORDS or i18n.yes_no(text) == "no"
    found = _find_trade(code) if isinstance(code, str) else None
    if not (yes or no) or not found or found[2].get("to") != chat_id or not _trade_open(found[2]):
        return False
    handle_swap_callback(chat_id, u, "trade", f"{'yes' if yes else 'no'}:{code}")
    return True


def trade_tick() -> bool:
    """Once a minute (coord_tick): ONE reminder to a volunteer who has not
    answered a delivered question after 3 hours, and ONE notice to the asker
    after 24 hours. Never at night. True when something changed."""
    if _quiet_hours():
        return False
    now, remind, late = _utcnow(), [], []
    with _req_lock:
        for a_chat, a in list(users.items()):
            for code, t in (a.get("trades") or {}).items():
                b = users.get(t.get("to")) if isinstance(t, dict) and _is_chat_id(t.get("to")) else None
                asked = _when(t.get("to_at")) if b is not None else None
                if (asked is None or not has_profile(b) or not has_profile(a) or not _trade_open(t)
                        or t["to"] in (t.get("no") or []) or not (t.get("asks") or t.get("shown"))):
                    continue
                if not SIMPLE and now - asked >= ASK_REMIND_AFTER and not t.get("reminded") and (t.get("got") or t.get("shown")):
                    t["reminded"] = True
                    remind.append((a, code, t))
                if now - asked >= ASK_LATE_AFTER and not t.get("late") and not t.get("eve_told"):
                    t["late"] = True
                    late.append((a_chat, code, t, _esc(b.get("first_name") or "")))
    for a, code, t in remind:
        if not any(x[1] == code for x in late):
            _ask_deliver(a, code, t, lead=_L(N("⏰ <b>{name}</b> is still waiting for your answer."), name=_esc(_full_name(a))))
    for a_chat, code, t, name in late:
        if SIMPLE:
            _tell(a_chat, [_L(N("🟡 <b>No answer from {name} yet.</b>"), name=name), "\n", _L_shift(t["give_day"], t["give_part"])],
                  [[[_L(N("🔁 Ask someone else")), f"trade:pick:{code}"]], [[_L(SWAP_CANCEL), f"swstop:trade:cancel:{code}"]],
                   [[_L(_TRADE_MENU[0]), _TRADE_MENU[1]]]], key=f"asklate:{code}:{t.get('asks')}", quiet=True, tag=f"sw:{code}")
            continue
        _tell(a_chat, _L(N("🟡 <b>{name}</b> has not answered your swap question yet."), name=name),
              [[[_L(N("🔁 Ask again")), f"trade:reask:{code}"]], [[_L(SWAP_CHANGE), f"trade:change:{code}"]], [[_L(SWAP_CANCEL), f"swstop:trade:cancel:{code}"]],
               [[_L(_TRADE_MENU[0]), _TRADE_MENU[1]]]], key=f"asklate:{code}:{t.get('asks')}", quiet=True, tag=f"sw:{code}")
    return bool(remind or late)


def _share_text(u: dict, sw: dict) -> str:
    """The message the volunteer forwards to the one they swap with. Nobody
    knows which language THAT person reads, so (with Gujarati switched on) it
    says the same thing twice: English, then Gujarati. The screens the link
    opens are in the receiver's own language."""
    def one():
        return T("Jai Swaminarayan. {name} asks: can you swap shifts? "
                 "You take my {give}. I take your {want}. "
                 "Tap the link and answer Yes or No.", name=_full_name(_then(u, sw)),
                 give=_shift_text(sw["give_day"], sw["give_part"]), want=_shift_text(sw["want_day"], sw["want_part"])
                 ) + "\n" + T("Tap the link, then tap START at the bottom of the chat.")
    with use_lang("en"):
        text = one()
    if GUJARATI_ENABLED:
        with use_lang("gu"):
            twin = one()
        if twin != text and i18n.GU.get("Jai Swaminarayan. {name} asks: can you swap shifts? You take my {give}. "
                                        "I take your {want}. Tap the link and answer Yes or No."):
            text += "\n\n" + twin
    return text


def show_trade_offer(chat_id, u, code):
    """The other volunteer opened the link: the whole swap is already decided,
    so the only thing asked is Yes or No."""
    found = _find_trade(code)
    menu = kb([[_trade_menu()]])
    if not found or not found[2].get("want_day"):
        send_message(chat_id, T("That swap is no longer open."), menu)
        return
    a_chat, a, t = found
    a = _then(a, t)  # (as whoever asked)
    if a_chat == chat_id:
        send_message(chat_id, T("That's your own swap. Send it to the volunteer you're swapping with."), menu)
        return
    if a.get("side") != u.get("side"):
        # final review: still refused (Bhaiyo and Bheno have separate schedules), but said kindly and
        # clearly to BOTH people: the one who opened the link, and (once) the one who sent it.
        if a.get("side") not in SIDE_NAMES or u.get("side") not in SIDE_NAMES:
            send_message(chat_id, T("That swap is no longer open."), menu)
            return
        send_message(chat_id, T_dyn(_S_SIDE, theirs=T_dyn(SIDE_SHORT[a["side"]]), yours=T_dyn(SIDE_SHORT[u["side"]])) if SIMPLE else
                     T("Sorry, this swap can't be done here. {name} is on the {theirs} schedule and you are on the "
                                "{yours} schedule. The two schedules are separate, so a shift can only be swapped with a "
                                "volunteer on your own side.\n<b>Nothing has changed for you.</b>",
                                name=_esc(_full_name(a)), theirs=T_dyn(SIDE_SHORT[a["side"]]), yours=T_dyn(SIDE_SHORT[u["side"]])),
                     menu)
        with _req_lock:
            told = t.setdefault("cross", [])
            first_time = chat_id not in told and t.get("status") == "open" and _dates_ok(t.get("give_day"), t.get("want_day"))
            if first_time:
                told.append(chat_id)
            if t.get("to") == chat_id:
                t.pop("to", None)  # (asked before they signed up: the question leaves their menu)
        if first_time:
            _tell(a_chat, _L_come(_L(_S_THEY_CANT, name=_esc(_full_name(u))), a_chat, t["give_day"], t["give_part"]) if SIMPLE else
                  _L(N("❌ {name} opened your swap, but {name} is on the {theirs} schedule. A shift can only be "
                               "swapped with a volunteer on your own side ({yours}).\nYour shift {shift} is unchanged."),
                             name=_esc(_full_name(u)), theirs=_L(SIDE_SHORT[u["side"]]),
                             yours=_L(SIDE_SHORT[a["side"]]), shift=_L_shift(t["give_day"], t["give_part"])),
                  _again_rows(code), key=f"cross:{code}:{chat_id}", **({"tag": f"sw:{code}"} if SIMPLE else {}))
        return
    closed = _trade_closed_text(chat_id, found)
    if closed:
        send_message(chat_id, closed, menu)
        return
    if t.get("status") == "agreed":
        _trade_said_yes(chat_id, found, code)
        return
    if chat_id in (t.get("no") or []):
        send_message(chat_id, T("You already said No to this swap."), menu)
        return
    who = html.escape(_full_name(a), quote=False)
    first = html.escape(a.get("first_name") or T("They"), quote=False)
    u["step"] = "trade_answer"
    u["_trade"] = code
    t["opened"] = True  # r5 vol: somebody opened the link (form_tick: "nobody has opened your swap question" is not sent)
    if t.get("to") == chat_id:
        t["shown"] = True
    send_message(
        chat_id,
        T_dyn(_S_OFFER if SIMPLE else _OFFER_TEXT, name=who, first=first,
              give=_shift_text(t['want_day'], t['want_part']), take=_shift_text(t['give_day'], t['give_part'])),
        kb([[(T_dyn(_YES_BTN), f"trade:yes:{code}")], [(T_dyn(_NO_BTN), f"trade:no:{code}")]] if SIMPLE else
           [[(T_dyn(_YES_BTN), f"trade:yes:{code}"), (T_dyn(_NO_BTN), f"trade:no:{code}")]]),
    )
    if SIMPLE:
        _tag_last(chat_id, f"sw:{code}")


@english
def _trade_reason(me: dict, other: dict, their_shift: str) -> str:
    o = _full_name(other)
    return (f"TRADE with {o} (both agreed in Telegram): {o} covers this shift; "
            f"{_full_name(me)} covers {their_shift} instead.")


def _trade_withdraw(chat_id, u, found, code) -> None:
    """The volunteer who said Yes takes it back (No after Yes, or Cancel)."""
    a_chat, a, t = found
    a_shift = _shift_text(t["give_day"], t["give_part"])
    b_shift = _shift_text(t["want_day"], t["want_part"])
    with _req_lock:
        rec = (a.get("approvals") or {}).get(t.get("aid") or "")
        status = rec.get("status") if rec else None
        me = _full_name(_then(u, rec.get("partner")) if rec else u)  # (the name they said Yes with)
        if status == "pending":
            rec["status"] = "withdrawn"
            rec["withdrawn_by"] = me
            t["status"] = "withdrawn"
    menu = kb([[_trade_menu()]])
    if status == "approved" and _stop_late(chat_id, u, t.get("aid")):
        return
    if status == "approved":
        mine = next((r for r in _approved_unsent(u) if r.get("swap_aid") == t.get("aid")), None)
        if mine is not None:
            cancel_approved_swap(chat_id, u, t["aid"])
            return
        first = _esc(a.get("first_name") or T("the other volunteer"))
        # final review: the way out is ON this message (the menu's button has another label), then Menu
        sent = next((r for r in reversed(u.get("requests") or []) if r.get("swap_aid") == t.get("aid")
                     and r.get("kind") == "absence" and r.get("status") in ("sent", "applied", "pending", "review")), None)
        rows = ([[(T("↩️ I can come · {when}", when=_rec_when(sent, button=True)), f"latest:cancel:{sent['ref']}")]]
                if sent is not None and cancel_enabled() else [])
        send_message(chat_id, T("This swap is already approved and your form was sent. If you can't do it after all, "
                                "tap ↩️ I can come below, and tell {name}.", name=first) if rows else
                     T("This swap is already approved and your form was sent. If you can't do it after all, "
                       "please tell {name} and a coordinator.", name=first), kb(rows + [[_trade_menu()]]))
        return
    if status != "pending":
        _trade_said_yes(chat_id, found, code)
        return
    _refresh_post(a_chat, t.get("aid"), rec)
    if u.get("step") == "trade_answer" and u.get("_trade") == code:
        reset_answers(u)
    send_message(chat_id, _T_come(T_dyn(_S_CANCELLED), chat_id, t["want_day"], t["want_part"]) if SIMPLE else
                 T("❌ Swap cancelled. Your shift {shift} is unchanged.", shift=b_shift), menu)
    if SIMPLE:
        _tag_last(chat_id, f"sw:{code}")
    _tell(a_chat, _L_come(_L(_S_THEY_CANCELLED, name=_esc(me)), a_chat, t["give_day"], t["give_part"]) if SIMPLE else
                  _L(N("❌ {name} cancelled the swap. Your shift {shift} is unchanged."), name=_esc(me),
                     shift=_L_shift(t["give_day"], t["give_part"])), _again_rows(code), key=f"trout:{code}:{chat_id}", tag=f"sw:{code}")
    _reshow_offer(chat_id, u, code)


def _trade_yes(chat_id, u, found, code) -> None:
    """Yes: the whole swap was set by the volunteer who asked."""
    a_chat, asker, t = found
    a = _then(asker, t)  # (as whoever asked)
    menu = kb([[_trade_menu()]])
    with use_lang("en"):  # for the coordinators and the form (the swap's record)
        a_shift = _shift_text(t["give_day"], t["give_part"])
        b_shift = _shift_text(t["want_day"], t["want_part"])
    first = _esc(a.get("first_name") or T("They"))
    if (_swap_conflict(a_chat, a, t["give_day"], t["give_part"], links=False, skip=code)
            or _approved_hit(a, t["give_day"], t["give_part"]) is not None):
        with _req_lock:
            t["status"] = "cancelled"
        send_message(chat_id, T("That swap is no longer open.") if SIMPLE else
                     T("{name} already has a swap for that shift, so this one is no longer open.", name=first), menu)
        return
    ready = _approved_hit(u, t["want_day"], t["want_part"])
    if ready is not None:
        _approved_screen(chat_id, u, ready)
        return
    away = (_away_on(u, t["give_day"], t["give_part"]) or _away_on(u, t["want_day"], t["want_part"])) if SIMPLE else None
    if away is not None:
        send_message(chat_id, T("⚠️ You already said you can't come: {when}.", when=_esc(_rec_when(away))), kb([[(T("❌ Tell them No"), f"trade:no:{code}")], [_trade_menu()]]))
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
        send_message(chat_id, _trade_closed_text(chat_id, found) or T("That swap is no longer open."), menu)
        return
    b_name = _esc(_full_name(u))
    aid, rec = _swap_submit(
        a_chat, asker, t["give_day"], t["give_part"], "trade",
        f"{b_shift} (swap with {_full_name(u)})", _trade_reason(a, u, b_shift),
        partner=(chat_id, u, t["want_day"], t["want_part"],
                 f"{a_shift} (swap with {_full_name(a)})", _trade_reason(u, a, a_shift)),
        trade=code, who=t)
    if rec is not None and rec.get("held"):
        # r5 group: the group refuses the bot. The swap is kept and posted when it can be; both are told the truth.
        with _req_lock:
            t["aid"] = aid
        if t.get("to") != chat_id:
            _trade_closed(a_chat, a, code, t)
        if not _busy_elsewhere(u, code):
            reset_answers(u)
        send_message(chat_id, T_dyn(_S_HELD) + "\n" + T("🔴 You give up: {shift}", shift=_shift_text(t["want_day"], t["want_part"])) + "\n"
                     + T("🟢 You take: {shift}", shift=_shift_text(t["give_day"], t["give_part"])) if SIMPLE else
                     T("⚠️ I can't reach the coordinators right now. Your swap is <b>NOT sent</b>.") + "\n"
                     + T("Please contact a coordinator directly. I will keep trying, and I will message you here when it is sent."),
                     kb([[(T_dyn(SWAP_CANCEL), f"swstop:trade:out:{code}")], [_menu_btn()]]))
        if SIMPLE:
            _tag_last(chat_id, f"sw:{code}")
            return  # (the one who asked reads "I'll message you when it's approved": still true)
        _tell(a_chat, [_L(N("⚠️ {name} said Yes to your swap, but I can't reach the coordinators right now. "
                            "The swap is <b>NOT sent</b>."), name=b_name), "\n",
                       _L(N("Please contact a coordinator directly. I will keep trying, and I will message you here when it is sent."))],
              [[[_L(SWAP_CANCEL), f"swstop:swdrop:{aid}"]]] + _L_MENU_ROW, key=f"held:{aid}:a")
        return
    if rec is None:
        # Coordinators unreachable: the offer stays open so Yes works again.
        with _req_lock:
            t["status"] = "open"
            t.pop("with", None)
            tell_asker = not t.get("told_unreachable")
            t["told_unreachable"] = True
        if not _busy_elsewhere(u, code):
            u["step"], u["_trade"] = "trade_answer", code
        send_message(chat_id, T_dyn(_S_TRY_AGAIN) if SIMPLE else
                     T("⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b> "
                       "Please tap Yes again in a few minutes."),
                     kb([[(T("✅ Yes"), f"trade:yes:{code}")], [(T("❌ No"), f"trade:no:{code}")]] if SIMPLE else
                        [[(T("✅ Yes"), f"trade:yes:{code}"), (T("❌ No"), f"trade:no:{code}")]]))
        if SIMPLE:
            _tag_last(chat_id, f"sw:{code}")
            tell_asker = False  # (they were told "I'll message you when it's approved": still true, nothing for them to do)
        if tell_asker:
            _tell(a_chat, _L(N("⚠️ {name} said Yes to your swap, but I couldn't reach the coordinators. "
                               "<b>Nothing was sent.</b> They will tap Yes again in a few minutes."), name=b_name),
                  [[[_L(_TRADE_MENU[0]), _TRADE_MENU[1]]]])
        return
    with _req_lock:
        t["aid"] = aid
    if t.get("to") != chat_id:
        _trade_closed(a_chat, a, code, t)  # somebody with the link was faster: whoever was asked here is told
    if not _busy_elsewhere(u, code):
        reset_answers(u)
    if rec["status"] == "approved":
        # No coordinators' group: both go straight to their own form.
        _swap_deliver(a_chat, asker, aid, rec, (LEAD_SAID_YES, {"name": b_name}), (LEAD_NOT_SENT, {}))
        return
    _at_the_phone(chat_id)
    _queue_swap_sent(a_chat, aid, rec)
    _flush_group_outbox()


def handle_swap_callback(chat_id, u, kind, value, message_id=None):
    sw = u.get("_swap") or {}
    step = u.get("step")
    if kind == "swgive":
        if value == "back" and step == "swap_give_part":
            ask_swap_give_day(chat_id, u)
            return
        if step != "swap_give_part" or value not in _SWAP_PART or not sw.get("give_day"):
            _swap_stale(chat_id, u)
            return
        sw["give_part"] = value
        if _swap_away(chat_id, u, "give", value):
            return
        # Checked as soon as the shift given up is known, not after two more questions.
        ready = _approved_hit(u, sw["give_day"], value)
        if ready is not None:
            reset_answers(u)
            _approved_screen(chat_id, u, ready)
            return
        hit = _swap_conflict(chat_id, u, sw["give_day"], value, links=False)  # an unanswered link is replaced later
        if hit:
            _swap_dup_screen(chat_id, hit)
            return
        ask_swap_want_day(chat_id, u)
        return
    if kind == "swwant":
        if (value == "same" and step == "swap_want_day" and sw.get("give_day")
                and sw.get("give_part") in ("am", "pm")):
            # One tap: the other half of the same day.
            sw["want_day"] = sw["give_day"]
            sw["want_part"] = "pm" if sw["give_part"] == "am" else "am"
            if message_id:
                edit_message(chat_id, message_id, T("Day I want instead: <b>{day}</b>", day=_nice(sw['give_day'])))
            ask_swap_how(chat_id, u)
            return
        if value == "backday" and step == "swap_want_day" and sw.get("give_day"):
            sw.pop("want_day", None)
            sw.pop("want_part", None)
            u["step"] = "swap_give_part"
            _ask_swap_give_part(chat_id, u)
            return
        if value == "back" and step == "swap_want_part" and sw.get("give_part") in _SWAP_PART:
            ask_swap_want_day(chat_id, u)
            return
        if step != "swap_want_part" or value not in _SWAP_PART or not sw.get("give_day") or not sw.get("want_day"):
            _swap_stale(chat_id, u)
            return
        sw["want_part"] = value
        if _swap_away(chat_id, u, "want", value):
            return
        ask_swap_how(chat_id, u)
        return
    if kind == "swok":
        _swap_ok_tap(chat_id, u, value)
        return
    if kind == "swhow":
        if step != "swap_how" or not _swap_ready(sw) or value not in ("person", "solo", "back"):
            _swap_stale(chat_id, u)
            return
        if value == "back":
            if sw["want_day"] == sw["give_day"]:
                ask_swap_want_day(chat_id, u)  # the other half of the same day: that was one tap, on the calendar
            else:
                u["step"] = "swap_want_part"
                _ask_swap_want_part(chat_id, u)
            return
        if not _dates_ok(sw["give_day"], sw["want_day"]):
            _say_then_menu(chat_id, u, T_dyn(NOTE_PASSED))
            return
        if value == "person":
            if _trade_precheck(chat_id, u, sw):
                ask_swap_who(chat_id, u)
        elif SIMPLE:
            sw.pop("who", None)
            ask_swap_ok(chat_id, u)
        else:
            _swap_solo(chat_id, u)
        return
    if kind == "swwho":
        if step != "swap_who" or not _swap_ready(sw) or value not in ("link", "cancel", "solo", "back"):
            _swap_stale(chat_id, u)
            return
        if value in ("solo", "back"):
            code = sw.get("code")
            if code:  # somebody was asked already (or has the link)
                (_trade_to_solo if value == "solo" else _trade_manage)(chat_id, u, code)
            elif not _dates_ok(sw["give_day"], sw["want_day"]):
                _say_then_menu(chat_id, u, T_dyn(NOTE_PASSED))
            else:
                u["step"] = "swap_how"
                _swap_solo(chat_id, u) if value == "solo" else ask_swap_how(chat_id, u)
            return
        if value == "link":
            code = sw.get("code")
            if code and not _trade_open((u.get("trades") or {}).get(code) or {}):
                _say_then_menu(chat_id, u, T("That swap was already answered or cancelled."))
                return
            if code and has_profile(users.get(u["trades"][code].get("to")) or {}):
                code = None  # a link for somebody else: the one who was asked is told (_trade_create), as in _who_picked
            start_trade_offer(chat_id, u, code=code)
            return
        reset_answers(u)
        send_message(chat_id, _T_come(T_dyn(_S_CANCELLED), chat_id, sw['give_day'], sw['give_part']) if SIMPLE else
                     T("❌ Swap cancelled. Your shift {shift} is unchanged.", shift=_shift_text(sw['give_day'], sw['give_part'])))
        ask_entry_choice(chat_id)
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
    menu = kb([[_trade_menu()]])
    if sub == "show":
        # 👉 Answer (menu, My absences): the Yes / No question of the volunteer who asked.
        if _busy_elsewhere(u) and not any(q[2] == code for q in _open_questions(chat_id)):
            _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))  # an old button, nothing to answer: their work is kept
            return
        reset_answers(u)
        show_trade_offer(chat_id, u, code)
        return
    if sub in ("change", "solo", "keep"):
        # The volunteer who asked: "Change this swap" and its answers.
        if not found or found[0] != chat_id:
            _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))
        elif sub == "solo" and SIMPLE and _trade_open(found[2]):
            # it takes the question back AND goes to the coordinators: never on one tap ("Change this swap" twice)
            reset_answers(u)
            u["_swap"] = dict({k: found[2][k] for k in ("give_day", "give_part", "want_day", "want_part")}, code=code)
            ask_swap_ok(chat_id, u)
        elif sub == "solo":
            _trade_to_solo(chat_id, u, code)
        elif sub == "change":
            _trade_manage(chat_id, u, code)
        elif not _trade_open(found[2]):
            send_message(chat_id, T("That swap was already answered or cancelled."), kb([[_menu_btn()]]))
        elif not has_profile(users.get(found[2].get("to")) or {}) and not _busy_elsewhere(u):
            start_trade_offer(chat_id, u, shifts=found[2], code=code)  # a link: the button that sends it again
        else:
            send_message(chat_id, T("OK, your swap is kept. Nothing was changed."), kb([[_menu_btn()]]))
        return
    if sub in ("pick", "reask"):
        # The volunteer who asked: choose the other volunteer here / send the question once more.
        if not found or found[0] != chat_id:
            _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))
            return
        t = found[2]
        if not _trade_open(t):
            send_message(chat_id, T("That swap was already answered or cancelled."), kb([[_menu_btn()]]))
            return
        b = users.get(t.get("to")) if _is_chat_id(t.get("to")) else None
        if sub == "pick":
            reset_answers(u)
            u["_swap"] = dict({k: t[k] for k in ("give_day", "give_part", "want_day", "want_part")}, code=code)
            ask_swap_who(chat_id, u)
            return
        if b is None or not has_profile(b):
            _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))
            return
        with _req_lock:
            t["to_at"] = _utcnow().isoformat(timespec="seconds")
            t["reminded"] = True  # (asking again is the reminder)
            t.pop("late", None)
        _ask_send(chat_id, u, code, t)
        return
    if sub in ("cancel", "again"):
        # The volunteer who asked: take the link back / make a new one.
        if not found or found[0] != chat_id:
            _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))
            return
        t = found[2]
        if sub == "again":
            if not _dates_ok(t.get("give_day"), t.get("want_day")):
                _say_then_menu(chat_id, u, T_dyn(NOTE_PASSED))
                return
            again = {k: t[k] for k in ("give_day", "give_part", "want_day", "want_part")}
            gone = _away_on(u, t["give_day"], t["give_part"]) or _away_on(u, t["want_day"], t["want_part"]) if SIMPLE else None
            if gone is not None:
                _say_then_menu(chat_id, u, T("⚠️ You already said you can't come: {when}.", when=_esc(_rec_when(gone))))
                return
            if not _trade_precheck(chat_id, u, again, fresh=False, skip=code):
                return
            reset_answers(u)
            u["_swap"] = again
            ask_swap_who(chat_id, u)
            return
        if t.get("status") == "agreed" and t.get("aid"):
            withdraw_swap(chat_id, u, t["aid"])
            return
        with _req_lock:
            was_open = t.get("status") == "open"
            if was_open:
                t["status"] = "cancelled"
        if not was_open:
            send_message(chat_id, T("That swap was already answered or cancelled."), kb([[_menu_btn()]]))
            return
        _trade_closed(chat_id, u, code, t)
        if u.get("step") == "swap_who":
            reset_answers(u)  # ("Didn't get it? Choose them" was open for this swap, or for a newer one)
        undo = [[(T("🔁 Ask again"), f"trade:again:{code}")]] if SIMPLE and u.get("step") in (None, "", "entry", "mine") else []
        send_message(chat_id, _T_come(T_dyn(_S_CANCELLED), chat_id, t['give_day'], t['give_part']) if SIMPLE else
                     T("❌ Swap cancelled. Your shift {shift} is unchanged.", shift=_shift_text(t['give_day'], t['give_part'])),
                     kb(undo + [[_menu_btn()]]))
        if SIMPLE:
            _tag_last(chat_id, f"sw:{code}")
        if u.get("step") == "swap_how" and _swap_ready(u.get("_swap") or {}):
            ask_swap_how(chat_id, u)
        elif u.get("step") == "swap_give_part" and (u.get("_swap") or {}).get("give_part") in _SWAP_PART:
            ask_swap_want_day(chat_id, u)
        _reshow_offer(chat_id, u, code)
        return
    if sub not in ("yes", "no", "nosure", "out") or not found or found[0] == chat_id or not found[2].get("want_day"):
        send_message(chat_id, T("That swap is no longer open."), menu)
        return
    a_chat, a, t = found
    if _then(a, t).get("side") != u.get("side") or not has_profile(u):
        send_message(chat_id, T("That swap is no longer open."), menu)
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
        send_message(chat_id, T("That swap is no longer open."), menu)
        return
    if sub == "no" and SIMPLE:
        _hold(chat_id, u, f"trade:nosure:{code}", T("OK, no swap."))
        return
    if sub in ("no", "nosure"):
        # One person's No never closes the link for anyone else.
        with _req_lock:
            said = t.setdefault("no", [])
            first_no = chat_id not in said
            if first_no:
                said.append(chat_id)
            if t.get("to") == chat_id:
                t["status"] = "said_no"  # asked directly: this was the one person, the question is over
        _ask_drop_queued(code)
        if not _busy_elsewhere(u, code):
            reset_answers(u)
        send_message(chat_id, T("OK, no swap.") if SIMPLE else T("OK, no swap. Nothing was changed."), menu)
        if SIMPLE:
            _tag_last(chat_id, f"sw:{code}")
        if first_no:
            _tell(a_chat, _L_come(_L(_S_THEY_CANT, name=_esc(_full_name(u))), a_chat, t["give_day"], t["give_part"]) if SIMPLE else
                  _L(N("❌ {name} can't swap for {shift}. Your shift is unchanged."),
                             name=html.escape(_full_name(u), quote=False), shift=_L_shift(t['give_day'], t['give_part'])),
                  _again_rows(code), key=f"trno:{code}:{chat_id}", tag=f"sw:{code}")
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
        _menu_with_note(chat_id, u, T("That absence is not cancelled."))
        return True
    if SIMPLE and old.get("partner_chat") is not None:
        with _req_lock:
            other = _swap_partner_req(old)
            gone = other is not None and other.get("status") == "cancelled"
        if gone:  # both cancelled: there is no swap left to go back to
            _menu_with_note(chat_id, u, _req_come(old, T("❌ {name} cancelled too.", name=_esc(str(old.get("partner_name") or T("the other volunteer")).split(" ")[0]))))
            return True
    reason = old.get("swap_reason") or f"SWAP: wants {old['swap']} instead."
    keep = {k: old[k] for k in ("swap_aid", "swap_owner", "partner_chat", "partner_name", "partner_shift",
                                "partner_day", "partner_part", "partner_ref", "swap_who") if k in old}
    keep["undoes"] = key
    # A second tap shows the same form again: never one more request per tap.
    again = next((r for r in reqs if r.get("kind") == "absence" and r.get("undoes") == key
                  and r.get("status") == "opened" and not r.get("rid") and r.get("part_of_day") in _PART_KEY
                  and r.get("single_day") and not (SIMPLE and _form_over(u, r["ref"]))), None)
    if again is not None:
        req, url = None, _unsent_url(u, again)
    else:
        req, url = _swap_form(chat_id, u, _fmt_date(day), part,
                              "trade" if old.get("partner_chat") is not None else "day",
                              old["swap"], reason, group=old.get("swap_group"), extra=keep, take=old.get("swap_take"), who=old)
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
    if SIMPLE:
        now = req if req is not None else again
        if SWAP_AUTO and now is not None:
            hit = _swap_appr(now)
            now["auto"] = {"s": "wait", "at": (_utcnow() - AUTO_HOLD).isoformat(timespec="seconds"), "n": 0}
            mid = _sent_id(_send_now(chat_id, T_dyn(_S_ON_AGAIN) + "\n" + T("🔴 You give up: {shift}", shift=_req_shift(old)) + "\n"
                                     + T("🟢 You take: {shift}", shift=_esc(_take_words(old.get("swap_take"), old['swap'], old)))
                                     + (_say(_L_cant_take(chat_id, hit[0], hit[1])) if hit is not None else ""),
                                     kb([[(T_dyn(SWAP_CANCEL), f"swstop:swcancel:{old.get('swap_aid')}")], [_menu_btn()]]), retry=True))
            _note_form_screen(chat_id, now, mid)
            if mid:
                hit = _swap_appr(now)
                _tag_screen(chat_id, _sw_tag(old.get("swap_aid"), hit[2] if hit else None), mid)
            return True
        mid = _sent_id(_send_now(chat_id, T("<b>Undoing your cancel:</b> this puts your swap back.") + "\n"
                                 + T("🔁 {give} → {take}", give=_req_shift(old), take=_esc(_take_words(old.get("swap_take"), old['swap'], old)))
                                 + "\n\n" + T_dyn(_FINISH_HOW), _form_markup(url), retry=True))
        if now is not None:
            _note_form_screen(chat_id, now, mid)
        return True
    send_message(chat_id, T("<b>Undoing your cancel:</b> this puts your swap back.") + " " + T_dyn(_LAST_STEP) + "\n"
                 + T("🔁 {give} → {take}", give=_req_shift(old), take=_esc(_take_words(old.get("swap_take"), old['swap'], old))),
                 _form_markup(url))
    return True


def _swap_late_candidates(by_user: dict, is_from, kind, first, last, when) -> None:
    """An approved swap keeps matching on its exact date until the day given
    up has passed (it is usually agreed well before the shift, and the menu
    offers its form all that time). Adds those
    requests to apply_phone_result's candidates; caller holds _req_lock."""
    if kind != "absence":
        return
    for chat_id, u in users.items():
        for r in u.get("requests") or []:
            created = _created(r)
            if (not r.get("swap_aid") or not is_from(u, r) or r.get("kind") != "absence" or r.get("rid")
                    or r.get("status") not in ("opened", "sent") or created is None
                    or abs(when - created) <= MATCH_WINDOW or r.get("swap_off") or last < _today()
                    or r.get("first") != first.isoformat() or r.get("last") != last.isoformat()):
                continue
            by_user.setdefault(chat_id, []).append(r)


@english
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
        if SIMPLE and all(r.get("auto") for rs in pool.values() for r in rs if r.get("swap_aid")):
            return pool  # the bot sent those forms: after 20 minutes without an answer each swap's own TO DO asks
        names = ", ".join(sorted(_esc(_full_name(_then(users[c], rs[0]))) for c, rs in pool.items() if c in users))
        for group in {r["swap_group"] for rs in pool.values() for r in rs if r.get("swap_group")}:
            _group_outbox.append((group, f"⚠️ <b>CHECK: are {names} off {_g_day(first)}?</b>\nIf not, mark it by hand." if SIMPLE else
                                         "⚠️ <b>TO DO · CHECK BY HAND</b>\n"
                                         f"{names}: forms received but could not be matched automatically."))
    return pool


# --------------------------------------------------------------------------
# Coordinators' group (round 3): ONE post per swap, edited through its life,
# plus at most one reply ("TO DO"). The first line of every post is its state.
#   🟡 SWAP · NEEDS YOUR ANSWER   [✅ Approve] [❌ Decline]
#   ✅ APPROVED by <name> · waiting for <volunteer>'s form   [↩️ Undo my tap] (10 min)
#   ❌ DECLINED by <name> · ...                                [↩️ Undo my tap] (10 min)
#   ✅ Approved by <name> · form received · ...   + reply: 📝 TO DO · ADD TO THE SCHEDULE [✅ Done, schedule updated]
#   ❌ CANCELLED by the volunteer · ... / ❌ EXPIRED · ...      (+ reply ⚠️ TO DO · UNDO ON THE SCHEDULE when needed)
# Everything is worded from the swap's saved record, so it survives a restart.
# --------------------------------------------------------------------------

UNDO_TAP_WINDOW = datetime.timedelta(minutes=10)
REMIND_AFTER = datetime.timedelta(hours=3)       # a 🟡 post nobody answered
TRADE_TODO_AFTER = datetime.timedelta(hours=24)  # two-person swap, only one form in
NUDGE_AFTER = datetime.timedelta(hours=2)        # tell the volunteer whose form is missing (once)
QUIET_FROM, QUIET_TO = 21, 7                     # local (US Eastern) hours: nothing is sent at night
try:
    SWAP_DAILY_SUMMARY_HOUR = int(os.environ.get("SWAP_DAILY_SUMMARY_HOUR", "").strip() or 8)  # -1 = off
except ValueError:
    SWAP_DAILY_SUMMARY_HOUR = 8
COORD_TICK_SECONDS = 60
TODO_LIST_MAX = 40
_PART_PLAIN = {"am": N("Morning"), "pm": N("Afternoon"), "full": N("Whole day")}
_TODO_WORDS = ("/todo", "/pending", "todo", "to do")  # (r5 group: not "open" / "pending": people write those in conversation)
_NO_BUTTONS = {"inline_keyboard": []}


def _when(text) -> "datetime.datetime | None":
    try:
        t = datetime.datetime.fromisoformat(text or "")
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def _coord_local(t: "datetime.datetime") -> "datetime.datetime":
    """A UTC time as the coordinators' local time (America/New_York)."""
    try:
        from zoneinfo import ZoneInfo

        return t.astimezone(ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001 -- no tz database in the image
        return _eastern_by_rule(t)


def _quiet_hours(now=None) -> bool:
    hour = _coord_local(now or _utcnow()).hour
    return hour >= QUIET_FROM or hour < QUIET_TO


def _send_get_id(chat_id, text, markup=None, reply_to=None):
    """send_message that returns the new message's id (None when not sent)."""
    lead = _next_lead.pop(chat_id, "")
    payload = {"chat_id": chat_id, "text": _tag(lead + text), "parse_mode": "HTML"}
    if markup:
        payload["reply_markup"] = markup
    if reply_to:
        payload["reply_to_message_id"] = reply_to
        payload["allow_sending_without_reply"] = True
    result = call("sendMessage", payload) or {}
    return ((result.get("result") or {}).get("message_id") or True) if result.get("ok") else None


def _posts(rec: dict) -> list:
    """[group id, message id] of a swap's post(s) (two when the volunteers'
    sides have their own group)."""
    posts = [p for p in rec.get("posts") or [] if isinstance(p, (list, tuple)) and len(p) == 2]
    if not posts and rec.get("group"):
        posts = [[rec["group"], rec.get("msg")]]
    return posts


def _swap_groups(u: dict, rec: dict) -> set:
    """The groups whose members may answer this swap."""
    return {g for g in [approval_chat(u), rec.get("group")] + [p[0] for p in _posts(rec)] if g is not None}


def _swap_people(a_chat, rec: dict) -> list:
    """The one or two volunteers of a swap: who they are, the shift they give
    up (day, part) and the shift they take."""
    a = users.get(a_chat) or {}
    partner = rec.get("partner")
    take = (partner["day"], partner["part"]) if partner else (rec.get("want_day"), rec.get("want_part"))
    if not partner and not (take[0] and take[1]) and rec.get("instead"):
        take = _old_take(rec.get("instead"), _parse_mdy(rec.get("give_day")))  # a record of an earlier build: only the words
    out = [{"key": "a", "chat": a_chat, "name": rec.get("name") or _full_name(a), "side": rec.get("side") or a.get("side"),
            "day": rec.get("give_day"), "part": rec.get("give_part"), "take": take, "instead": rec.get("instead", ""),
            "who": _who(_then(a, rec))}]
    if partner:
        p = users.get(partner.get("chat")) or {}
        out.append({"key": "b", "chat": partner.get("chat"), "name": partner.get("name") or _full_name(p),
                    "side": partner.get("side") or p.get("side"), "day": partner.get("day"), "part": partner.get("part"),
                    "take": (rec.get("give_day"), rec.get("give_part")), "instead": partner.get("instead", ""), "who": _who(_then(p, partner))})
    return out


def _take_text(person: dict) -> str:
    day, part = person["take"]
    return _shift_text(day, part) if day and part else _old_words(person.get("instead") or "")


def _part_plain(part) -> str:
    return T_dyn(_PART_PLAIN[part]) if part in _PART_PLAIN else str(part or "")


def _short_shift(day, part) -> str:
    return T("{day} {part}", day=_nice(day), part=_part_plain(part))


def _short_swap(give, take, instead="") -> str:
    """'Wed, Dec 30 Morning → Afternoon' / 'Wed, Dec 30 Morning → Sat, Jan 2 Afternoon'."""
    if not (take and take[0] and take[1]):
        return T("{give} → {take}", give=_short_shift(*give), take=_old_words(instead, _parse_mdy(give[0])))
    if take[0] == give[0]:
        return T("{give} → {take}", give=_short_shift(*give), take=_part_plain(take[1]))
    return T("{give} → {take}", give=_short_shift(*give), take=_short_shift(*take))


def _my_short(a_chat, rec: dict, key: str) -> str:
    """One volunteer's own view of the swap, short: what they give → what they take."""
    p = next((x for x in _swap_people(a_chat, rec) if x["key"] == key), None)
    return _esc(_short_swap((p["day"], p["part"]), p["take"], p["instead"])) if p else ""


@english
def _swap_tail(a_chat, rec: dict) -> str:
    """'Jalpa Jhala · Wed, Dec 30 Morning → Afternoon' (two people: A ↔ B)."""
    people = _swap_people(a_chat, rec)
    if len(people) == 1:
        p = people[0]
        return _esc(f"{p['name']} · {_short_swap((p['day'], p['part']), p['take'], p['instead'])}")
    a, b = people
    return _esc(f"{a['name']} ↔ {b['name']} · {_short_shift(a['day'], a['part'])} ↔ {_short_shift(b['day'], b['part'])}")


@english
def _person_head(p: dict) -> str:
    side = SIDE_SHORT.get(p.get("side"), "")
    return f"👤 {_esc(p['name'])}" + (f" · {side}" if side else "")


@english
def _post_body(a_chat, rec: dict) -> str:
    people = _swap_people(a_chat, rec)
    lines = ["They are swapping with each other."] if len(people) > 1 else []
    for p in people:
        lines += [_person_head(p), f"🔴 Out: {_shift_text(p['day'], p['part'])}", f"🟢 In:  {_esc(_take_text(p))}"]
    return "\n".join(lines)


# ---- v4.4 (SIMPLE): what a coordinator reads ---------------------------------------
# Owner, Dec 26: "is that signaling the automation has done it or do I need to do it?" So the first line of every post says
# what THEY do ("ADD BY HAND: ...") or "Nothing to do"; what the bot did by itself is not mentioned.
# A TO DO is a list of tasks [kind, "a" | "b", shift text(, "wait")]. rec["todo"]: worked out from the forms that came in
# (_todo_tasks). rec["undo"]: kept in rec["undo"]["do"]. rec["added"]: the ones a coordinator said they put on the new day
# ("I added them"); taken off again by "I removed them" and by "Undo my tap". "wait": that month is not loaded yet.
_G_YEAR_DAYS = 60
_G_DATE_RE = re.compile(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{1,2}), (20\d\d)\b")
_G_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_G_TASKS = {"add": ("📝", "ADD BY HAND", " → "), "mark": ("📝", "MARK OFF BY HAND", ", "), "check": ("⚠️", "", ""),
            "remove": ("⚠️", "REMOVE BY HAND", " from "), "back": ("⚠️", "PUT BACK BY HAND", " → "), "still": ("⚠️", "", ""),
            "dont": ("❌", "DON'T ADD", " → "), "had": ("⚠️", "", ""), "none": ("⚠️", "", "")}
_G_TAKE = ("add", "remove", "dont", "had")   # (about the new day; the others are about the day they gave up)
_G_SHOW_MAX = 40
_G_LABEL_MAX = 40


@english
def _g_day(day) -> str:
    """'Sat, Jan 2'. The year only when it is another year AND more than 60 days away."""
    d = _parse_mdy(day) if isinstance(day, str) else day
    if not isinstance(d, datetime.date):
        return str(day or "")
    return i18n.fmt_day(d, year=d.year != _today().year and abs((d - _today()).days) > _G_YEAR_DAYS)


@english
def _g_shift(day, part) -> str:
    return f"{_g_day(day)} {_part_plain(part)}".strip()


@english
def _g_words(text) -> str:
    """A shift that is stored as words ('Sat, Jan 2, 2027 · Afternoon (PM)') the way the group reads it."""
    def day(m):
        try:
            return _g_day(datetime.date(int(m.group(3)), _G_MONTHS.index(m.group(1)) + 1, int(m.group(2))))
        except ValueError:
            return m.group(0)
    text = _G_DATE_RE.sub(day, str(text or "")).replace(" (AM)", "").replace(" (PM)", "")
    return text.replace(" · From ", " from ").replace(" · ", " ")


def _g_new(p: dict) -> str:
    """The shift this volunteer takes."""
    day, part = p["take"]
    return _g_shift(day, part) if day and part else _g_words(_take_text(p))


@english
def _g_side(name, side) -> str:
    """'Himanee Patel (Bheno)': the side says which sheet."""
    side = SIDE_SHORT.get(side, "")
    return f"{name} ({side})" if side else str(name)


@english
def _g_tail(a_chat, rec: dict) -> str:
    people = _swap_people(a_chat, rec)
    return _esc(f"{' ↔ '.join(str(p['name']) for p in people)}, {_g_day(people[0]['day'])}")


@english
def _g_task_lines(tasks: list, people: list, more=lambda mine: []) -> list:
    """more(tasks of one kind): lines that go under them."""
    who = {p["key"]: p for p in people}
    out, first = [], ""
    for kind, (mark, head, glue) in _G_TASKS.items():
        mine = [t for t in tasks if t[0] == kind and t[1] in who]
        if not mine:
            continue
        first = first or mark
        said = [(_esc(_g_side(who[t[1]]["name"], who[t[1]].get("side"))), _esc(t[2])) for t in mine]
        if kind == "check":
            out += [f"<b>CHECK: is {n} off {x}?</b>\nIf not, mark it by hand." for n, x in said]
        elif kind == "still":
            out += [f"<b>CHECK: is {n} back on {x}?</b>\nIf not, put them back." for n, x in said]
        elif kind == "had":  # the schedule said so: they swapped into a shift that is theirs anyway
            out += [f"<b>CHECK: {n} already had {x}</b>" for n, x in said] + ["So nobody extra comes. Not OK? Ask them to cancel the swap."]
        elif kind == "none":  # they gave up a shift they are not on: there is no row to mark off, but it may be the wrong day
            out += [f"<b>CHECK: {n} is not on the schedule {x}</b>" for n, x in said] + ["Did they mean another day? Please ask them."]
        elif len(said) == 1:
            out.append(f"<b>{head}: {said[0][0]}{glue}{said[0][1]}</b>")
        else:
            out += [f"<b>{head}</b>"] + [f"{n}{glue}{x}" for n, x in said]
        if kind == "dont":
            out.append("Cancelled. Already added? Please remove.")
        if any("wait" in t[3:] for t in mine):
            out.append("(When that month's schedule is ready.)")
        out += more(mine)
    return [f"{first} {out[0]}"] + out[1:] if out else []


def _g_button(tasks: list) -> str:
    kinds, both = {t[0] for t in tasks}, len(tasks) > 1
    if kinds == {"add"}:
        return "✅ I added both" if both else "✅ I added them"
    if kinds == {"remove"}:
        return "✅ I removed both" if both else "✅ I removed them"
    if kinds == {"mark"}:
        return "✅ I marked both off" if both else "✅ I marked them off"
    if kinds == {"check"}:
        return "✅ Yes, both are off" if both else "✅ Yes, they are off"
    if kinds == {"still"}:
        return "✅ Yes, both are back on" if both else "✅ Yes, they are back on"
    if kinds == {"none"}:
        return "✅ I asked them"
    return "✅ OK" if kinds <= {"dont", "had"} else "✅ Done"


@english
def _g_done_text(a_chat, rec: dict, cur: dict) -> str:
    """A TO DO that was marked done: who did what, and that nothing is left."""
    by, did = _esc(cur.get("by") or "A coordinator"), cur.get("did")
    people = {p["key"]: p for p in _swap_people(a_chat, rec)}
    did = [t for t in did if t[1] in people] if isinstance(did, list) else None
    if did == [] or did and {t[0] for t in did} == {"dont"}:
        return f"✅ Nothing to do · {_g_tail(a_chat, rec)}"
    kinds = {t[0] for t in did or []}
    if kinds in ({"add"}, {"remove"}):
        verb = "added" if kinds == {"add"} else "removed"
        if len(did) == 1:
            return (f"✅ <b>{by} {verb} {_esc(people[did[0][1]]['name'])}{_G_TASKS[did[0][0]][2]}{_esc(did[0][2])}</b> · Nothing to do")
        return f"✅ <b>{by} {verb} both</b> · Nothing to do · {_g_tail(a_chat, rec)}"
    return f"✅ <b>Done by {by}</b> · Nothing to do · {_g_tail(a_chat, rec)}"


def _added(rec: dict, maybe: bool = False) -> list:
    """The volunteers ("a" / "b") who were put on their new day by hand. maybe=True, for "who has to come off again": a swap
    from before this was kept counts as added when its TO DO was done or it ever had an UNDO."""
    if isinstance(rec.get("added"), list):
        return list(rec["added"])
    todo, undo = rec.get("todo") or {}, rec.get("undo") or {}
    both = ["a", "b"] if rec.get("partner") else ["a"]
    if todo.get("state") == "open":
        return both if maybe and undo else list(rec.get("had") or [])
    if undo.get("state") in ("open", "void"):
        return both
    if todo.get("state") == "done" and not (undo.get("state") == "done" and str(undo.get("done_at") or "") >= str(todo.get("done_at") or "")):
        return both
    return both if maybe and undo else []


def _day_over(p: dict, kind: str) -> bool:
    """The day of this task is over: nobody can do anything about it any more."""
    day = _parse_mdy((p["take"][0] if kind in _G_TAKE else p["day"]) or "")
    return day is not None and day < _today()


def _todo_tasks(a_chat, rec: dict) -> list:
    """What is left to do for an approved swap, from the forms that came in."""
    people = {p["key"]: p for p in _swap_people(a_chat, rec)}
    return [t for t in _todo_all(a_chat, rec) if not _day_over(people[t[1]], t[0])]


def _todo_all(a_chat, rec: dict) -> list:
    """The same, with the days that are over."""
    forms, added, out = rec.get("forms") or {}, _added(rec), []
    for p in _swap_people(a_chat, rec):
        f = forms.get(p["key"])
        if f is None:
            continue
        off = _off_halves(p) if NO_FORM else set()
        if p["key"] not in added and not _adding(rec, p["key"]):
            left = _take_halves(p) - off
            half = len(left) == 1 and p["take"][1] == "full"  # (they can't come for the other half of that day)
            out.append(["add", p["key"], _g_shift(p["take"][0], min(left)[1]) if half else _g_new(p)])
        if _job(rec, p["key"]).get("had") and not _job(rec, p["key"]).get("seen"):
            out.append(["had", p["key"], ("all or part of " if p["take"][1] == "full" else "") + _g_new(p)])
        kind = {"NeedsReview": "mark", "Late": "mark", "NoAnswer": "check", "Check": "check"}.get(f.get("s"))
        if f.get("s") == "Pending" and _parse_mdy(p["day"]) and (_parse_mdy(p["day"]) - _today()).days <= PENDING_NEAR_DAYS:
            kind = "mark"  # that month is not loaded yet, and the shift is less than a week away
        if kind == "mark" and NO_FORM and _take_halves({"take": (p["day"], p["part"])}) <= _off_halves(p, rec):
            kind = None  # another absence of theirs has marked it off already
        if kind == "mark" and f.get("none"):
            kind = None if f.get("seen") else "none"
        if kind and not f.get("ok"):
            out.append([kind, p["key"], _g_words(f.get("shift")) or _g_shift(p["day"], p["part"])])
    return out


def _slot_tasks(a_chat, rec: dict, slot: str) -> list:
    if slot == "todo":
        return _todo_tasks(a_chat, rec)
    people = {p["key"]: p for p in _swap_people(a_chat, rec)}
    return [t for t in (rec.get("undo") or {}).get("do") or [] if t[1] not in people or not _day_over(people[t[1]], t[0])]


def _slot_empty(a_chat, rec: dict, slot: str) -> bool:
    """Nothing (left) for a person in this TO DO. (An older build's UNDO has only words: that one stays.)"""
    return not _slot_tasks(a_chat, rec, slot) and (slot == "todo" or isinstance((rec.get("undo") or {}).get("do"), list))


def _only_dont(rec: dict) -> bool:
    """The UNDO only says "don't add": nothing that anybody has to answer (never in a list, never reminded)."""
    do = (rec.get("undo") or {}).get("do")
    return bool(do) and all(t[0] == "dont" for t in do)


def _task_days(a_chat, rec: dict, tasks: list) -> list:
    who = {p["key"]: p for p in _swap_people(a_chat, rec)}
    days = [_parse_mdy(who[t[1]]["take"][0] if t[0] in _G_TAKE else who[t[1]]["day"]) for t in tasks
            if t[1] in who and (who[t[1]]["take"][0] or t[0] not in _G_TAKE)]
    return [x for x in days if x is not None]


def _slot_listed(a_chat, rec: dict, slot: str, kind: str) -> bool:
    """Is this open TO DO in the list? kind: "todo" (asked for: all), "daily", "reminder" / "urgent"."""
    if not SIMPLE:
        return True
    if slot == "undo" and _only_dont(rec):
        return False
    tasks = _slot_tasks(a_chat, rec, slot)
    left = [(x - _today()).days for x in _task_days(a_chat, rec, tasks)]
    if left and max(left) < 0 or _slot_empty(a_chat, rec, slot):
        return False  # those days are over
    if kind in ("reminder", "urgent"):
        return slot == "todo" and any(0 <= n <= 1 for n in left) and not {t[0] for t in tasks} <= {"had", "none"}  # (a question: not asked twice a day)
    if kind == "daily":
        if slot == "undo":
            return not (tasks and left and all("wait" in t[3:] or t[0] == "dont" for t in tasks) and min(left) > PENDING_NEAR_DAYS)
        if any((f or {}).get("s") == "Pending" for f in (rec.get("forms") or {}).values()):
            # That month is not loaded yet: nobody can do it now. A week before the first of its days it is listed.
            days = [_parse_mdy(x) for p in _swap_people(a_chat, rec) for x in (p["day"], p["take"][0]) if x]
            days = [(x - _today()).days for x in days if x is not None]
            return not days or min([n for n in days if n >= 0] or [0]) <= PENDING_NEAR_DAYS
    return True


@english
def _slot_label(a_chat, rec: dict, part: str) -> str:
    """The button of a list: '🟡 Approve? Himanee Patel · Wed, Dec 30' / '📝 Add Bina Shah · Sat, Jan 2'."""
    people = {p["key"]: p for p in _swap_people(a_chat, rec)}
    names = lambda keys: (str(people[keys[0]]["name"]) if len(keys) == 1 else  # noqa: E731
                          " ↔ ".join(str(people[k]["name"]).split(" ")[0] for k in keys))
    if part == "post":
        return _g_label(f"🟡 Approve? {{}} · {_g_day(_swap_first_day(rec) or people['a']['day'])}", names(list(people)))
    tasks = [t for t in _slot_tasks(a_chat, rec, part) if t[1] in people]
    if not tasks:
        return f"⚠️ Undo {names(list(people))} · {_g_day(people['a']['day'])}"
    at = lambda t: (_task_days(a_chat, rec, [t]) or [datetime.date.max])[0]  # noqa: E731
    kind = min(tasks, key=lambda t: (at(t), list(_G_TASKS).index(t[0])))[0]  # (what comes first)
    keys = [t[1] for t in tasks if t[0] == kind]
    days = _task_days(a_chat, rec, [t for t in tasks if t[0] == kind])
    word = {"add": "Add", "mark": "Mark off", "check": "Check", "remove": "Remove", "back": "Put back", "still": "Check", "dont": "Don't add", "had": "Check", "none": "Check"}[kind]
    return _g_label(f"{_G_TASKS[kind][0]} {word} {{}}" + (f" · {_g_day(min(days))}" if days else ""), names(keys))


def _g_label(words: str, name: str) -> str:
    """A button of the list. A phone cuts a long one off at the end, where the day is: then the last name is one letter."""
    first, _, last = str(name).rpartition(" ")
    long = len(words) - 2 + len(name) > _G_LABEL_MAX and first and "↔" not in name
    return words.replace("{}", f"{first.split(' ')[0]} {last[:1]}." if long else str(name))


def _taken_again(aid, p: dict) -> bool:
    with _req_lock:
        return any(x != aid and rec.get("status") == "approved" and not rec.get("back") and any(q["chat"] == p["chat"] and tuple(q["take"]) == tuple(p["take"]) for q in _swap_people(owner, rec))
                   for owner, u in users.items() if isinstance(u, dict) for x, rec in (u.get("approvals") or {}).items())


def _own_back(appr: dict, key: str, me: dict, prior, status: str, form_shift: str = "", none: bool = False) -> list:
    """They cancelled: is there anything to put right about their OWN shift? status: how the cancel came back."""
    prior = prior or {}
    was, by_hand = prior.get("s"), bool(prior.get("ok"))
    shift = _g_words(prior.get("shift") or form_shift) or _g_shift(me["day"], me["part"])
    if status == "Applied" or (was == "NeedsReview" or none) and not by_hand:
        return []  # it is back on, or it never went off (none: they are not on the schedule that day)
    if status == "Pending":
        return [["still", key, shift, "wait"]]
    if status == "Check" or not by_hand and was in (None, "NoAnswer", "Pending", "Late"):
        return [["still", key, shift]]
    return [["back", key, shift]]


def _late_tasks(me: dict, status: str, form_shift: str = "") -> list:
    """The form of a swap that is off came back: their own shift may be marked off by it."""
    shift = _g_words(form_shift) or _g_shift(me["day"], me["part"])
    if status in ("Applied", "Check"):
        return [["back", me["key"], shift]]
    if status == "Pending":
        return [["back", me["key"], shift, "wait"]]
    return [["still", me["key"], shift]] if status == "NoAnswer" else []


def _swap_call_off(owner, aid, appr: dict, own: list, key: str = "") -> None:
    """An approved swap is off. Whoever was added has to come off the new day; whoever they were asked to add must not be
    added; nobody was asked: no post at all. own: _own_back. Caller holds _req_lock."""
    todo, undo = appr.get("todo") or {}, appr.get("undo") or {}
    was_open = todo.get("state") == "open"
    asked = {t[1] for t in _todo_tasks(owner, appr) if t[0] == "add"} if was_open and (todo.get("out") or todo.get("posts")) else set()
    added = _added(appr, True)
    added = added + [p["key"] for p in _swap_people(owner, appr) if p["key"] not in added and _job(appr, p["key"]).get("maybe")]  # (no answer: they may stand there)
    for p in _swap_people(owner, appr):
        if p["key"] in added and (_stays(aid, p) or _job(appr, p["key"]).get("own")):  # (another swap of theirs brings them there, or it is their own shift: nobody takes them off)
            added = [k for k in added if k != p["key"]]
            (appr.get("jobs") or {}).pop(p["key"], None)
    do = [["remove" if p["key"] in added else "dont", p["key"], _g_new(p)] for p in _swap_people(owner, appr) if p["key"] in added or p["key"] in asked]
    appr["added"] = added
    if NO_FORM:  # (another approved swap of theirs is into the same shift: they still come)
        do = [t for t in do if not _taken_again(aid, next(p for p in _swap_people(owner, appr) if p["key"] == t[1]))]
    do = _add_stop(appr, do)
    if NO_FORM and key and was_open:  # the other one was asked "Can you come?": whether they are off is still to be looked at
        do += [["check", p["key"], _g_shift(p["day"], p["part"])] for p in _swap_people(owner, appr) if p["key"] != key
               and (appr.get("forms") or {}).get(p["key"], {}).get("s") == "NoAnswer" and not appr["forms"][p["key"]].get("ok")]
    if was_open:
        todo["state"] = "void"
        for g, m in todo.get("posts") or []:
            _group_outbox.append((g, "", None, {"aid": aid, "slot": "todo", "edit": m, **({"del": True} if asked else {})}))
    if undo.get("state") == "open" and isinstance(undo.get("do"), list) and key:
        undo["do"] = [t for t in undo["do"] if not (t[1] == key and t[0] in ("back", "still"))]  # this cancel's own result counts now
        if not undo["do"] and not do and not own:
            undo["state"] = "void"
            for g, m in undo.get("posts") or []:
                _group_outbox.append((g, "", None, {"aid": aid, "slot": "undo", "edit": m}))
    if do or own:
        _slot_open(owner, aid, appr, "undo", do=do + own)


def _still_off(a_chat, aid, rec: dict) -> list:
    """One of two cancelled: the other one is still marked off (the bot asked them whether they can come)."""
    undo = rec.get("undo") or {}
    asked = {t[1] for t in undo.get({"open": "do", "done": "did"}.get(undo.get("state")) or "") or [] if t[0] in ("back", "still")}
    out = []
    for p in _swap_people(a_chat, rec):
        if p["key"] in asked:
            continue  # "PUT BACK BY HAND" says it, or a coordinator did it
        ref = rec.get("ref") if p["key"] == "a" else (rec.get("partner") or {}).get("ref")
        req = next((r for r in (users.get(p["chat"]) or {}).get("requests") or [] if ref and r.get("ref") == ref), None)
        if req is not None and rec.get("back") != p["name"] and _cancel_of(req) is None and _on_schedule(req) == "yes" and not _day_over(p, "mark"):
            out.append(f"{_esc(p['name'])} is still off {_esc(_g_shift(p['day'], p['part']))}.")
    return out


@english
def _g_post_render(a_chat, aid, rec: dict):
    """_post_render, v4.4."""
    status, people, tail = rec.get("status"), _swap_people(a_chat, rec), _g_tail(a_chat, rec)
    by = _esc(rec.get("by_first") or rec.get("by") or "a coordinator")
    undo = kb([[("↩️ Undo my tap", f"appr:undo:{aid}")]]) if _undo_open(rec) else _NO_BUTTONS
    each = [f"{_esc(p['name'])}: {_esc(_g_shift(p['day'], p['part']))} → {_esc(_g_new(p))}" for p in people]
    if status == "pending":
        body = each if len(people) > 1 else [f"🔴 Off: {_esc(_g_shift(people[0]['day'], people[0]['part']))}", f"🟢 Comes: {_esc(_g_new(people[0]))}"]
        day = _swap_first_day(rec)
        left = (day - _today()).days if day else None
        soon = ["⚠️ That is TODAY."] if left == 0 else ["⚠️ That is TOMORROW."] if left == 1 else []
        return "\n".join([f"{'⏰' if rec.get('rung') else '🟡'} <b>APPROVE? {' ↔ '.join(_esc(p['name']) for p in people)}</b>"] + body + soon), kb(
            [[("✅ Approve", f"appr:yes:{aid}")], [("❌ Decline", f"appr:no:{aid}")]])
    if status == "approved" and not rec.get("back"):
        forms = rec.get("forms") or {}
        if people and all(_job(rec, p["key"]).get("op") == "add" and _job(rec, p["key"])["s"] == "ok" for p in people) and (rec.get("todo") or {}).get("state") != "open" \
                and not any((f or {}).get("s") == "Pending" for f in forms.values()):  # (saved, and that month is not there yet)
            return "\n".join([f"✅ <b>Approved by {by} · Schedule updated</b> · Nothing to do"] + each), _NO_BUTTONS
        if all(p["key"] in forms for p in people) or (rec.get("todo") or {}).get("state") in ("open", "done"):
            return f"✅ Approved by {by} · {tail} · Nothing to do here", _NO_BUTTONS
        handed = rec.get("auto") and any((r.get("auto") or {}).get("s") == "handed" for p in people for r in (users.get(p["chat"]) or {}).get("requests") or []
                                         if r.get("swap_aid") == aid and not r.get("swap_off"))
        return "\n".join([f"✅ <b>Approved by {by}. {'Send the form below.' if handed else 'Nothing to do.' if ADD_AUTO else 'Nothing to do yet.'}</b>"] + each), undo
    if status == "declined":
        return f"❌ <b>Declined by {by}</b> · Nothing to do · {tail}", undo
    if status in ("approved", "withdrawn", "cancelled"):
        who = _esc(rec.get("back") or rec.get("withdrawn_by") or rec.get("cancelled_by") or people[0]["name"])
        left = (rec.get("undo") or {}).get("state") == "open"
        return "\n".join([f"❌ <b>{who} cancelled</b> · Nothing to do{' here' if left else ''} · {_esc(_g_day(people[0]['day']))}"]
                         + _still_off(a_chat, aid, rec)), _NO_BUTTONS
    if status == "expired":
        return f"❌ <b>Too late{'' if rec.get('by') else ', nobody answered'}</b> · Nothing to do · {tail}", _NO_BUTTONS
    return f"❌ <b>Closed</b> · Nothing to do · {tail}", _NO_BUTTONS


@english
def _g_slot_render(a_chat, aid, rec: dict, slot: str):
    """_slot_render, v4.4."""
    cur = rec.get(slot) or {}
    if cur.get("state") == "done":
        return _g_done_text(a_chat, rec, cur), _done_undo(cur, f"appr:{'redo' if slot == 'todo' else 'reput'}:{aid}")
    if cur.get("state") == "void":
        return f"✅ Nothing to do · {'that day is over' if cur.get('why') == 'over' else 'cancelled' if slot == 'todo' else 'the swap is on again' if not rec.get('back') and rec.get('status') == 'approved' else 'all is put right'} · {_g_tail(a_chat, rec)}", _NO_BUTTONS
    people, tasks, data = _swap_people(a_chat, rec), _slot_tasks(a_chat, rec, slot), f"appr:{'done' if slot == 'todo' else 'put'}:{aid}"
    if slot == "undo" and not isinstance(cur.get("do"), list):  # opened by an earlier build: its own lines
        return "⚠️ <b>REMOVE BY HAND, if you added them</b>\n" + "\n".join(cur.get("lines") or []), kb([[("✅ Done", data)]])
    lines = _g_task_lines(tasks, people, lambda mine: _g_why(rec, mine))
    if not lines:  # (its days are over)
        return f"✅ Nothing to do · {_g_tail(a_chat, rec)}", _NO_BUTTONS
    if slot == "todo":
        for p in people:
            f = (rec.get("forms") or {}).get(p["key"]) or {}
            if f.get("shift"):
                lines.append(_esc(f"⚠️ {p['name']}'s form says {_g_words(f['shift'])}, not {_g_words(f.get('approved')) or _g_shift(p['day'], p['part'])}. Please check."))
    if cur.get("rung"):
        lines[0] = "⏰ " + lines[0].split(" ", 1)[1]
    return "\n".join(lines), _NO_BUTTONS if slot == "undo" and _only_dont(rec) else kb([[(_g_button(tasks), data)]])


def _g_why(rec: dict, tasks: list) -> list:
    """Why a person has to do it: the words of the flow, or that it never answered. tasks: of one kind."""
    if tasks[0][0] == "remove":
        by_hand = any(_job(rec, t[1]).get("op") != "drop" for t in tasks)  # (else the bot had added them: it is not their own shift)
        return ["Swap cancelled." + (" Their own shift anyway? Then leave them on." if by_hand else "")]
    out = []
    for t in tasks:
        why = (_job(rec, t[1]) if t[0] == "add" else (rec.get("forms") or {}).get(t[1]) or {} if t[0] in ("mark", "check") else {}).get("why")
        if why and why not in out:
            out.append(why)
    return [_esc(w) for w in out]


@english
def _g_item(u: dict, rec: dict, what: str) -> dict:
    """The words of a TO DO about one volunteer's form. what: "check" (did it get there?), "mark" (do it by hand), "send"."""
    u = _then(u, rec)  # (the name and side on the form: that is what they look for on the schedule)
    first, last = _rec_dates(rec)
    if first and what != "send" and first < _today() <= last:
        first = _today()  # (only the days that are left)
        rec = dict(rec, first=first.isoformat())
    name, when = _full_name(u), _g_words(_rec_when(rec))
    who, back = _g_side(name, u.get("side")), _fc_kind(rec) == "back_in"
    say = lambda x: _g_label(x + (f" · {_g_day(first)}" if first and first >= _today() else ""), name)  # noqa: E731
    out = {"who": f"{name}, {when}", "lines": [], "day": first.isoformat() if first else "", "half": _part_plain(_part_of(rec)) if first == last and _part_of(rec) != "full" else ""}
    if what == "send":
        out.update(title=f"📝 SEND THIS FORM for {who}", lines=["The bot could not send it. Open it, press Submit, come back."], done="✅ I sent it", short=say("📝 Send form: {}"))
    elif what == "check":
        out.update(title=f"⚠️ CHECK: is {who} {'back on' if back else 'off'} {when}?", lines=["If not, put them back." if back else "If not, mark it by hand."],
                   done=f"✅ Yes, they are {'back on' if back else 'off'}", short=say("⚠️ Check {}"))
    elif back:
        out.update(title=f"⚠️ PUT BACK BY HAND: {who} → {when}", done="✅ I put them back", short=say("⚠️ Put back {}"))
    else:
        out.update(title=f"📝 MARK OFF BY HAND: {who}, {when}", done="✅ I marked them off", short=say("📝 Mark off {}"))
    return out


def _undo_open(rec: dict) -> bool:
    """The coordinator who tapped may still take the tap back."""
    at = _when(rec.get("at"))
    return (rec.get("status") in ("approved", "declined") and not rec.get("forms") and not rec.get("back") and not rec.get("auto_sent")
            and at is not None and _utcnow() - at <= UNDO_TAP_WINDOW)


@english
def _post_render(a_chat, aid, rec: dict):
    """(text, buttons) of a swap's post in the coordinators' group, from its
    saved state alone."""
    if SIMPLE:
        return _g_post_render(a_chat, aid, rec)
    status = rec.get("status")
    tail = _swap_tail(a_chat, rec)
    by = _esc(rec.get("by_first") or rec.get("by") or "a coordinator")
    people = _swap_people(a_chat, rec)
    undo = kb([[("↩️ Undo my tap", f"appr:undo:{aid}")]]) if _undo_open(rec) else _NO_BUTTONS
    if status == "pending":
        return (f"🟡 <b>SWAP · NEEDS YOUR ANSWER</b>\n{_post_body(a_chat, rec)}",
                kb([[("✅ Approve", f"appr:yes:{aid}")], [("❌ Decline", f"appr:no:{aid}")]] if SIMPLE else
                   [[("✅ Approve", f"appr:yes:{aid}"), ("❌ Decline", f"appr:no:{aid}")]]))
    if status == "approved":
        if rec.get("back"):
            who = _esc(rec["back"]) if len(people) > 1 else "the volunteer"
            return f"❌ <b>CANCELLED by {who}</b> · {tail}", _NO_BUTTONS
        forms = rec.get("forms") or {}
        missing = [_esc(str(p["name"]).split(" ")[0]) for p in people if p["key"] not in forms]
        if not missing:
            if any((f or {}).get("s") == "NoAnswer" for f in forms.values()):
                return f"✅ Approved by {by} · please check it by hand · {tail}", _NO_BUTTONS
            return f"✅ Approved by {by} · form{'s' if len(people) > 1 else ''} received · {tail}", _NO_BUTTONS
        if (rec.get("todo") or {}).get("state") in ("open", "done"):
            return f"✅ Approved by {by} · {missing[0]}'s form is missing · {tail}", _NO_BUTTONS
        wait = " and ".join(f"{m}'s" for m in missing) + (" forms" if len(missing) > 1 else " form")
        if rec.get("auto") and any(((r.get("auto") or {}).get("s") == "handed") for p in people for r in (users.get(p["chat"]) or {}).get("requests") or []
                                   if r.get("swap_aid") == aid and not r.get("swap_off")):
            return f"✅ <b>APPROVED by {by}</b> · please send the form below\n{_post_body(a_chat, rec)}", undo
        if rec.get("auto"):
            return f"✅ <b>APPROVED by {by}</b> · updating the schedule\n{_post_body(a_chat, rec)}", undo
        return f"✅ <b>APPROVED by {by}</b> · waiting for {wait}\n{_post_body(a_chat, rec)}", undo
    if status == "declined":
        return f"❌ <b>DECLINED by {by}</b> · {tail}", undo
    if status in ("withdrawn", "cancelled"):
        who = _esc(rec.get("withdrawn_by") or rec.get("cancelled_by") or "") if len(people) > 1 else ""
        return f"❌ <b>CANCELLED by {who or 'the volunteer'}</b> · {tail}", _NO_BUTTONS
    if status == "expired":
        why = "approved, but no form was received" if rec.get("by") else "nobody answered in time"
        return f"❌ <b>EXPIRED</b> · {why} · {tail}", _NO_BUTTONS
    return f"❌ <b>CLOSED</b> · {tail}", _NO_BUTTONS


def _refresh_post(a_chat, aid, rec: dict, also=None, queued: bool = False):
    """Edit the swap's post(s) to what its state says now. also = (group,
    message id) of the post that was tapped, in case it is not on record.
    r5 group: an edit Telegram had no time for (429, 5xx, no answer) is made
    again later from the queue, so a post never keeps saying NEEDS YOUR
    ANSWER after it was answered. Returns that refusal (None: nothing to redo)."""
    with _req_lock:
        text, markup = _post_render(a_chat, aid, rec)
        targets = [tuple(p) for p in _posts(rec)]
    if also and also[1] and tuple(also) not in targets:
        targets.append(tuple(also))
    failed = None
    for group, msg_id in targets:
        if group and msg_id:
            result = _gcall("editMessageText", {"chat_id": group, "message_id": msg_id, "parse_mode": "HTML",
                                                "text": _tag(text), "reply_markup": markup})
            if _edit_retry(result):
                failed = result
    if failed is not None and not queued:
        _queue_refresh(aid, failed)
    return failed


def _refresh_by_aid(aid, queued: bool = False):
    with _req_lock:
        owner = _appr_index.get(aid)
        rec = ((users.get(owner) or {}).get("approvals") or {}).get(aid or "")
    if rec:
        return _refresh_post(owner, aid, rec, queued=queued)
    return None


def _swap_in_use(rec: dict) -> bool:
    """A swap that still has something open: waiting for an answer, a form or
    a coordinator's Done."""
    if rec.get("status") == "pending":
        return True
    if any((rec.get(slot) or {}).get("state") == "open" and not (SIMPLE and slot == "undo" and _only_dont(rec)) for slot in ("todo", "undo")):
        return True
    return rec.get("status") == "approved" and not rec.get("back") and (rec.get("todo") or {}).get("state") != "done"


def _swap_appr(req: dict):
    """(owner chat, approval id, approval record, 'a' | 'b') of the swap a
    volunteer's request record belongs to, else None. Caller holds _req_lock."""
    owner, aid = req.get("swap_owner"), req.get("swap_aid")
    appr = ((users.get(owner) or {}).get("approvals") or {}).get(aid or "")
    if not appr:
        return None
    key = "a" if _ref_index.get(req.get("ref")) == owner else "b"
    if key == "b" and not appr.get("partner"):
        return None
    return owner, aid, appr, key


@english
def _marked_line(status: str, shift: str) -> str:
    if status == "Applied":
        return f"🟢 Already done automatically: {shift} is marked off."
    if status == "Pending":
        return f"🟡 {shift} will be marked off automatically when that month's schedule is loaded."
    if status == "Late":
        return f"👉 By hand: please mark off {shift}. It was saved, but that month's schedule has not taken it yet."
    if status == "NoAnswer":
        return f"⚠️ {shift}: the schedule did not answer. Please check it, and mark it by hand if it is not marked off."
    if status == "Check":
        return f"⚠️ {shift} was marked off automatically, but please check it: right person, every day."
    return f"⚠️ {shift} was NOT marked off. Please mark it by hand."


@english
def _todo_text(a_chat, rec: dict) -> str:
    people = _swap_people(a_chat, rec)
    forms = rec.get("forms") or {}
    lines = ["📝 <b>TO DO · ADD TO THE SCHEDULE</b>"]
    if len(people) > 1:
        lines.append("They swapped with each other.")
    for p in people:
        f = forms.get(p["key"])
        lines.append(_person_head(p))
        approved = _shift_text(p["day"], p["part"])
        if p["key"] in (rec.get("had") or []) and f is not None:
            lines.append(f"✅ Already done: {_esc(_take_text(p))}")
            continue
        if f is None:
            lines.append(f"⚠️ No form received yet: still on {approved}. Do not add yet.")  # (r5: what the bot knows, not what they did)
            continue
        shift = _esc(f.get("shift") or approved)
        lines += [f"👉 By hand: please add {_esc(_take_text(p))}", _marked_line(f.get("s"), shift)]
        if f.get("shift"):
            lines.append(f"⚠️ The form says {shift}; the approved swap was {_esc(f.get('approved') or approved)}.")
    return "\n".join(lines)


@english
def _slot_render(a_chat, aid, rec: dict, slot: str):
    """(text, buttons) of a swap's TO DO reply: 'todo' = add to the schedule,
    'undo' = put the schedule back."""
    if SIMPLE:
        return _g_slot_render(a_chat, aid, rec, slot)
    cur = rec.get(slot) or {}
    state, tail = cur.get("state"), _swap_tail(a_chat, rec)
    by = _esc(cur.get("by") or "a coordinator")
    if slot == "todo":
        if state == "done":
            return f"✅ <b>DONE by {by}</b> · added to the schedule, nothing left to do · {tail}", _done_undo(cur, f"appr:redo:{aid}")
        if state == "void":
            return f"❌ No longer needed: the swap was cancelled · {tail}", _NO_BUTTONS
        return _todo_text(a_chat, rec), kb([[("✅ Done, schedule updated", f"appr:done:{aid}")]])
    if state == "done":
        return f"✅ <b>DONE by {by}</b> · swap undone, nothing left to do · {tail}", _done_undo(cur, f"appr:reput:{aid}")
    if state == "void":
        return f"❌ No longer needed: the swap is on again · {tail}", _NO_BUTTONS
    return ("⚠️ <b>TO DO · UNDO ON THE SCHEDULE</b>\n" + "\n".join(cur.get("lines") or []),
            kb([[("✅ Done", f"appr:put:{aid}")]]))


def _slot_open(a_chat, aid, rec: dict, slot: str, lines=None, do=None) -> None:
    """Open (or bring up to date) a swap's TO DO reply. Caller holds
    _req_lock; it is sent by _flush_group_outbox as a reply to the swap's post.
    do (v4.4, 'undo'): its tasks. Something new to do is a new message (an edit makes no sound); less to do is an edit."""
    cur = rec.get(slot) or {}
    if SIMPLE and cur.get("state") == "open" and (slot == "todo" or isinstance(cur.get("do"), list)):
        if slot == "undo":
            fresh = [t for t in do or [] if not any(t[:2] == x[:2] for x in cur["do"])]
            gone = {t[1] for t in fresh if t[0] == "remove"}
            cur["do"] = [t for t in cur["do"] if not (t[0] == "dont" and t[1] in gone)] + fresh
        now = [t[:2] for t in _slot_tasks(a_chat, rec, slot)]
        louder = [t for t in now if t not in (cur.get("told") or [])]
        cur["told"] = now
        if slot == "todo":
            cur["says"] = [t[2] for t in _slot_tasks(a_chat, rec, slot)]
        posts = cur.get("posts") or []
        if _slot_empty(a_chat, rec, slot):
            cur.update({"state": "done", "did": []} if slot == "todo" else {"state": "void"})
        for g, m in posts:
            _group_outbox.append((g, "", None, {"aid": aid, "slot": slot, "edit": m, **({"del": True} if louder else {})}))
        if louder and posts:
            cur["posts"] = []
            for g, m in _posts(rec):
                _group_outbox.append((g, "", None, {"aid": aid, "slot": slot, "reply_to": m}))
        return
    if cur.get("state") == "open":
        cur.setdefault("lines", []).extend(lines or [])
        for g, m in cur.get("posts") or []:
            _group_outbox.append((g, "", None, {"aid": aid, "slot": slot, "edit": m}))
        return  # not sent yet: it is worded when it is sent
    if SIMPLE and not _slot_tasks(a_chat, dict(rec, undo={"do": do or []}) if slot == "undo" else rec, slot):
        if slot == "todo":
            rec["todo"] = {"state": "done", "did": [], "posts": []}
        return  # (every day it is about is over: nobody has to do anything)
    rec[slot] = {"state": "open", "at": _utcnow().isoformat(timespec="seconds"), "posts": [], "lines": list(lines or [])}
    if SIMPLE:
        if slot == "undo":
            rec[slot]["do"] = list(do or [])
        rec[slot]["told"] = [t[:2] for t in _slot_tasks(a_chat, rec, slot)]
        if slot == "todo":
            rec[slot]["says"] = [t[2] for t in _todo_tasks(a_chat, rec)]
    for g, m in _posts(rec):
        _group_outbox.append((g, "", None, {"aid": aid, "slot": slot, "reply_to": m}))


@english
def _swap_form_in(req: dict, status: str, form_shift: str = "", approved: str = "") -> bool:
    """A volunteer's form for an approved swap came back. Caller holds
    _req_lock. False when the swap's own record is gone."""
    hit = _swap_appr(req)
    if hit is None:
        return False
    owner, aid, appr, key = hit
    if SIMPLE and not isinstance(appr.get("added"), list):
        appr["added"] = _added(appr)
    forms = appr.setdefault("forms", {})
    before = forms.get(key) or {}
    forms[key] = {"s": status, "shift": form_shift, "approved": approved}
    if status in ("NeedsReview", "Check"):  # (why the bot could not do it, or is not sure; "none": they are not on the schedule that day)
        forms[key].update({k: req[k] for k in ("none", "why") if req.get(k)})
    appr.setdefault("forms_at", _utcnow().isoformat(timespec="seconds"))
    me_name = next((p["name"] for p in _swap_people(owner, appr) if p["key"] == key), None)
    late_half = bool(appr.get("back")) and appr["back"] != me_name  # the OTHER one took it back before this form came in
    if SIMPLE and appr.get("back") == me_name and (not req.get("undoes") or NO_FORM and (_cancel_of(req) or {}).get("rid")):
        # They had cancelled already: a result that came late never puts the swap back on.
        me = next(p for p in _swap_people(owner, appr) if p["key"] == key)
        forms.pop(key, None)
        if status in ("Applied", "Check", "Pending") and not _in_order(req, _cancel_of(req) or {}):
            _slot_open(owner, aid, appr, "undo", do=[["still", key, _g_words(form_shift) or _g_shift(me["day"], me["part"])]
                                                     + (["wait"] if status == "Pending" else [])])
        _group_outbox.append((None, "", None, {"refresh": aid}))
        return True
    if SIMPLE and appr.get("back") == me_name and _other_took_back(owner, appr, key):
        appr["back"] = next(p["name"] for p in _swap_people(owner, appr) if p["key"] != key)  # both had cancelled; only one is back
    late_half = bool(appr.get("back")) and appr["back"] != me_name
    if SIMPLE and not late_half and appr.get("status") == "approved" and before.get("s") == "NoAnswer" and (appr.get("todo") or {}).get("state") == "done":
        forms[key]["ok"] = True
        _group_outbox.append((None, "", None, {"refresh": aid}))  # a coordinator did this one by hand already: not asked again
        return True
    again = appr.get("back") == me_name and appr.get("status") == "approved"  # they undid their own cancel
    if SIMPLE and again and appr.get("partner"):
        # on again: the other one's form never got an answer while the swap was off. It counts now ("CHECK: is ... off?")
        other = "b" if key == "a" else "a"
        ref = appr.get("ref") if other == "a" else appr["partner"].get("ref")
        chat = owner if other == "a" else appr["partner"].get("chat")
        req = next((x for x in (users.get(chat) or {}).get("requests") or [] if ref and x.get("ref") == ref), None)
        if req is not None and other not in forms and req.get("hand") and not req.get("rid") and req.get("status") != "cancelled":
            forms[other] = {"s": "NoAnswer", "shift": "", "approved": ""}
    if not late_half:
        appr.pop("back", None)
    appr.pop("undo_btn", None)
    if late_half:
        me = next(p for p in _swap_people(owner, appr) if p["key"] == key)
        shift = _esc(form_shift or _shift_text(me["day"], me["part"]))
        if SIMPLE:
            # (NO_FORM: their entry was out already when the other one cancelled, so they were asked "Can you come?" and stay off until they say so)
            if _late_tasks(me, status, form_shift) and not (NO_FORM and status == "Applied" and not req.get("swap_off")):
                _slot_open(owner, aid, appr, "undo", do=_late_tasks(me, status, form_shift))
        elif _off_lines(me, status, shift, "was cancelled"):
            _slot_open(owner, aid, appr, "undo", _off_lines(me, status, shift, "was cancelled"))
    elif appr.get("status") != "approved":
        # The coordinator took the tap back (or the swap was closed) and the form was sent anyway.
        me = next(p for p in _swap_people(owner, appr) if p["key"] == key)
        shift = _esc(form_shift or _shift_text(me["day"], me["part"]))
        if SIMPLE:
            if _late_tasks(me, status, form_shift) and not (NO_FORM and status == "Applied" and appr.get("status") == "cancelled" and not req.get("swap_off")):
                _slot_open(owner, aid, appr, "undo", do=_late_tasks(me, status, form_shift))
        elif _off_lines(me, status, shift, "is not approved"):
            _slot_open(owner, aid, appr, "undo", _off_lines(me, status, shift, "is not approved"))
    elif len(forms) >= (2 if appr.get("partner") else 1) or (appr.get("todo") or {}).get("state") in ("open", "done"):
        if (appr.get("todo") or {}).get("state") == "done":
            appr["had"] = [k for k in appr["todo"].get("keys") or [] if k != key]
        _add_start(owner, appr, aid)
        if not SIMPLE or _todo_tasks(owner, appr):
            _slot_open(owner, aid, appr, "todo")
        else:  # the swap is on again and they are on the new day already: nothing to ask
            todo = appr.setdefault("todo", {"posts": []})
            if todo.get("state") == "open":
                for g, m in todo.get("posts") or []:
                    _group_outbox.append((g, "", None, {"aid": aid, "slot": "todo", "edit": m}))
            if todo.get("state") != "done":
                todo.update({"state": "done", "did": []})
        undo = appr.get("undo") or {}
        if SIMPLE and undo.get("state") == "open" and len(forms) >= (2 if appr.get("partner") else 1):
            undo["state"] = "void"  # the swap is on again: "put it back" next to "add" would contradict it
            for g, m in undo.get("posts") or []:
                _group_outbox.append((g, "", None, {"aid": aid, "slot": "undo", "edit": m}))
    if SIMPLE and again:
        _swap_back_on(owner, appr, key)
    _group_outbox.append((None, "", None, {"refresh": aid}))
    return True


def _off_lines(me: dict, status: str, shift: str, why: str) -> list:
    """The form of a swap that is off came back: what there is to put right (nothing, when nothing was changed)."""
    if status in ("Applied", "Check"):
        return [f"{_person_head(me)} is marked off {shift}, but this swap {why}.", "👉 By hand: please put it back on the schedule."]
    if status == "Pending":
        return [f"{_person_head(me)}: this swap {why}, but {shift} is saved and will be marked off when that month's schedule is loaded.",
                "👉 By hand: please put it back on then."]
    if status == "NoAnswer":
        return [f"{_person_head(me)}: this swap {why}, and the schedule did not answer.", f"👉 By hand: please check that {shift} is not marked off."]
    return [] if SIMPLE else [f"{_person_head(me)}: this swap {why}.", _marked_line(status, shift)]


def _on_schedule(rec) -> str:
    """Is this volunteer marked off because of their swap? "yes" / "no" / "saved" (month not loaded yet) / "way" (no answer yet)."""
    if rec is None or rec.get("status") in ("cancelled", None) or (rec.get("status") == "opened" and not rec.get("rid")):
        return "no"
    if _left_by_hand(rec):
        with _req_lock:
            hit = _swap_appr(rec)
            form = ((hit[2].get("forms") or {}).get(hit[3]) or {}) if hit is not None else {}
            if hit is not None and not form.get("none") and ((hit[2].get("todo") or {}).get("state") == "done" or form.get("ok")):
                return "yes"  # a coordinator marked it by hand
        return "way" if rec.get("status") == "sent" else "no"
    return {"pending": "saved", "sent": "way", "opened": "way"}.get(rec.get("status"), "yes")


def _other_took_back(owner, appr: dict, key: str) -> bool:
    """The other volunteer had sent their form and cancelled it since. Caller holds _req_lock."""
    other = next((p for p in _swap_people(owner, appr) if p["key"] != key), None)
    if other is None or other["key"] in (appr.get("forms") or {}):
        return False
    ref = appr.get("ref") if other["key"] == "a" else (appr.get("partner") or {}).get("ref")
    reqs = (users.get(other["chat"]) or {}).get("requests") or []
    req = next((r for r in reqs if ref and r.get("ref") == ref), None)
    return req is not None and (req.get("status") == "cancelled" or _cancel_of(req) is not None) if SIMPLE else (
        req is not None and bool(req.get("undoes") or req.get("rid") or req.get("status") != "opened"))


def _swap_back_on(owner, appr: dict, key: str) -> None:
    """v4 simple: one of two volunteers took their cancel back. The other one was told the swap is off: now it is on
    again, and their form (if it was not sent) is offered again. Caller holds _req_lock."""
    people = {p["key"]: p for p in _swap_people(owner, appr)}
    me, other = people[key], people.get("b" if key == "a" else "a")
    if other is None or other["chat"] not in users:
        return
    b = users[other["chat"]]
    ref = appr.get("ref") if other["key"] == "a" else (appr.get("partner") or {}).get("ref")
    req = next((r for r in b.get("requests") or [] if ref and r.get("ref") == ref), None)
    if req is None or req.get("status") == "cancelled":
        return
    unsent = req.get("status") == "opened" and not req.get("rid")
    spec = [_L(_S_ON_AGAIN), "\n",
            _L(N("🔴 You give up: {shift}"), shift=_L_shift(other["day"], other["part"])), "\n",
            _L(N("🟢 You take: {shift}"), shift=_L_shift(*other["take"]))] + _L_cant_take(other["chat"], owner, req.get("swap_aid"))
    if unsent:
        req.pop("swap_off", None)
        aid = req.get("swap_aid")
        if req.get("auto"):
            _auto_again(req)
            _queue_say(other["chat"], spec, _auto_rows(aid), form_aid=aid, tag=_sw_tag(aid, appr))
            return
        _queue_say(other["chat"], spec + ["\n\n", _L(_FINISH_HOW)], {"f": "form", "a": [_unsent_url(b, req), aid]}, form_aid=aid,
                   tag=_sw_tag(aid, appr))
    else:
        _queue_say(other["chat"], spec, _L_MENU_ROW, tag=_sw_tag(req.get("swap_aid"), appr))


@english
def _took_back_lines(head: str, status: str, shift: str, take: str, extra: str = "") -> list:
    return [x for x in (f"{head} cancelled the swap.",
                        f"🟢 Already back on (done automatically): {shift}" if status == "Applied"
                        else f"⚠️ Asked to come back on {shift}. Please check it by hand.",
                        f"👉 By hand: if you already added them to {take}, please remove them. If not, just tap Done.", extra) if x]


@english
def _swap_took_back(target: dict, status: str, extra: str = "", none: bool = False) -> bool:
    """A volunteer cancelled the absence of a swap whose form had gone
    through: the post says CANCELLED and the coordinators get one TO DO to
    put the schedule back. Caller holds _req_lock."""
    hit = _swap_appr(target)
    if hit is None:
        return False
    owner, aid, appr, key = hit
    me = next(p for p in _swap_people(owner, appr) if p["key"] == key)
    if SIMPLE:
        prior = (appr.get("forms") or {}).get(key)
        own = _own_back(appr, key, me, prior, status, _req_shift(target), none)
        if NO_FORM and _take_halves({"take": (me["day"], me["part"])}) <= _off_halves(me, appr, True):
            own = []  # (they said since that they can't come that day anyway: nobody puts them back)
        _swap_call_off(owner, aid, appr, own, key)
        (appr.get("forms") or {}).pop(key, None)
        appr["back"] = me["name"]
        appr.pop("undo_btn", None)
        _group_outbox.append((None, "", None, {"refresh": aid}))
        return True
    (appr.get("forms") or {}).pop(key, None)
    appr["back"] = me["name"]
    appr.pop("had", None)
    appr.pop("undo_btn", None)
    todo = appr.get("todo") or {}
    if todo.get("state") == "open":
        todo["state"] = "void"
        for g, m in todo.get("posts") or []:
            _group_outbox.append((g, "", None, {"aid": aid, "slot": "todo", "edit": m}))
    _slot_open(owner, aid, appr, "undo", _took_back_lines(_person_head(me), status, _esc(_req_shift(target)),
                                                          _esc(_take_text(me)), extra))
    _group_outbox.append((None, "", None, {"refresh": aid}))
    return True


def _done_undo(cur: dict, data: str) -> dict:
    """v4 simple: "Done" tapped by mistake would lose the TO DO for good: it can be taken back for 10 minutes."""
    at = _when(cur.get("done_at"))
    if not SIMPLE or cur.get("by_id") is None or at is None or _utcnow() - at > UNDO_TAP_WINDOW:
        return _NO_BUTTONS
    return kb([[("↩️ Undo my tap", data)]])


@english
def _slot_redo(a_chat, aid, rec: dict, slot: str, from_user: dict) -> str:
    """'Undo my tap' under a TO DO that was marked Done by mistake: it is open again."""
    with _req_lock:
        cur = rec.get(slot) or {}
        off = bool(rec.get("back")) or rec.get("status") != "approved"
        if cur.get("state") != "done" or off != (slot == "undo"):
            return "There is nothing to undo."
        if cur.get("by_id") != from_user.get("id"):
            return f"Only {cur.get('by') or 'that coordinator'} can undo this."
        late = _done_undo(cur, "x") == _NO_BUTTONS
        if not late:
            cur.update({"state": "open", "at": _utcnow().isoformat(timespec="seconds")})
            kept = "did" in cur  # (older posts did not keep it)
            did = cur.pop("did", None) or []
            if slot == "todo":
                rec["added"] = [k for k in _added(rec) if ["add", k] not in [t[:2] for t in did]] if kept else []
                for t in did:
                    if t[0] in ("mark", "check") and t[1] in (rec.get("forms") or {}):
                        rec["forms"][t[1]].pop("ok", None)
                    if t[0] == "none" and t[1] in (rec.get("forms") or {}):
                        rec["forms"][t[1]].pop("seen", None)
                    if t[0] == "had":
                        _job(rec, t[1]).pop("seen", None)
            else:
                _swap_by_hand(a_chat, rec, did, False)
                if isinstance(cur.get("was"), list):
                    rec["added"] = cur.pop("was")
        for key in ("by_id",) if late else ("by", "by_id", "done_at", "rem_at"):
            cur.pop(key, None)
        for g, m in cur.get("posts") or []:
            _group_outbox.append((g, "", None, {"aid": aid, "slot": slot, "edit": m}))
        if SIMPLE and slot == "undo":
            _group_outbox.append((None, "", None, {"refresh": aid}))
    _flush_group_outbox()
    return "Too late to undo: more than 10 minutes have passed." if late else "Undone. This is still to do."


@english
def _slot_done(a_chat, aid, rec: dict, slot: str, from_user: dict, group_chat, message_id) -> str:
    """'Done' tapped under a TO DO. First tap wins."""
    first = _by_first(from_user)
    with _req_lock:
        cur = rec.get(slot) or {}
        won = cur.get("state") == "open"
        if won:
            did = _slot_tasks(a_chat, rec, slot) if SIMPLE else []
            cur.update({"state": "done", "by": first, "done_at": _utcnow().isoformat(timespec="seconds")})
            if slot == "todo":
                cur["keys"] = list(rec.get("forms") or {})
            if SIMPLE and slot == "todo":
                cur["did"] = did
                rec["added"] = list(dict.fromkeys(_added(rec) + [t[1] for t in did if t[0] == "add"]))
                for t in did:
                    if t[0] in ("mark", "check"):
                        rec["forms"][t[1]]["ok"] = True
                    if t[0] == "none":
                        rec["forms"][t[1]]["seen"] = True
                    if t[0] == "had":
                        _job(rec, t[1])["seen"] = True
            elif SIMPLE:
                if isinstance(cur.get("do"), list):
                    cur["did"] = did
                cur["was"], off = _added(rec, True), {t[1] for t in did if t[0] in ("remove", "dont")}
                rec["added"] = [k for k in cur["was"] if k not in off] if did else []
                _swap_by_hand(a_chat, rec, did, True)
                for t in did if NO_FORM else []:  # "is X off Monday?" -> yes (they were asked whether they can come, and have not said so)
                    if t[0] == "check":
                        rec.setdefault("forms", {})[t[1]] = {"s": "NoAnswer", "shift": "", "approved": "", "ok": True}
            if SIMPLE and from_user.get("id") is not None and not (did and all(t[0] == "dont" for t in did)):
                cur["by_id"] = from_user["id"]
        state = cur.get("state")
        if state not in ("done", "void"):
            return "This is no longer needed."
        text, markup = _slot_render(a_chat, aid, rec, slot)
        targets = [tuple(p) for p in cur.get("posts") or []]
        forms = dict(rec.get("forms") or {})
        people = _swap_people(a_chat, rec)
    if won and message_id and (group_chat, message_id) not in targets:
        targets.append((group_chat, message_id))
    for group, msg_id in targets:
        result = _gcall("editMessageText", {"chat_id": group, "message_id": msg_id, "parse_mode": "HTML",
                                            "text": _tag(text), "reply_markup": markup})
        if _edit_retry(result):  # r5 group: made again from the queue
            _queue_message(group, "", None, aid=aid, slot=slot, edit=msg_id,
                           next=(_utcnow() + datetime.timedelta(seconds=(_refusal(result) or {}).get("delay") or RETRY_FIRST_SECONDS)
                                 ).isoformat(timespec="seconds"))
    if not won:
        return f"Already done by {cur.get('by') or 'a coordinator'}." if state == "done" else "This is no longer needed."
    if slot == "todo":
        for p in people if SIMPLE else []:  # the ones the schedule could not mark by itself: only now it is true
            req = next((r for r in reversed((users.get(p["chat"]) or {}).get("requests") or []) if r.get("swap_aid") == aid
                        and r.get("kind") == "absence" and _left_by_hand(r)), None)
            if req is None or p["key"] not in forms or _coming_after_all(users[p["chat"]], req) or req.get("auto") and not _swap_is_off(req):
                continue  # (the bot sent the form: "Your swap is approved" already says it)
            with use_lang(lang_for(p["chat"])):
                words = _result_words(req, "absence", "NeedsReview")
            if req.get("_told") != words:
                req["_told"] = words
                _drop_form_screen(p["chat"], req.get("ref"))
                _queue_say(p["chat"], {"f": "result", "a": [p["chat"], req.get("ref"), "absence", "NeedsReview", None, ""]},
                           {"f": "result", "a": [req.get("ref")]}, tag=_sw_tag(aid, rec))
        for p in [] if SIMPLE else people:  # (simple: they were told "Your swap is done" when their form came in)
            if p["key"] in forms and p["chat"] in users:
                day, part = p["take"]
                _queue_say(p["chat"], _L(N("✅ Your new shift is confirmed: <b>{shift}</b>. See you then!"),
                                         shift=_L_esc(_L_shift(day, part) if day and part else _L_old(p.get("instead") or ""))),
                           _L_MENU_ROW)
        _flush_group_outbox()
        return "Done. Thank you." if SIMPLE else "Done. The volunteer was told the new shift is confirmed."
    if SIMPLE:
        _refresh_post(a_chat, aid, rec)  # ("Nothing to do here" -> "Nothing to do")
    return "Done. Thank you."


def _same_tapper(rec: dict, from_user: dict) -> bool:
    if rec.get("by_id") is not None:
        return rec["by_id"] == from_user.get("id")
    who = f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip() or "a coordinator"
    return from_user.get("id") is None and who == rec.get("by")


def _live_swap(chat, day, part, aid) -> bool:
    """Another swap of this volunteer for that shift is with the coordinators (or approved, form not sent)."""
    u = users.get(chat) or {}
    ready = _approved_hit(u, day, part)
    return ((ready is not None and ready.get("swap_aid") != aid)
            or any(x != aid and _overlap(r.get("give_day"), r.get("give_part"), day, part) for x, r in pending_swaps(u))
            or any(x != aid and r.get("status") == "pending" and _overlap(r["partner"].get("day"), r["partner"].get("part"), day, part)
                   for _c, _a, x, r in _partner_swaps(chat)))


@english
def _undo_tap(a_chat, aid, rec: dict, from_user: dict, group_chat, message_id) -> str:
    """'Undo my tap': within 10 minutes, by the coordinator who tapped, and
    only while no form was sent. The post goes back to NEEDS YOUR ANSWER and
    the volunteers are told the truth."""
    answer, form_msgs, was, unhand = "", [], rec.get("status"), []
    with _req_lock:
        at = _when(rec.get("at"))
        if was not in ("approved", "declined") or rec.get("back"):
            answer = "There is nothing to undo."
        elif not _same_tapper(rec, from_user):
            return f"Only {rec.get('by_first') or rec.get('by') or 'that coordinator'} can undo this."
        else:
            reqs = [r for c in {p["chat"] for p in _swap_people(a_chat, rec)}
                    for r in (users.get(c) or {}).get("requests") or []
                    if r.get("swap_aid") == aid and r.get("kind") == "absence" and not r.get("swap_off")]
            busy = [r for r in reqs if (r.get("auto") or {}).get("s") == "sent" and not r.get("rid")]
            if was == "approved" and not rec.get("forms") and busy and all(_utcnow() - (_when(r["auto"].get("at")) or _utcnow()) < AUTO_HOLD for r in busy):
                return "The form is being sent right now. Please try again in a minute."
            if was == "approved" and (rec.get("forms") or any(r.get("rid") or r.get("status") != "opened" for r in reqs)):
                answer = "Too late to undo: the form was already sent."
            elif at is None or _utcnow() - at > UNDO_TAP_WINDOW:
                answer = "Too late to undo: more than 10 minutes have passed."
            elif any(_live_swap(p["chat"], p["day"], p["part"], aid) for p in _swap_people(a_chat, rec)):
                answer = "Too late to undo: there is a newer swap for this shift."
            else:
                for r in reqs:
                    r["swap_off"] = True  # the menu stops offering the form
                unhand = list(reqs)
                form_msgs = rec.pop("form_msgs", None) or []
                for key in ("by", "by_first", "by_id", "at", "ref"):
                    rec.pop(key, None)
                (rec.get("partner") or {}).pop("ref", None)
                rec["status"] = "pending"
                rec["since"] = _utcnow().isoformat(timespec="seconds")
                for key in ("rem_at", "urg_at", "eve_told", "rung"):
                    rec.pop(key, None)  # r5 group (b #14): an edit notifies nobody, so it is reminded like a new one
        if answer:
            rec["at"] = ""  # the button goes away for good
        rec.pop("undo_btn", None)
        people = _swap_people(a_chat, rec)
    _refresh_post(a_chat, aid, rec, (group_chat, message_id))
    if answer:
        return answer
    _unhand(*unhand)
    for c, m in form_msgs:
        if m is not True:
            edit_markup(c, m, _NO_BUTTONS)  # the old form button must not be used
    for p in people:
        if p["chat"] not in users:
            continue
        stop = f"swstop:swdrop:{aid}" if p["key"] == "a" else f"swstop:trade:out:{rec.get('trade')}"
        if SIMPLE:
            _queue_say(p["chat"], _L_come(_L(_S_NOT_YET), p["chat"], p["day"], p["part"])
                       + (["\n", _L(N("Please do not send the form yet."))] if was == "approved" and not rec.get("auto") else []),
                       [[[_L(SWAP_CANCEL), stop]]] + _L_MENU_ROW, tag=_sw_tag(aid, rec))
            continue
        _queue_say(p["chat"], [_L(N("↩️ Sorry, that was tapped by mistake. Your swap is waiting for a coordinator again."))]
                   + ([" ", _L(N("Please do not send the form yet."))] if was == "approved" else []),
                   [[[_L(SWAP_CANCEL), stop]]] + _L_MENU_ROW)
    _flush_group_outbox()
    return "Undone. This swap needs an answer again."


# ---- v4.2: one tap, no "sure?", and still nothing a slip can break -------------------
# "❌ Cancel this swap" and "❌ No" act at once for whoever taps them, with ↩️ Undo right there. The OTHER volunteer and
# the coordinators hear about it only HOLD_SECONDS later (or as soon as this volunteer does anything else): until then
# Undo leaves no trace. Kept in the saved record, so a restart in between only delays it.
HOLD_SECONDS = 30


def _hold_aid(value: str):
    kind, _, rest = value.partition(":")
    if kind != "trade":
        return rest
    found = _find_trade(rest.partition(":")[2])
    return found[2].get("aid") if found else None


def _appr_of(aid) -> dict:
    """The swap behind this id, whoever of the two started it."""
    return ((users.get(_appr_index.get(aid)) or {}).get("approvals") or {}).get(aid) or {}


def _held_now(chat_id, u, value: str) -> "str | None":
    """The button that does TODAY what `value` stood for when it was tapped (the swap may have been answered, approved
    or put back meanwhile). None: nothing is left to do; "": it is being posted or answered this very second."""
    kind, _, rest = str(value).partition(":")
    found = _find_trade(rest.partition(":")[2]) if kind == "trade" else None
    t = found[2] if found else {}
    if rest.startswith("nosure:"):
        return value if _trade_open(t) and chat_id not in (t.get("no") or []) else None
    if kind == "trade" and t.get("status") == "open":
        return value if rest.startswith("cancel:") else None
    aid = _hold_aid(value)
    rec = _appr_of(aid)
    if (t.get("status") == "agreed" and not aid) or rec.get("_tap"):
        return ""
    forms = [r for r in u.get("requests") or [] if aid and r.get("swap_aid") == aid and r.get("kind") == "absence"]
    if any(r.get("status") in ("sent", "applied", "pending", "review") and not r.get("superseded") for r in forms):
        return None  # they pressed Submit after all: the swap is done, and they were told so
    if any(r.get("status") == "opened" and not r.get("rid") and not r.get("swap_off") for r in forms):
        return f"swcancel:{aid}"
    if rec.get("status") != "pending":
        return None
    return f"swdrop:{aid}" if _appr_index.get(aid) == chat_id else f"trade:out:{rec.get('trade')}"


def _hold(chat_id, u, value: str, text: str) -> None:
    aid = _hold_aid(value)
    tag = f"sw:{value.split(':')[-1]}" if value.startswith("trade:") else _sw_tag(aid, _appr_of(aid))
    held = u["_held_tap"] = {"v": value, "at": _utcnow().isoformat(timespec="seconds"), "tag": tag}
    mid = _sent_id(_send_now(chat_id, text, kb([[(T("↩️ Undo"), f"swstop:undo:{value}")], [_menu_btn()]]), retry=True))
    if mid:  # (else Telegram refused it: they have read nothing yet)
        held["mid"] = mid
        _tag_screen(chat_id, tag, mid)


def _hold_do(chat_id, u, tapped=None) -> None:
    """What was tapped really happens now. This volunteer has read "cancelled" already: it is said again only when
    something newer about this swap ("approved", "sent") came in below it. tapped: the message being tapped now."""
    held = u.get("_held_tap")
    if not isinstance(held, dict):
        u.pop("_held_tap", None)
        return
    value, at = _held_now(chat_id, u, held.get("v")), _when(held.get("at"))
    if value == "" and at is not None and _utcnow() - at < datetime.timedelta(minutes=5):
        return  # the next tick does it
    u.pop("_held_tap", None)
    mid, tag = held.get("mid"), held.get("tag")
    shown = (u.get("_tags") or {}).get(tag)
    if value:
        with _req_lock:  # news of this swap that still waits in the queue for them is out of date
            _group_pending[:] = [i for i in _group_pending if not (tag and i.get("chat") == chat_id and i.get("tag") == tag)]
        kind, _, rest = value.partition(":")
        # ("approved" / "not approved yet" may still be on its way to them: then "cancelled" has to come after it)
        news = shown not in (None, mid) or value.startswith("swcancel:") != str(held.get("v")).startswith("swcancel:")
        was, _out.mute = getattr(_out, "mute", None), chat_id if mid and not news else None
        try:
            with use_lang(lang_for(chat_id)):
                if kind == "trade":
                    handle_swap_callback(chat_id, u, "trade", rest)
                elif kind == "swdrop":
                    withdraw_swap(chat_id, u, rest)
                else:
                    cancel_approved_swap(chat_id, u, rest)
        finally:
            _out.mute = was
        if _held_now(chat_id, u, value) not in (None, value) and not u.get("_held_tap"):
            u["_held_tap"] = held  # a coordinator answered in this very moment: once more, with what it is now
            return
    if mid and mid != tapped and (u.get("_tags") or {}).get(tag) == mid:
        with use_lang(lang_for(chat_id)):
            edit_markup(chat_id, mid, _menu_kb())  # too late to undo: the button goes
    _flush_group_outbox()


def _hold_undo(chat_id, u, value: str) -> None:
    held = u.get("_held_tap")
    mine = isinstance(held, dict) and held.get("v") == value
    if mine:
        u.pop("_held_tap", None)
    live = _held_now(chat_id, u, value) is not None  # (not held any more but still on: Undo was tapped twice)
    if value.startswith("trade:nosure:") and (mine or live):
        reset_answers(u)
        show_trade_offer(chat_id, u, value.split(":")[-1])
    elif live:
        swap_stop_ask(chat_id, u, "keep:" + value)
    else:
        send_message(chat_id, T("That swap was already answered or cancelled."), kb([[_menu_btn()]]))


# ---- the bot sends the swap's form itself (Dec 26: "once it's approved ... why does the user still need to fill out the form") ----
# Approve -> AUTO_HOLD for the coordinator's "Undo my tap" and the volunteer's cancel -> the bot sends the same
# Microsoft Form, with the same answers the "Finish" button used to carry -> the flow's result comes back as always.
# Refused three times: the coordinators get the form's button, never the volunteer. Sent but no result: the form clock tells them.
# On the request: auto = {"s": "wait" | "sent" | "handed", "at", "n"}. SWAP_AUTO_FORM=0 brings the Finish button back.
SWAP_AUTO = SIMPLE and os.environ.get("SWAP_AUTO_FORM", "1").strip() != "0"
AUTO_HOLD = datetime.timedelta(seconds=60)
AUTO_TRIES = 3


def _adopt_old_swaps(chat_id, u: dict, tapped=None) -> None:
    """A swap approved before the bot sent the forms itself (Dec 26: it still had "✅ Finish", and that opened the Microsoft
    form): the next time they are here, it becomes like every other one. Nobody is messaged out of the blue."""
    if not SIMPLE or not SWAP_AUTO:
        return
    for r in _approved_unsent(u):
        with _req_lock:
            hit = _swap_appr(r)
            if r.get("auto") or _claims(r) or hit is None or hit[2].get("status") != "approved" or not hit[2].get("group"):
                continue
            r["auto"] = {"s": "wait", "at": _utcnow().isoformat(timespec="seconds"), "n": 0}
            r.pop("fc", None)  # (its clock starts when the bot sends it)
            other = _swap_partner_req(r) if r.get("partner_chat") is not None else None
            if other is None or other.get("auto") or other.get("rid"):
                hit[2]["auto"] = True
                _group_outbox.append((None, "", None, {"refresh": hit[1]}))
        _drop_form_screen(chat_id, r.get("ref"), tapped)  # the message with the form button, and "Did you press Submit?"


def _auto_again(rec: dict) -> None:
    if rec.get("auto") and rec.get("status") == "opened" and not rec.get("rid"):  # (never one that went out already)
        rec["auto"] = {"s": "wait", "at": _utcnow().isoformat(timespec="seconds"), "n": 0}


def _form_answers(url: str) -> list:
    """The answers a pre-filled link carries, the way the form itself sends them."""
    days = {FIELD_IDS.get(k) for k in ("single_day", "first_day", "last_day")}
    out = []
    for key, value in urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query):
        if key in ("id", "lang"):
            continue
        if len(value) > 1 and value[0] == value[-1] == '"':
            value = value[1:-1]
        day = _parse_mdy(value) if key in days else None
        out.append({"questionId": key, "answer1": day.isoformat() if day else value})
    return out


def _form_submit(url: str) -> str:
    """Send a pre-filled form. "ok": Forms took it. "no": it certainly did not. "unknown": it may have (never sent again)."""
    agent = {"User-Agent": "Mozilla/5.0 (VS absence bot)"}
    try:
        web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        with web.open(urllib.request.Request(FORM_BASE_URL, headers=agent), timeout=20) as resp:
            page = resp.read().decode("utf-8", "replace")
        token = json.loads(re.search(r'"antiForgeryToken":("(?:[^"\\]|\\.)*")', page).group(1))
        api = json.loads(re.search(r'"prefetchFormUrl":("(?:[^"\\]|\\.)*")', page).group(1)).split("/light/")[0]
        if urllib.parse.urlsplit(api).netloc != urllib.parse.urlsplit(FORM_BASE_URL).netloc or "/formapi/api/" not in api:
            raise ValueError("unexpected form address")
        now = _utcnow()
        stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
        body = json.dumps({"startDate": stamp(now - datetime.timedelta(seconds=20)), "submitDate": stamp(now),
                           "answers": json.dumps(_form_answers(url), ensure_ascii=False)}).encode()
        req = urllib.request.Request(f"{api}/forms('{FORM_ID}')/responses", data=body, headers={
            **agent, "Content-Type": "application/json", "Accept": "application/json", "__RequestVerificationToken": token,
            "x-ms-form-request-source": "ms-formweb", "x-ms-form-request-ring": "business", "Origin": "https://" + urllib.parse.urlsplit(api).netloc})
    except Exception as exc:  # noqa: BLE001 -- nothing was sent
        logger.error("The form page could not be read: %s", type(exc).__name__)
        return "no"
    try:
        with web.open(req, timeout=30) as resp:
            taken = resp.geturl().endswith("/responses") and (resp.status == 201 or "json" in str(resp.headers.get("Content-Type") or "").lower())
            logger.log(logging.INFO if taken else logging.ERROR, "A form was sent by the bot (HTTP %s%s)", resp.status, "" if taken else ", unexpected answer")
            return "ok" if taken else "unknown"  # (a sign-in page or the like: the 20-minute check follows, never a second form)
    except urllib.error.HTTPError as exc:
        logger.error("The form was refused: HTTP %s", exc.code)
        return "no" if exc.code < 500 else "unknown"
    except Exception as exc:  # noqa: BLE001
        logger.error("Sending the form ended with %s", type(exc).__name__)
        return "unknown"


def _auto_due(now):
    """The next approved swap form to send: (chat, volunteer, request) or None."""
    held = {_hold_aid(str(x["_held_tap"].get("v") or "")) for x in users.values() if isinstance(x, dict) and isinstance(x.get("_held_tap"), dict)}
    for chat, u in list(users.items()):
        for r in (u.get("requests") or []) if isinstance(u, dict) else ():
            auto = r.get("auto") if isinstance(r, dict) else None
            if not auto or auto.get("s") != "wait" or _claims(r) or r.get("status") != "opened" or r.get("rid") or r.get("swap_off") or r.get("gone") or r.get("superseded"):
                continue
            if _cancel_of(r) is not None or any(x.get("kind") == "back_in" and r.get("ref") and x.get("cancels") == r["ref"] and not x.get("gone")
                                                and now - (_created(x) or now) < datetime.timedelta(minutes=30) for x in u.get("requests") or []):
                continue  # they cancelled while it was on its way (and it was refused): never sent after that. (A cancel screen that was
                #           only looked at holds it for half an hour.)
            hit = _swap_appr(r)
            if hit is not None:
                mine = next((p["name"] for p in _swap_people(hit[0], hit[2]) if p["key"] == hit[3]), None)
                if hit[2].get("status") != "approved" or hit[2].get("back") and (hit[2]["back"] != mine or not r.get("undoes")):
                    continue  # the other one cancelled while this form was being refused
            at, day = _when(auto.get("at")), _parse_mdy(r.get("single_day"))
            if at is None or now - at < AUTO_HOLD or r.get("swap_aid") in held or day is None or day < _today() or r.get("part_of_day") not in _PART_KEY:
                continue
            return chat, u, r
    return None


# ---- approved swaps: the bot also puts them on the new day (owner, Dec 26: "this also needs to make the coordinators' life
# easy"). It sends one more entry through the same form, "[swap add] ..."; the flow (v13 or later, never an older one: that
# would mark them absent) gives them a row on the new day. "[swap off]" takes that row away again when the swap is cancelled.
# rec["jobs"][person]: {"op": "add"/"drop", "s": "wait"/"sent"/"ok"/"hand", "at", "n", "want": what changed meanwhile}.
# "hand": it did not work, the coordinators are asked, as before.
ADD_AUTO = SIMPLE and os.environ.get("SWAP_AUTO_ADD", "1").strip() != "0"
ADD_ANSWER, ADD_ANSWER_NEAR = datetime.timedelta(minutes=20), datetime.timedelta(minutes=8)


def _job(rec: dict, key: str) -> dict:
    return (rec.get("jobs") or {}).get(key) or {}


def _adding(rec: dict, key: str) -> bool:
    """The bot is putting them on the new day: nobody has to do it by hand."""
    j = _job(rec, key)
    return j.get("op") == "add" and j.get("s") in ("wait", "sent")


def _job_new(rec: dict, key: str, op: str, s: str = "wait") -> None:
    rec.setdefault("jobs", {})[key] = {"op": op, "s": s, "at": _utcnow().isoformat(timespec="seconds"), "n": 0}


def _takes_too(aid, p: dict) -> list:
    """This volunteer's other swaps to the very same new shift: (owner, swap id, swap, "a" / "b"). Caller holds _req_lock."""
    out = []
    for owner, u in users.items():
        for x, rec in (u.get("approvals") or {}).items() if isinstance(u, dict) else ():
            if x == aid or not isinstance(rec, dict) or not p["take"][0]:
                continue
            try:
                out += [(owner, x, rec, q["key"]) for q in _swap_people(owner, rec) if q["chat"] == p["chat"] and tuple(q["take"]) == tuple(p["take"]) and _own(users.get(p["chat"]) or {}, q, p)]
            except Exception:  # noqa: BLE001 -- one broken record never stops the others
                logger.exception("A swap's record cannot be read")
    return out


def _stays(aid, p: dict) -> bool:
    """They are (or are being put, by the bot or a coordinator) on that shift for another swap, which is on."""
    return any(rec.get("status") == "approved" and not rec.get("back") and (key in _added(rec) or _adding(rec, key) or any(
        t[:2] == ["add", key] for t in _todo_tasks(o, rec))) for o, _x, rec, key in _takes_too(aid, p))


def _undo_less(owner, aid, rec: dict, key: str) -> None:
    """"REMOVE BY HAND" is not needed any more. Caller holds _req_lock."""
    undo = rec.get("undo") or {}
    if undo.get("state") == "open" and isinstance(undo.get("do"), list) and any(t[:2] == ["remove", key] for t in undo["do"]):
        undo["do"] = [t for t in undo["do"] if t[:2] != ["remove", key]]
        undo["state"] = "open" if undo["do"] else "void"
        for g, m in undo.get("posts") or []:
            _group_outbox.append((g, "", None, {"aid": aid, "slot": "undo", "edit": m}))
        _group_outbox.append((None, "", None, {"refresh": aid}))


def _add_start(owner, rec: dict, aid=None) -> None:
    """Their forms are in: the bot puts them on the new day. Caller holds _req_lock."""
    if not ADD_AUTO:
        return
    for p in _swap_people(owner, rec):
        key, j = p["key"], _job(rec, p["key"])
        form = (rec.get("forms") or {}).get(key)
        if j.get("op") == "drop" and j["s"] == "hand" and key not in _added(rec):
            del rec["jobs"][key]  # (a coordinator took them off)
            j = {}
        if j.get("op") == "drop":  # cancelled, and on again before they were taken off
            if j["s"] in ("wait", "hand"):
                _job_new(rec, key, "add", "ok")
            else:
                j["want"] = "add"
        elif _adding(rec, key):
            j.pop("want", None)
        elif (form is not None and form.get("s") not in ("NoAnswer", "Late", "Check") and key not in _added(rec) and j.get("s") != "hand"
              and _parse_mdy(p["take"][0]) and p["take"][1] in PART_LABELS and p["chat"] in users):
            _job_new(rec, key, "add")
            for o, x, old, k in _takes_too(aid, p):  # a cancelled swap to the same shift: "take them off" would be wrong now
                if (old.get("undo") or {}).get("state") == "open" and k in _added(old):
                    _undo_less(o, x, old, k)
                    old["added"] = [y for y in _added(old) if y != k]


def _add_stop(rec: dict, do: list) -> list:
    """The swap is off: what the bot added it takes off itself. Returns the tasks left for a person. Caller holds _req_lock."""
    left = []
    for t in do:
        j = _job(rec, t[1]) if t[0] == "remove" and ADD_AUTO else {}
        if j.get("op") == "add" and j.get("s") == "ok":
            _job_new(rec, t[1], "drop")
        elif j.get("op") != "drop" or j.get("s") == "hand":  # (else on its way already)
            left.append(t)
    for key, j in list((rec.get("jobs") or {}).items()):
        if j["op"] == "add" and j["s"] == "wait":
            del rec["jobs"][key]
        elif j["op"] == "add" and j["s"] == "sent":
            j["want"] = "drop"
        elif j["op"] == "drop":
            j.pop("want", None)
    return left


def _todo_less(owner, aid, rec: dict) -> None:
    """One thing less to add by hand: the post says what is left. Caller holds _req_lock."""
    todo = rec["todo"]
    if not _todo_tasks(owner, rec):
        todo.update({"state": "done", "did": []})
    for g, m in todo.get("posts") or []:
        _group_outbox.append((g, "", None, {"aid": aid, "slot": "todo", "edit": m}))


def _job_over(owner, aid, rec: dict, key: str, ok: bool, silent: bool = False, had: bool = False, why: str = "") -> None:
    """The add (or the take-off) came back. ok False: a person does it; silent: nobody answered, so it may have been done.
    had: that shift was theirs already, so the swap brings nobody new: the coordinators have to know.
    Caller holds _req_lock."""
    j, p = _job(rec, key), next(x for x in _swap_people(owner, rec) if x["key"] == key)
    want, op = j.pop("want", None), j["op"]
    if had and j["s"] == "sent" and len(_take_halves(p)) == 1 and not _takes_too(aid, p):
        rec["own"] = sorted({*(rec.get("own") or []), key})  # (whatever becomes of the swap)
        j["own"] = True  # (nobody was asked to add them, no other swap did: it is their own shift. It stays when this swap is cancelled)
        if want == "drop" or rec.get("back") or rec.get("status") != "approved":
            del rec["jobs"][key]
            return
    if op == "add" and ok:
        if j["s"] == "hand" and key in _added(rec):
            return  # a coordinator did it meanwhile
        rec["added"] = _added(rec) + ([key] if key not in _added(rec) else [])
        j["s"] = "ok"
        _mark_again(users.get(p["chat"]), _take_halves(p), p, new=True)
        todo = rec.get("todo") or {}
        if want == "drop" or rec.get("back") or rec.get("status") != "approved":
            _job_new(rec, key, "drop")
        elif had:
            j["had"] = True
            rec["own"] = sorted({*(rec.get("own") or []), key})  # (whatever becomes of the swap)
            _slot_open(owner, aid, rec, "todo")
        elif todo.get("state") == "open":  # (it was with the coordinators already, or something else is open too)
            _todo_less(owner, aid, rec)
    elif op == "add":
        j["s"], j["why"] = "hand", why or ("The bot got no answer, so look first: they may be there already." if silent else "")
        j["maybe"] = bool(silent)
        if _cant_take(p) and want != "drop" and not rec.get("back") and rec.get("status") == "approved":
            _job_new(rec, key, "add")  # (they said they can't come that day: nobody adds them now)
            rec["jobs"][key]["no"] = j.get("no")
        elif want == "drop" or rec.get("back") or rec.get("status") != "approved":
            if silent and not _stays(aid, p):
                _slot_open(owner, aid, rec, "undo", do=[["remove", key, _g_new(p)]])
        else:
            _slot_open(owner, aid, rec, "todo")
    elif ok:
        rec["added"] = [k for k in _added(rec) if k != key]
        del rec["jobs"][key]
        _undo_less(owner, aid, rec, key)  # (this answer came late, or the one before it: a coordinator was asked meanwhile)
        if want == "add":
            _job_new(rec, key, "add")
    elif want == "add":
        _job_new(rec, key, "add", "ok")
    elif _stays(aid, p):
        rec["added"] = [k for k in _added(rec) if k != key]
        del rec["jobs"][key]
    else:
        j["s"] = "hand"
        _slot_open(owner, aid, rec, "undo", do=[["remove", key, _g_new(p)]])
    _group_outbox.append((None, "", None, {"refresh": aid}))


def _halves(r: dict) -> set:
    """The shifts of a request from today on, as the schedule has them: {(day, "am" / "pm")}."""
    first, last = _rec_dates(r)
    if first is None:
        return set()
    later = r.get("kind") == "absence" and _comes_later(r)  # ("from 5pm": the morning row)
    part = "am" if later else _part_of(r) if first == last else "full"
    first = max(first, _today())
    return {(first + datetime.timedelta(days=i), k) for i in range((last - first).days + 1) for k in (("am", "pm") if part == "full" else (part,))}


def _take_halves(p: dict) -> set:
    day, part = _parse_mdy(p["take"][0]) if p["take"][0] else None, p["take"][1]
    return {(day, k) for k in (("am", "pm") if part == "full" else (part,))} if day else set()


def _live_off(u: dict, like=None) -> list:
    """The absences (a swap's too) that count right now and are not being cancelled. like: only those of the person this record is about."""
    return [r for r in upcoming_absences(u, limit=None) if (like is None or _own(u, r, like)) and r.get("status") in ("sent", "applied", "pending", "review") and not _coming_after_all(u, r)
            and not _off_untouched(r) and _cancel_of(r) is None]


def _not_off(u: dict, rec: dict) -> dict:
    """A cancel without the days on which another absence keeps them off (for "CHECK: is X back on ...?")."""
    left = sorted(_halves(rec) - set().union(*(_halves(r) for r in _live_off(u, rec) if r.get("ref") != rec.get("trims"))))
    if not left:
        return rec
    half = [k for _d, k in left] if left[0][0] == left[-1][0] else []
    return dict(rec, first=left[0][0].isoformat(), last=left[-1][0].isoformat(), part_of_day=PART_LABELS[half[0] if len(half) == 1 else "full"])


def _off_halves(p: dict, swap=None, said: bool = False) -> set:
    """The shifts this volunteer can't come. swap: only because of anything else than this swap, and (not said) really on the schedule."""
    out = set()
    for r in _live_off(users.get(p["chat"]) or {}, p):
        if swap is None or (said or r.get("status") == "applied") and r.get("ref") not in (swap.get("ref"), (swap.get("partner") or {}).get("ref")):
            out |= _halves(r)
    return out


def _still_answered(req: dict) -> None:
    """The cancel of a swap came back after all: "CHECK: is X back on ...?" is answered. Caller holds _req_lock."""
    hit = _swap_appr(req) if NO_FORM else None
    undo = (hit[2].get("undo") or {}) if hit else {}
    if undo.get("state") == "open" and isinstance(undo.get("do"), list) and any(t[:2] == ["still", hit[3]] for t in undo["do"]):
        undo["do"] = [t for t in undo["do"] if t[:2] != ["still", hit[3]]]
        undo["state"] = "open" if undo["do"] else "void"
        for g, m in undo.get("posts") or []:
            _group_outbox.append((g, "", None, {"aid": hit[1], "slot": "undo", "edit": m}))
        _group_outbox.append((None, "", None, {"refresh": hit[1]}))


def _on_again(owner, rec: dict, p: dict) -> bool:
    """They took the cancel of this swap back, and that form is on its way or in. Caller holds _req_lock."""
    ref = rec.get("ref") if p["key"] == "a" else (rec.get("partner") or {}).get("ref")
    req = next((r for r in (users.get(p["chat"]) or {}).get("requests") or [] if ref and r.get("ref") == ref), None)
    return bool(req and req.get("undoes")) and req.get("status") in ("sent", "applied", "pending", "review") and _cancel_of(req) is None


def _stale_asks(owner, aid, rec: dict) -> None:
    """"Put back" / "is X back on ...?", and they said since that they can't come that day: not asked any more. Caller holds _req_lock."""
    undo, people = rec.get("undo") or {}, {p["key"]: p for p in _swap_people(owner, rec)}
    if undo.get("state") != "open" or not isinstance(undo.get("do"), list):
        return
    off = lambda p: _on_again(owner, rec, p) or _take_halves({"take": (p["day"], p["part"])}) <= _off_halves(p, rec, True)  # noqa: E731
    left = [t for t in undo["do"] if t[0] not in ("still", "back") or t[1] not in people or not off(people[t[1]])]
    if len(left) < len(undo["do"]):
        undo.update({"do": left} if left else {"do": left, "state": "void"})
        for g, m in undo.get("posts") or []:
            _group_outbox.append((g, "", None, {"aid": aid, "slot": "undo", "edit": m}))


def _cant_take(p: dict) -> bool:
    """They said they can't come for the whole of the shift they take in a swap: it is not put on the schedule before they take that back."""
    want, u = _take_halves(p), users.get(p["chat"]) or {}
    way = [_halves(r) for r in upcoming_absences(u, limit=None) if _own(u, r, p) and any(not (b.get("fc") or {}).get("esc") for b in _nf_backs(u, r))]  # (their cancel is on its way: first that)
    return bool(want) and want <= _off_halves(p).union(*way)


@english
def _job_url(p: dict, op: str) -> str:
    u = _then(users[p["chat"]], p)
    tag = "[swap add]" if op == "add" else "[swap off]"
    day = _parse_mdy(p["day"])  # (the same words both times, whatever today is: the script takes off only the row with these words)
    return build_prefill_url(dict(_swap_view(u, p["take"][0], p["take"][1], f"{tag} from {day:%a, %b} {day.day} {_part_plain(p['part'])}"), email=""), None)


def _jobs(*states) -> list:
    """(owner, swap id, swap, person, job, _swap_people's entry) of every job. Caller holds _req_lock."""
    out = []
    for owner, u in users.items():
        for aid, rec in (u.get("approvals") or {}).items() if isinstance(u, dict) else ():
            for key, j in (rec.get("jobs") or {}).items() if isinstance(rec, dict) else ():
                if j.get("s") in states:
                    try:
                        out.append((owner, aid, rec, key, j, next((x for x in _swap_people(owner, rec) if x["key"] == key), None)))
                    except Exception:  # noqa: BLE001 -- one broken record never stops the others
                        logger.exception("A swap's record cannot be read")
    return out


def _add_asks(owner, aid, rec: dict) -> None:
    """What the coordinators are still asked for this swap, now that the volunteers may have said something new. Caller holds _req_lock."""
    if ADD_AUTO and rec.get("status") == "approved" and not rec.get("back") and (rec.get("todo") or {}).get("state") == "open":
        for p in _swap_people(owner, rec):  # asked to add somebody who said since that they can't come that day: the bot does it when they can
            if any(t[:2] == ["add", p["key"]] for t in _todo_tasks(owner, rec)) and _cant_take(p):
                no = _job(rec, p["key"]).get("no")
                _job_new(rec, p["key"], "add")
                rec["jobs"][p["key"]]["no"] = no
        says = [t[2] for t in _todo_tasks(owner, rec)]
        if NO_FORM and says != rec["todo"].setdefault("says", says):
            rec["todo"]["says"] = says
            _todo_less(owner, aid, rec)
    if NO_FORM:
        _stale_asks(owner, aid, rec)


def _add_tick() -> bool:
    """Send ONE entry that is due; hand over what nobody answered."""
    if not lease_check() or _ops_stop.is_set():
        return False
    now, due = _utcnow(), None
    with _req_lock:
        for owner, u in list(users.items()):
            for aid, rec in list((u.get("approvals") or {}).items()) if isinstance(u, dict) else ():
                if isinstance(rec, dict):
                    _on_its_own(_add_asks, owner, aid, rec)  # (one unreadable swap never stops the others)
        jobs = _jobs("wait", "sent")
        for f in [f for f in jobs if f[5] and f[4]["op"] == "drop" and f[4]["s"] == "wait" and "want" not in f[4] and _stays(f[1], f[5])]:
            jobs.remove(f)  # another swap brings them there meanwhile
            _job_over(*f[:4], False)
        leaving = [(p["chat"], *p["take"]) for *_x, j, p in jobs if p and j.get("op") == "drop"]
        for owner, aid, rec, key, j, p in jobs:
            day, at = _parse_mdy(p["take"][0]) if p else None, _when(j.get("at")) or now
            if day is None or day < _today() or p["chat"] not in users:
                del rec["jobs"][key]
            elif j["s"] == "sent":
                if now - at > (ADD_ANSWER_NEAR if (day - _today()).days <= 1 else ADD_ANSWER):
                    _job_over(owner, aid, rec, key, False, silent=True)
            elif j["op"] == "add" and _cant_take(p):
                continue
            elif not ADD_AUTO or j["op"] == "add" and j.get("no"):  # (no: the schedule has no row of theirs to copy; asking it again changes nothing)
                _job_over(owner, aid, rec, key, False)
            elif j["op"] == "add" and (p["chat"], *p["take"]) in leaving:
                continue  # another swap's entry there is being taken off: first that, then this
            elif due is None and at <= now:
                due = owner, aid, rec, key, j, p
        if due is None:
            return False
        owner, aid, rec, key, j, p = due
        try:
            url = _job_url(p, j["op"])
        except Exception:  # noqa: BLE001 -- one broken record never stops the others
            logger.exception("The new day of a swap could not be written")
            url = ""
        j.update(s="sent", at=now.isoformat(timespec="seconds"), n=int(j.get("n") or 0) + 1, **{"as": _sent_as(url)})
    save_users()  # first on disk, then sent: a restart in between never sends it twice
    with _busy():
        got = _form_submit(url) if url else "no"
    if got == "no":
        with _req_lock:
            if _job(rec, key) is j and j["s"] == "sent":
                if j["n"] >= AUTO_TRIES or not url:
                    _job_over(owner, aid, rec, key, False)
                else:
                    j.update(s="wait", at=(_utcnow() + datetime.timedelta(seconds=45)).isoformat(timespec="seconds"))
                    want = j.pop("want", None)
                    if want == "drop":
                        del rec["jobs"][key]  # nothing was sent, and it is not wanted any more
                    elif want == "add":
                        _job_new(rec, key, "add", "ok")
        save_users()
    return True


def _job_why(payload: dict) -> str:
    note = str(payload.get("note") or "").upper()
    return _why_not(payload, "add") or _name_unknown(payload) or ("They are marked off that day." if "MARKED OUT THAT DAY" in note else
                                                                 "That day is not on the schedule yet." if "NO SHIFTS THAT DAY" in note or _normalize_status(payload.get("status")) == "Pending" else "")


def _job_result(payload: dict) -> bool:
    """The flow's answer to "[swap add]" / "[swap off]"."""
    is_owner, op, rid = _phone_match(payload), payload.get("kind"), str(payload.get("rid") or "").strip()
    first, part, status = _parse_form_date(payload.get("first")), str(payload.get("part") or "").strip(), _normalize_status(payload.get("status"))
    if is_owner is None or first is None or not status or not rid:
        return False
    word = lambda *w: " ".join(" ".join(str(x or "") for x in w).lower().split())  # noqa: E731
    with _req_lock:
        jobs = _jobs("wait", "sent", "ok", "hand")
        if any(f[4].get("rid") == rid for f in jobs):
            return False  # the same answer once more
        # (no part of day in the answer: "not reported", as with every other result)
        found = [(owner, aid, rec, key, j, p) for owner, aid, rec, key, j, p in jobs
                 if p and j["op"] == op and j["s"] in ("sent", "hand") and _parse_mdy(p["take"][0]) == first and part in ("", PART_LABELS.get(p["take"][1]))
                 and _is_from(payload, is_owner, _then(users.get(p["chat"]) or {}, p), j)]
        if len(found) > 1 and payload.get("fn"):  # one phone number in a family
            found = [f for f in found if word(*f[5]["who"][:2]) == word(payload["fn"], payload.get("ln"))] or found
        if not found:
            logger.info("The answer about a swap's new day fits no swap")
            return False
        owner, aid, rec, key, j, p = min(found, key=lambda f: (f[4]["s"] != "sent", f[4]["at"]))
        j["rid"] = rid
        if status == "Pending" and op == "add" and j["s"] == "sent" and "want" not in j and (first - _today()).days > PENDING_NEAR_DAYS:
            # that month's schedule is not there yet: tried again every day until a week before, then a person does it
            j.update(s="wait", n=0, at=(_utcnow() + datetime.timedelta(days=1)).isoformat(timespec="seconds"))
        else:
            had = op == "add" and status == "NeedsReview" and _rows_changed(payload)
            if op == "add" and status == "NeedsReview" and not had and str(payload.get("note") or "").upper().replace("DATE NOT IN THIS WORKBOOK", "").strip(" +") == "":
                j["no"] = True  # (the script gives no reason when they are nowhere on that month's schedule, or nobody serves that day)
            if j["s"] == "sent" or status == "Applied" or had:
                _job_over(owner, aid, rec, key, had or status == "Applied" or status == "Pending" and op == "drop", had=had, why=_job_why(payload))
        return True


def _auto_off() -> bool:
    """SWAP_AUTO_FORM was set to 0 while approved swaps were waiting: those volunteers get the Finish button."""
    found = [(chat, u, r) for chat, u in list(users.items()) if isinstance(u, dict) for r in _approved_unsent(u) if r.get("auto")] if SIMPLE else []
    for chat, u, r in found:
        with _req_lock:
            key, hit = r.pop("auto").get("key"), _swap_appr(r)
            if hit is not None:
                hit[2]["auto"] = False
        if key:
            _group_todo_close(key, "The volunteer sends it.")
        with use_lang(lang_for(chat)):
            _approved_screen(chat, u, r)
        if hit is not None:
            _refresh_post(hit[0], hit[1], hit[2])
    if found:
        save_users()
    return bool(found)


def _auto_tick() -> bool:
    """Send ONE form that is due (two volunteers' forms never reach the schedule file at the same second)."""
    if not lease_check() or _ops_stop.is_set():
        return False
    if not SWAP_AUTO:
        return _auto_off()
    with _req_lock:
        due = _auto_due(_utcnow())
        if due is None:
            return False
        chat, u, r = due
        try:
            url = _unsent_url(u, r)
        except Exception:  # noqa: BLE001 -- one broken record never stops the others
            logger.exception("The form of an approved swap could not be written")
            url = ""
        stamp = _utcnow().isoformat(timespec="seconds")
        r["auto"] = {"s": "sent", "at": stamp, "n": int(r["auto"].get("n") or 0) + 1, "as": _sent_as(url)}
        r["status"] = "sent"  # from here on "I can come after all", not "cancelled, nothing changed"
        r["fc"] = {"asked": stamp, "claimed": stamp}  # no result in 20 minutes (5 before a shift): the coordinators are told
        hit = _swap_appr(r)
        if hit is not None:
            hit[2]["auto_sent"] = True
            hit[2].pop("undo_btn", None)
    save_users()  # first on disk, then sent: a restart in between never sends it twice
    with _busy():
        got = _form_submit(url) if url else "no"
    if got == "no":
        handed, key = r["auto"]["n"] >= AUTO_TRIES, f"form-send:{r.get('ref')}:{stamp}"
        say = _g_item(u, r, "send" if url else "mark")
        told = handed and post_group_todo(_then(u, r).get("side"), say["title"], say["lines"], key, url=url, say=say)
        with _req_lock:
            if r.get("status") == "sent" and not r.get("rid"):
                r["status"] = "opened"  # nothing was sent: cancelling is still "nothing changed"
                r.pop("fc", None)
                r["auto"]["s"] = "wait"
                if hit is not None and not any(x is not r and x.get("swap_aid") == r.get("swap_aid") and x.get("kind") == "absence" and x.get("status") != "opened"
                                               and not x.get("swap_off") for p in _swap_people(hit[0], hit[2]) for x in (users.get(p["chat"]) or {}).get("requests") or []):
                    hit[2].pop("auto_sent", None)  # (not when the other one's form went through: too late for "Undo my tap")
                if told:
                    r["auto"].update({"s": "handed", "key": key})  # waits until a coordinator taps Done there
                else:
                    if handed:
                        r.pop("auto")  # no coordinators' group: the button after all
                        if hit is not None:
                            hit[2]["auto"] = False
        if handed:
            _owner_alert("auto-form", "The bot could not send an approved swap's form by itself (3 tries). The Finish button was handed out instead.")
            if not told:
                with use_lang(lang_for(chat)):
                    _approved_screen(chat, u, r)
    if hit is not None:
        _refresh_post(hit[0], hit[1], hit[2])
    save_users()
    _flush_group_outbox()
    return True


# ---- the bot sends every form itself (Dec 26: "volunteers never see the Microsoft form") ---------------------------------
# ✅ Confirm -> "✅ Sent." -> _nf_tick sends the pre-filled form of that request -> the flow's result takes the message's place.
# On the request: nf = {"s": "ask" (✅ Confirm is on the screen) | "wait" (confirmed) | "sent", "at", "n", "mid"}. A request without
# nf (an older version's, or refused three times) has the Microsoft form's button. NO_FORM=0: every request.
NO_FORM = SIMPLE and os.environ.get("NO_FORM", "1").strip() != "0"
NF_AGAIN = datetime.timedelta(seconds=60)
_nf_lock = threading.Lock()
_S_NF_CALL = N("⚠️ <b>This may not be saved.</b> Please call a coordinator.")


def _nf_ask(r) -> bool:
    return NO_FORM and ((r or {}).get("nf") or {}).get("s") == "ask"


def _nf_said(r) -> bool:
    """They confirmed it: it is the bot's to send, or was sent."""
    return ((r or {}).get("nf") or {}).get("s") in ("wait", "sent")


def _nf_on(r) -> bool:
    """Confirmed, and no result yet."""
    return _nf_said(r) and r.get("status") == "sent" and not r.get("rid")


def _nf_backs(u: dict, rec: dict) -> list:
    """The cancels of this absence that are on their way."""
    return [x for x in u.get("requests") or [] if x.get("kind") == "back_in" and _nf_on(x) and rec.get("ref") in (x.get("cancels"), x.get("trims"))]


# Two absences may hold the same day (a trip over a day of a swap, two trips that overlap). Cancelling one of them puts all of its
# days back on the schedule, so the one that still counts is sent once more, right behind it; the volunteer reads nothing new.
# On that absence: re = {"s": "wait" | "sent" | "asked" (no answer: the coordinators look) | "ok", "at", "n", "q": [first, last, part], "rid"}.
def _mark_again(u, back: set, like=None, new: bool = False) -> None:
    """These shifts were just put (back) on the schedule. new: they had no row there before (a swap's new day). Caller holds _req_lock."""
    if not NO_FORM or not u:
        return
    for r in _live_off(u, like):
        if new and _halves(r) & back:
            r.pop("no_row", None)
        elif r.get("no_row") == _details(_then(u, r)):
            continue  # (they have no shift there: nothing was put back, and one more entry would only mail "VS OUT" to the coordinators)
        if (r.get("nf") or {}).get("s") != "wait" and _halves(r) & back:
            if (r.get("re") or {}).get("key"):  # (the post about the last time names days that may be over now)
                _group_todo_close(r["re"]["key"], "It is sent once more.")
            r["re"] = {"s": "wait", "at": _utcnow().isoformat(timespec="seconds"), "n": 0}


def _details(u: dict) -> list:
    """By what the schedule finds them."""
    return [_digits(u.get("phone"))[-10:], u.get("first_name") or "", u.get("last_name") or "", u.get("side") or ""]


def _no_shift(payload: dict, kind: str, status: str) -> bool:
    """The schedule was read, and no row was there to change: they have no shift at all on those days, or (a cancel) none that
    fits their name and phone, so a coordinator does it, and the post says on which days to leave them off."""
    note = str(payload.get("note") or "").upper()
    if status != "NeedsReview" or payload.get("rows") != 0 or "ON ROW" in note or note.startswith("NOT WRITTEN"):
        return False
    return kind == "back_in" and "AMBIGUOUS" in note or "NO MATCH" in note and not _why_not(payload, kind)


def _note_none(u, r: dict, payload: dict, status: str) -> None:
    """The schedule was read, and they have no shift on the days of this absence: r["no_row"] = the details it looked for."""
    r.pop("no_row", None)
    if (u and _no_shift(payload, "absence", status)
            and _is_from(payload, _phone_match(payload) or (lambda _u: False), _then(u, r), {"as": _details(_then(u, r))[:2]})):
        r["no_row"] = _details(_then(u, r))


@english
def _back_item(u: dict, rec: dict) -> dict:
    """"CHECK: is X back on ...?", without the days on which another absence keeps them off."""
    asked = _not_off(u, rec)
    say = _g_item(u, asked, "check")
    say["lines"] = say["lines"] + [f"Leave them off {_g_words(_rec_when(r))}." for r in _live_off(u, rec) if r.get("ref") != rec.get("trims") and _halves(r) & _halves(asked)]
    return say


@english
def _missing_item(u: dict, rec: dict) -> dict:
    """No answer about this absence: is it on the schedule? Or it certainly is not: the form was refused, and nobody sent it."""
    if not rec.get("by_you"):
        return _g_item(u, _still_away(u, rec), "check")
    say = _g_item(u, _still_away(u, rec), "mark")
    say["lines"] = ["The bot could not send the form."]
    return say


def _asked_for_nothing() -> None:
    """CHECK: is X back on Monday? -> they said since that they can't come on Monday: nobody has to look (or: leave them off that half)."""
    with _req_lock:
        for it in _gitems_open():  # its last day is over: nobody has to do anything any more
            what, _, ref = str(it.get("key") or "").partition(":")
            ref = ref.partition(":")[0] if what in ("form-missing", "pending", "by-hand", "again") else ""
            rec = next((r for r in (users.get(_ref_index.get(ref)) or {}).get("requests") or [] if ref and r.get("ref") == ref), None)
            if rec is not None and _rec_dates(rec)[1] and _rec_dates(rec)[1] < _today():
                _group_todo_close(it["key"], "That day is over.")
        _by_hand_review()
        for it in _gitems_open():
            what, _, ref = str(it.get("key") or "").partition(":")
            u = users.get(_ref_index.get(ref)) if what in ("form-missing", "pending") else None
            rec = next((r for r in (u or {}).get("requests") or [] if r.get("ref") == ref), None)
            if rec is None:
                continue
            say = _g_item(u, _saved_from(rec), "mark") if what == "pending" else _back_item(u, rec) if rec.get("kind") == "back_in" else _missing_item(u, rec)
            if rec.get("kind") != "back_in" and (rec.get("status") == "cancelled" or _coming_after_all(u, rec) or _cancel_of(rec) is not None):
                _group_todo_close(it["key"], "They can come after all.")  # ("Undo my tap" under a CHECK that is answered since)
            elif rec.get("kind") != "back_in" and rec.get("rid") and rec.get("status") == "applied":
                _group_todo_close(it["key"], "It is on the schedule now.")
            elif rec.get("kind") == "back_in" and _halves(rec) <= set().union(*(_halves(r) for r in _live_off(u, rec) if r.get("ref") != rec.get("trims"))):
                _nf_by_hand(ref, True)
                _group_todo_close(it["key"], "They can't come after all.")
            elif (say["title"], say["lines"]) != (it.get("title"), it.get("lines")):
                it.update({k: say[k] for k in ("title", "lines", "who", "short", "done", "half", "day")})
                for g, m in [p for p in it.get("posts") or [] if p and len(p) == 2 and p[1] and p[1] is not True]:
                    _group_outbox.append((g, "", None, {"gitem": it["id"], "edit": m}))


@english
def _days_over() -> None:
    """Once a minute: a day that is over needs nobody any more. A post that is only about such days closes by itself (no button,
    in no list); one that is also about later days names only those."""
    with _req_lock:
        for a_chat, a in list(users.items()):
            for aid, rec in list((a.get("approvals") or {}).items()) if isinstance(a, dict) else ():
                for slot in ("todo", "undo"):
                    cur = rec.get(slot) if isinstance(rec, dict) else None
                    if not isinstance(cur, dict) or cur.get("state") != "open" or slot == "undo" and not isinstance(cur.get("do"), list):
                        continue
                    every = _todo_all(a_chat, rec) if slot == "todo" else cur["do"]
                    over = len(every) - len(_slot_tasks(a_chat, rec, slot))
                    if not over or over == cur.get("over"):
                        continue
                    cur["over"] = over
                    if over == len(every):
                        cur["state"] = "void"
                        cur["why"] = "over"
                    for g, m in cur.get("posts") or []:
                        _group_outbox.append((g, "", None, {"aid": aid, "slot": slot, "edit": m}))
                    _group_outbox.append((None, "", None, {"refresh": aid}))
        for it in _gitems_open():
            kind, _, ref = str(it.get("key") or "").partition(":")
            ref = ref.partition(":")[0]
            u = users.get(_ref_index.get(ref))
            rec = next((r for r in (u or {}).get("requests") or [] if r.get("ref") == ref), None)
            if rec is not None and not it.get("day") and _rec_dates(rec)[0]:
                it["day"] = _rec_dates(rec)[0].isoformat()  # (posted by an older version)
            if rec is not None and kind == "form-send" and str(it.get("title")).startswith("📝 SEND"):
                it["short"] = _g_item(u, rec, "send")["short"]  # (it stays: the new day of the swap follows from it, see _close_over)
            if rec is None or kind not in ("form-missing", "by-hand", "pending", "again"):
                continue
            last = _parse_form_date(rec["re"]["q"][1]) if kind == "again" and (rec.get("re") or {}).get("q") else _rec_dates(rec)[1]
            if last is not None and last < _today():
                _group_todo_close(it["key"], "That day is over.")
            elif kind in ("pending", "again"):
                say = (_g_item(u, _saved_from(rec), "mark") if kind == "pending" else
                       _again_words(u, rec, "mark" if str(it.get("title")).startswith("📝") else "check") if (rec.get("re") or {}).get("q") else None)
                if say is not None and say["title"] != it.get("title"):
                    it.update({k: say[k] for k in ("title", "lines", "who", "short", "done", "half", "day")})
                    for g, m in [p for p in it.get("posts") or [] if p and len(p) == 2 and p[1] and p[1] is not True]:
                        _group_outbox.append((g, "", None, {"gitem": it["id"], "edit": m}))
        _asked_for_nothing()  # (the others: worded again for the days that are left)


def _again_words(u: dict, r: dict, what: str) -> dict:
    first, last, part = r["re"]["q"]
    now = _still_away(u, r)
    if first <= now.get("last", "") < last:
        last = now["last"]  # (they made it shorter since)
    return _g_item(u, dict(r, first=first, last=last, part_of_day=part), what)


def _again_ask(u: dict, r: dict, what: str) -> None:
    say = _again_words(u, r, what)
    r["re"]["key"] = f"again:{r['ref']}:{r['re']['at']}"
    _group_todo(_then(u, r).get("side"), say["title"], say["lines"], r["re"]["key"], say)


def _again_one() -> bool:
    """Send ONE absence once more (see above)."""
    now, due = _utcnow(), None
    _asked_for_nothing()
    with _req_lock:
        for u in list(users.values()):
            for r in (u.get("requests") or []) if isinstance(u, dict) else ():
                x = r.get("re") if isinstance(r, dict) else None
                if not x or x["s"] == "ok":
                    continue
                backs = [b for b in _nf_backs(u, r) if b["nf"]["s"] != "wait"]  # (a cancel that has not left yet goes behind this)
                if not any(y is r for y in _live_off(u)) and (x["s"] != "wait" or backs or not _nf_backs(u, r)):  # cancelled since
                    if x.get("key"):
                        _group_todo_close(x["key"], "It was cancelled.")
                    if _nf_backs(u, r) or x["s"] == "wait":
                        r.pop("re")
                elif x["s"] == "asked" and _halves(r) <= set().union(*(_halves(y) for y in _live_off(u, r) if y is not r and y.get("status") == "applied"
                                                                       and str((y.get("nf") or {}).get("at") or "") > x["at"])):
                    _group_todo_close(x.pop("key", ""), "It is on the schedule now.")  # (a newer absence has marked all of it)
                    x["s"] = "ok"
                elif x["s"] == "sent" and now - _when(x["at"]) > (FORM_ESCALATE_SOON if _shift_soon(r) else FORM_ESCALATE_AFTER):
                    _again_ask(u, r, "check")
                    x["s"] = "asked"
                elif x["s"] == "wait" and due is None and _when(x["at"]) <= now and all((b.get("fc") or {}).get("esc") for b in backs):
                    due = u, r, x
        if due is None:
            return False
        u, r, x = due
        first, last = _rec_dates(r)
        first, last = max(first, _today()), min([last] + [_rec_dates(b)[0] - datetime.timedelta(days=1) for b in _nf_backs(u, r) if b["nf"]["s"] != "wait"])  # (its end was cancelled, no answer)
        if last < first:
            r.pop("re")
            return True
        tmp = _swap_view(dict(_then(u, r), email=""), _fmt_date(first), "full", r.get("swap_reason") or r.get("reason") or "")
        if first == last:
            tmp["answers"].update(part_of_day=r.get("part_of_day") or PART_LABELS["full"], time_text=r.get("time_text") or "")
        else:
            tmp["answers"] = {"one_or_multiple": "Multiple days", "first_day": _fmt_date(first), "last_day": _fmt_date(last), "reason": tmp["answers"]["reason"]}
        x.update(s="sent", at=now.isoformat(timespec="seconds"), n=x["n"] + 1, q=[first.isoformat(), last.isoformat(), tmp["answers"].get("part_of_day") or ""])
        url = build_prefill_url(tmp, None)
        x["as"] = _sent_as(url)
    save_users()  # first on disk, then sent
    with _busy():
        got = _form_submit(url)
    if got == "no":
        with _req_lock:
            if r.get("re") is x and x["s"] == "sent":
                if x["n"] < AUTO_TRIES:
                    x.update(s="wait", at=(_utcnow() + NF_AGAIN).isoformat(timespec="seconds"))
                else:
                    _again_ask(u, r, "mark")
                    x["s"] = "asked"
        save_users()
    return True


def _again_result(is_owner, payload: dict, rid: str, status: str, first, last, part: str) -> bool:
    """Is this the flow's answer to an absence that was sent once more? Caller holds _req_lock."""
    word = lambda *w: " ".join(" ".join(str(x or "") for x in w).lower().split())  # noqa: E731
    for u in users.values():
        for r in u.get("requests") or []:
            x = r.get("re") or {}
            if not x:
                continue
            v = _then(u, r)  # (their name may have changed since it was sent)
            if not (_is_from(payload, is_owner, v, x) if x.get("as") else is_owner(v) and not (
                    payload.get("fn") and word(*_who(v)[:2]) != word(payload["fn"], payload.get("ln")))):
                continue
            if x.get("rid") == rid:
                return True
            if x.get("s") not in ("sent", "asked") or x.get("q", [])[:2] != [first.isoformat(), last.isoformat()] or part and x["q"][2] and part != x["q"][2]:
                continue
            if any(y is not r and _nf_on(y) and y["nf"]["s"] == "sent" and y.get("kind") == "absence" and y["nf"]["at"] < x["at"]
                   and (y.get("first"), y.get("last"), y.get("part_of_day") or "") == tuple(x["q"]) for y in u["requests"]):
                continue  # (that one went out first)
            if x.get("key"):
                _group_todo_close(x.pop("key"), "It is on the schedule now." if status == "Applied" else "The answer has arrived.")
            if (_why_not(payload, "absence") or status != "Applied" and not payload.get("rows") and _rows_changed(r)) and not any(b.get("trims") == r.get("ref") and b.get("status") != "opened" for b in u["requests"]):
                _again_ask(u, r, "mark")
                x["s"] = "asked"
            else:
                x["s"] = "ok"
                _note_none(u, r, payload, status)
                if status == "Applied" and payload.get("rows"):
                    _group_todo_close(f"by-hand:{r.get('ref')}", "It is on the schedule now.")
                if status == "Applied" and r.get("status") == "review":  # (that shift was put on the schedule only after the first try)
                    r.update(status="applied", rows=payload.get("rows"))
                    hit = _swap_appr(r)
                    if hit is not None and (hit[2].get("forms") or {}).get(hit[3], {}).get("s") == "NeedsReview":
                        hit[2]["forms"][hit[3]]["s"] = "Applied"
                        if (hit[2].get("todo") or {}).get("state") == "open":
                            _todo_less(hit[0], hit[1], hit[2])
            x["rid"] = rid
            return True
    return False


def _nf_newer(chat_id, rec: dict) -> bool:
    """Since then they said the opposite about the same day, and that is on its way: only its result is told."""
    return any(x.get("kind") != rec.get("kind") and _nf_on(x) and x.get("created", "") >= rec.get("created", "") and _covers(x, rec) and _own(users[chat_id], x, rec)
               for x in (users.get(chat_id) or {}).get("requests") or [])


def _nf_again(chat_id, data) -> bool:
    ref = str(data).rpartition(":")[2] if str(data).startswith("nf:") else None
    return bool(ref) and any(r.get("ref") == ref and _nf_said(r) for r in (users.get(chat_id) or {}).get("requests") or [])


def _nf_words(rec: dict, head: str = "") -> str:
    """The last screen's words, with another first line."""
    if rec.get("kind") == "back_in":
        what = (T("<b>Step 1 of 2:</b> cancelling your absence") if rec.get("change") else T_dyn(SWAP_CANCEL) if _of_swap(rec)
                else T("↩️ I can come after all"))
    else:
        what = T("🕕 I'll come later that day") if _comes_later(rec) else T("🤒 Can't come")
    return (head + "\n" if head else "") + f"{what}\n📅 {_esc(_rec_when(rec))}" + _name_line(rec)


def _nf_say(chat, ref, what: str) -> str:
    rec = next((r for r in (users.get(chat) or {}).get("requests") or [] if r.get("ref") == ref), None)
    if rec is None:
        raise KeyError("the request of a queued message is gone")
    if what == "left":
        return _unsent_line(rec)
    if what == "call":
        return _nf_words(rec, T_dyn(_S_NF_CALL))
    return _nf_words(rec, T("⚠️ <b>Not sent.</b> Nobody has been told yet.")) + "\n\n" + T("👉 Tap <b>✅ Confirm</b>. On the page that opens, press <b>Submit</b> at the bottom.")


def _nf_kb(rec: dict) -> dict:
    more = rec.get("change") and not rec.get("step2_started") and not rec.get("no_new")
    return kb(([[(T_dyn(REPORT_NEW), "change:new")]] if more else []) + [[_menu_btn()]])


def _nf_show(chat_id, u: dict, rec: dict, mid=None) -> None:
    """"✅ Sent.", until the result takes its place."""
    text, markup = _nf_words(rec, T("✅ <b>Sent.</b>")), _nf_kb(rec)
    if len(markup["inline_keyboard"]) > 1:
        text += "\n\n" + T("👉 Now tap <b>{button}</b>.", button=T_dyn(REPORT_NEW))
    edit_message(chat_id, mid, text, markup) if mid else send_message(chat_id, text, markup)
    _tag_last(chat_id, f"fc:{rec['ref']}")
    with _req_lock:
        rec["nf"]["mid"] = u.get("_last_mid")
        for e in u.get("_chat") or []:
            if e[0] == u.get("_last_mid"):
                e[1] = "good"  # it stays when they tap 🏠 Menu


def _nf_tap(chat_id, u: dict, ref, message_id=None) -> None:
    """✅ Confirm. It is only noted here; _nf_tick sends it (nobody waits for Microsoft)."""
    rec = next((r for r in u.get("requests") or [] if ref and r.get("ref") == ref), None)
    if _nf_said(rec):  # a second tap: never a second form
        here = message_id if message_id and message_id == u.get("_last_mid") else None  # (what became of it is on this very message)
        if _nf_on(rec):
            _nf_show(chat_id, u, rec, here)
        elif here:
            edit_markup(chat_id, here, result_markup(rec))
        else:  # (it was cancelled since: never "waiting")
            send_message(chat_id, T("That absence is already cancelled.") if rec.get("kind") == "absence" and rec.get("status") == "cancelled" else _status_line(u, rec), _menu_kb())
        return
    if rec is not None and rec.get("nf") and not NO_FORM:
        rec.pop("nf")  # (switched off meanwhile: the menu has the form's button)
    if not _nf_ask(rec) or not any(x is rec for x in unsent_forms(u)):
        first, last = _rec_dates(rec or {})
        if last is not None and (last if rec.get("kind") == "back_in" else first) < _today():
            _menu_with_note(chat_id, u, T_dyn(NOTE_PASSED))
        else:
            resend_current(chat_id, u)
        return
    stamp = _utcnow().isoformat(timespec="seconds")
    with _req_lock:
        rec.update(status="sent", created=stamp, nf={"s": "wait", "at": stamp, "n": 0})
        if rec.get("kind") == "absence" and not rec.get("undoes") and not rec.get("replaces"):
            rec["who"] = _who(u)  # (they may have corrected their name since the question came up; from here on it stays)
        rec.pop("fc", None)
    reset_answers(u)
    u.pop("_last_ref", None)
    _nf_show(chat_id, u, rec)
    if BOT_TOKEN:
        threading.Thread(target=_nf_tick, daemon=True, name="form-send").start()


def _link_now(u: dict, url: str) -> str:
    """The same answers, with the name, side and phone number they had when they confirmed it."""
    if not url or not has_profile(u):
        return url
    now = {FIELD_IDS["side"]: _choice(SIDE_LABELS[u["side"]]), FIELD_IDS["first_name"]: u["first_name"],
           FIELD_IDS["last_name"]: u["last_name"], FIELD_IDS["phone"]: u["phone"]}
    was = {k: v for k, v in urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query) if k not in ("id", "lang")}
    return url if all(was.get(k) == str(v) for k, v in now.items()) else _form_link({**was, **now})


def _again_first(rec: dict, now) -> bool:
    """This absence is being sent once more (see _mark_again): its cancel waits for that, 5 minutes at most."""
    x = rec.get("re") or {}
    return x.get("s") == "wait" or x.get("s") == "sent" and now - (_when(x.get("at")) or now) < FORM_ESCALATE_SOON


def _nf_due(now):
    """The next confirmed request to send: (chat, volunteer, request) or None. Two about the same day go in the order they
    were confirmed: the second one waits for the first one's result (5 minutes at most)."""
    for chat, u in list(users.items()):
        mine = [r for r in (u.get("requests") or []) if _nf_on(r)] if isinstance(u, dict) else []
        mine.sort(key=lambda r: r.get("created", ""))
        for i, r in enumerate(mine):
            if r["kind"] == "back_in" and any(_again_first(x, now) for x in u["requests"] if x.get("ref") in (r.get("cancels"), r.get("trims"))):
                continue  # first that absence once more, then its cancel
            if r["nf"]["s"] == "wait" and now >= (_when(r["nf"].get("at")) or now) and not any(
                    _covers(x, r) and (x["nf"]["s"] == "wait" or now - (_when(x["nf"].get("at")) or now) < FORM_ESCALATE_SOON) for x in mine[:i]):
                return chat, u, r
    return None


def _nf_tick(wait: bool = True) -> None:
    """Send what was confirmed, one form after the other. wait=False (_nf_clock): not while another thread is at it."""
    if not _nf_lock.acquire(blocking=wait):
        return
    try:
        while lease_check() and not _ops_stop.is_set() and _nf_one():
            pass
    except Exception:  # noqa: BLE001
        logger.exception("A confirmed form could not be sent")
    finally:
        _nf_lock.release()


def _nf_clock() -> None:
    """What is due again, or was confirmed just before a restart. On a thread of its own: while Microsoft is slow, messages still go out."""
    with _req_lock:
        due = _nf_due(_utcnow()) is not None or any(  # (or an absence that goes out once more: nobody else wakes it)
            isinstance(r, dict) and (r.get("re") or {}).get("s") in ("wait", "sent", "asked") for u in users.values() if isinstance(u, dict) for r in u.get("requests") or [])
    if due:
        threading.Thread(target=_nf_tick, kwargs={"wait": False}, daemon=True, name="form-send").start()


def _nf_one() -> bool:
    with _req_lock:
        due = _nf_due(_utcnow())
        if due is None:
            return _again_one()
        chat, u, r = due
        stamp, tries = _utcnow().isoformat(timespec="seconds"), int(r["nf"].get("n") or 0) + 1
        url = _on_its_own(_link_now, _then(u, r), r.get("form_url") or "") or r.get("form_url") or ""
        r["nf"].update(s="sent", at=stamp, n=tries, **{"as": _sent_as(url)})
        r["fc"] = {"asked": stamp, "claimed": stamp}  # no result in 20 minutes (5 before a shift): the coordinators are told
        r["form_url"] = url
    save_users()  # first on disk, then sent: a restart in between never sends it twice
    with _busy():
        got = _form_submit(url) if url else "no"
        if got == "no":
            with _req_lock:
                if not _nf_on(r):
                    return True
                r.pop("fc", None)
                if tries < AUTO_TRIES:
                    r["nf"].update(s="wait", at=(_utcnow() + NF_AGAIN).isoformat(timespec="seconds"))
                else:
                    mid = r.pop("nf").get("mid")
                    r.update(status="opened", refused=stamp)  # from here on like a form they open themselves; not done in an hour: the coordinators are told (_fc_due)
            if tries >= AUTO_TRIES:
                _nf_give_back(chat, r, mid, url)
    save_users()
    return True


def _nf_give_back(chat, r: dict, mid, url: str) -> None:
    """Refused three times: the Microsoft form's button after all, as a new message (they had put the phone away)."""
    _owner_alert("auto-form", "The bot could not send a volunteer's form by itself (3 tries). The volunteer got the form's button instead.")
    with _chat_turn({"message": {"chat": {"id": chat}}}):
        if mid:
            with use_lang(lang_for(chat)):
                call("editMessageText", {"chat_id": chat, "message_id": mid, "text": _tag(_nf_words(r, T("⚠️ <b>Not sent.</b>"))), "parse_mode": "HTML",
                                         "reply_markup": {"inline_keyboard": []}})  # ("✅ Sent." was not true)
        _tell(chat, {"f": "nf", "a": [chat, r["ref"], "form"]}, [[{"t": _L(N("✅ Confirm")), "url": url}]] + _L_MENU_ROW if url else {"f": "menu"},
              key=f"nf:{r['ref']}", tag=f"fc:{r['ref']}")


def _nf_result_out(chat_id, text, markup, say, ref) -> None:
    """The result of a form the bot sent: on "✅ Sent." itself while that is the newest message, else under everything."""
    with _chat_turn({"message": {"chat": {"id": chat_id}}}):  # (not between a tap of theirs and its answer)
        u = users.get(chat_id) or {}
        mid = (u.get("_tags") or {}).get(f"fc:{ref}")
        with _req_lock:
            queued = any(i.get("chat") == chat_id for i in _group_pending) or any(i and i[0] == chat_id for i in _group_outbox)
        if not mid or mid != u.get("_last_mid") or queued or getattr(_out, "box", None) is not None:
            _result_out(chat_id, text, markup, say, ref)
            return
        box = _out.box = {"chat": chat_id, "ok": 0, "bad": 0, "edited": set(), "mid": mid, "was": mid}
        try:
            _result_out(chat_id, text, markup, say, ref, keep=mid)
        finally:
            _out.box = None
        if mid not in box["edited"]:
            _delete_message(chat_id, mid, done=True)


def _nf_by_hand(ref, done: bool) -> None:
    """CHECK: is X off Monday? -> Done: it is on the schedule, although no result ever came: now it is in My absences.
    CHECK: is X back on? -> Done: now it is not there any more. done=False: "Undo my tap"."""
    with _req_lock:
        reqs = (users.get(_ref_index.get(ref)) or {}).get("requests") or []
        rec = next((r for r in reqs if r.get("ref") == ref), None)
        if not _nf_on(rec):
            return
        rec.pop("hand", None)
        if done:
            rec["hand"] = True
        gone = next((r for r in reqs if rec.get("kind") == "back_in" and r.get("ref") in (rec.get("cancels"), rec.get("trims"))), None)
        if gone is None:
            return
        if not done and rec.get("hand_was"):
            gone.clear()
            gone.update(rec.pop("hand_was"))
        elif done and gone.get("status") != "cancelled":
            rec["hand_was"] = dict(gone)
            if rec.get("trims"):
                _trim_absence(reqs, {**rec, "status": "applied"})
            else:
                gone["status"] = "cancelled"


def _swap_by_hand(a_chat, rec: dict, tasks, done: bool) -> None:
    """The same for a swap's "CHECK: is X back on ...?". Caller holds _req_lock."""
    for p in _swap_people(a_chat, rec):
        if not any(t[0] in ("back", "still") and t[1] == p["key"] for t in tasks or []):
            continue
        ref = rec.get("ref") if p["key"] == "a" else (rec.get("partner") or {}).get("ref")
        back = next((x for x in (users.get(p["chat"]) or {}).get("requests") or [] if ref and x.get("cancels") == ref and _nf_on(x)), None)
        if back is not None:
            _nf_by_hand(back["ref"], done)


def _hold_tick() -> None:
    if not lease_check() or _ops_stop.is_set():
        return  # (another copy of the bot is the live one)
    now = _utcnow()
    for chat_id, u in list(users.items()):
        held = u.get("_held_tap") if isinstance(u, dict) else None
        at = _when(held.get("at")) if isinstance(held, dict) else None
        if held is None or (at is not None and now - at < datetime.timedelta(seconds=HOLD_SECONDS)):
            continue
        try:
            with _chat_turn({"message": {"chat": {"id": chat_id}}}):
                if u.get("_held_tap") is held:
                    _hold_do(chat_id, u)
            _sweep_all_forms()
            save_users()
        except Exception:  # noqa: BLE001 -- one volunteer's cancel never stops the clock
            logger.exception("A cancelled swap could not be passed on")


def swap_stop_ask(chat_id, u, value) -> None:
    """'❌ Cancel this swap' always asks first. value is the button that does
    it (swdrop / swcancel / trade:cancel / trade:out), or 'keep'."""
    if SIMPLE and value.partition(":")[0] == "undo":
        _hold_undo(chat_id, u, value.partition(":")[2])
        return
    if value.partition(":")[0] == "keep":
        what = value.partition(":")[2].split(":")
        found = _find_trade(what[-1]) if what[0] == "trade" else None
        aid = (found[2].get("aid") if found else None) if what[0] == "trade" else what[-1]
        ready = next((r for r in _approved_unsent(u) if aid and r.get("swap_aid") == aid), None)
        if ready is not None and not str(u.get("step") or "").startswith("swap_"):
            _approved_screen(chat_id, u, ready)  # a slip on Cancel must not cost them ✅ Finish
            return
        send_message(chat_id, T("OK, your swap is kept. Nothing was changed."), kb([[_menu_btn()]]))
        if found or aid:
            _tag_last(chat_id, f"sw:{what[-1]}" if found else _sw_tag(aid, _appr_of(aid)))
        if str(u.get("step") or "").startswith("swap_"):
            _swap_reask(chat_id, u)
        else:
            _reshow_offer(chat_id, u)
        return
    kind, _, rest = value.partition(":")
    if kind == "swgo":  # "✅ Finish" of a swap from before the bot sent the forms: the tap itself set it going (_adopt_old_swaps)
        ready = next((r for r in _approved_unsent(u) if r.get("swap_aid") == rest), None)
        if ready is None:
            _menu_with_note(chat_id, u, T("That swap was already sent or cancelled."))
        else:
            _approved_screen(chat_id, u, ready)
        return
    if SIMPLE:
        # One tap, nobody has to agree (owner, Dec 25), and one tap to undo it. "Cancel this swap?" is asked only when
        # another volunteer would be messaged at once: a slip of the thumb cannot take that back (Dec 26).
        appr = (u.get("approvals") or {}).get(rest) if kind == "swdrop" else None
        asked = _find_trade(rest.partition(":")[2]) if kind == "trade" else None
        if kind in ("swdrop", "trade") and _stop_late(chat_id, u, rest if kind == "swdrop" else (asked[2] if asked else {}).get("aid")):
            return  # (an older message: the swap was approved meanwhile)
        if kind == "swcancel" and not any(r.get("swap_aid") == rest for r in _approved_unsent(u)) and _stop_late(chat_id, u, rest):
            return  # (the bot sent the form in the meantime: "I can come after all")
        if kind == "swdrop" and not (appr or {}).get("partner"):
            withdraw_swap(chat_id, u, rest)
            return
        if kind == "trade" and rest.startswith("cancel:") and not (asked and _is_chat_id(asked[2].get("to"))):
            handle_swap_callback(chat_id, u, "trade", rest)
            return
        if kind == "swcancel" and not any(r.get("swap_aid") == rest and r.get("partner_chat") is not None for r in u.get("requests") or []):
            cancel_approved_swap(chat_id, u, rest)
            return
        # Another volunteer is in it: done at once here, passed on a moment later (_hold).
        shift, step = None, str(u.get("step") or "")
        if kind == "swdrop" and (appr or {}).get("status") == "pending":
            shift = appr["give_day"], appr["give_part"]
        elif kind == "trade" and rest.startswith("cancel:") and asked and asked[0] == chat_id and asked[2].get("status") in ("open", "agreed"):
            shift = asked[2]["give_day"], asked[2]["give_part"]
        elif kind == "trade" and rest.startswith("out:") and asked and asked[2].get("status") == "agreed" and asked[2].get("with") == chat_id:
            shift = asked[2]["want_day"], asked[2]["want_part"]
        elif kind == "swcancel":
            mine = next((r for r in _approved_unsent(u) if r.get("swap_aid") == rest), None)
            shift = (mine.get("single_day"), _part_of(mine)) if mine else None
        if shift is None or step.startswith("swap_") or step == "trade_answer":  # (closed already, or in the way of what they are doing)
            {"swdrop": withdraw_swap, "swcancel": cancel_approved_swap}[kind](chat_id, u, rest) if kind in ("swdrop", "swcancel") else (
                handle_swap_callback(chat_id, u, "trade", rest) if kind == "trade" else _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON)))
            return
        _hold(chat_id, u, value, _T_come(T_dyn(_S_CANCELLED), chat_id, *shift))
        return
    what, change = "", []
    with _req_lock:
        if kind == "swdrop":
            rec = (u.get("approvals") or {}).get(rest)
            what = _my_short(chat_id, rec, "a") if rec else ""
        elif kind == "swcancel":
            r = next((x for x in u.get("requests") or [] if x.get("swap_aid") == rest and x.get("kind") == "absence"), None)
            hit = _swap_appr(r) if r else None
            what = _my_short(hit[0], hit[2], hit[3]) if hit else (_esc(_req_shift(r)) if r else "")
        elif kind == "who" and u.get("step") == "swap_who" and _swap_ready(u.get("_swap") or {}):
            sw = u["_swap"]
            what = _esc(_short_swap((sw["give_day"], sw["give_part"]), (sw["want_day"], sw["want_part"])))
            value = "swwho:cancel"
        elif kind == "trade" and rest.startswith(("cancel:", "out:")):
            found = _find_trade(rest.partition(":")[2])
            if found and found[2].get("give_day"):
                t = found[2]
                mine, theirs = (t["give_day"], t["give_part"]), (t.get("want_day"), t.get("want_part"))
                what = _esc(_short_swap(mine, theirs) if rest.startswith("cancel:") else _short_swap(theirs, mine))
                if rest.startswith("cancel:") and found[0] == chat_id and _trade_open(t):
                    change = [[(T_dyn(SWAP_CHANGE), f"trade:change:{rest.partition(':')[2]}")]]  # maybe only the WHO is wrong
        else:
            kind = ""
    if not kind:
        _say_then_menu(chat_id, u, T_dyn(_STALE_BUTTON))
        return
    send_message(chat_id, T("<b>Cancel this swap?</b>") + (f"\n{what}" if what else ""),
                 kb([[(T("❌ Yes, cancel it"), value), (T("No, keep it"), "swstop:keep")]] + change))


@english
def _todo_line(group, msg_id, tail: str, at_text, since: bool = False) -> str:
    """One line of the list of open items: a link to the post (supergroups),
    else the time it was posted. since adds '· waiting since <day>'."""
    at = _when(at_text)
    local = _coord_local(at) if at else None
    if since and local:
        tail += f" · waiting since {_nice(local.date())}"
    gid = str(group)
    if gid.startswith("-100") and msg_id and msg_id is not True:
        return f'• <a href="https://t.me/c/{gid[4:]}/{msg_id}">{tail}</a>'
    stamp = local.strftime("%a %I:%M %p").replace(" 0", " ") if local else ""
    return f"• {tail}" + (f" <i>(posted {stamp})</i>" if stamp else "")


def _ask_days(rec: dict) -> list:
    """The days of a swap that waits for a coordinator: over as soon as one of them is (nobody can come on a day that is over)."""
    partner = rec.get("partner") or {}
    return [x for x in (rec.get("give_day"), partner.get("day") or SIMPLE and rec.get("want_day")) if x]


def _open_items(group, kind: str = "todo") -> tuple:
    """What still needs a coordinator in this group, oldest first:
    (needs an answer, add to the schedule, undo on the schedule) as lists of
    (time, message id, one-line text, approval record)."""
    wait, add, undo = [], [], []
    group = _gid(group)
    with _req_lock:
        for a_chat, a in list(users.items()):
            for aid, rec in (a.get("approvals") or {}).items():
                posts = {_gid(g): m for g, m in _posts(rec)}
                if group not in posts:
                    continue
                tail = _swap_tail(a_chat, rec)
                if rec.get("status") == "pending" and _dates_ok(*_ask_days(rec)):
                    wait.append((rec.get("since") or rec.get("created") or "", posts[group], tail, rec))
                for slot, box in (("todo", add), ("undo", undo)):
                    cur = rec.get(slot) or {}
                    if cur.get("state") == "open" and _slot_listed(a_chat, rec, slot, kind):
                        msg = next((m for g, m in cur.get("posts") or [] if _gid(g) == group), posts[group])
                        box.append((cur.get("at") or "", msg, tail, rec))
    return tuple(sorted(box, key=lambda x: x[0]) for box in (wait, add, undo))


@english
def todo_message(group, kind: str = "todo") -> str:
    """ONE message with everything that still needs a coordinator.
    kind: 'todo' (asked for), 'reminder' (3 hours without an answer or
    without Done), 'urgent' (a swap for today / tomorrow nobody answered),
    'daily' (the morning summary) or 'private' (the same list, sent to a
    coordinator's own chat). r5 group: the TO DOs of the group that are not
    swaps (post_group_todo) are listed too; the Show buttons are todo_markup()."""
    group = _gid(group)
    if SIMPLE:
        n = len(_show_entries(group, kind))
        if not n:
            return "✅ Nothing to do."
        soon = sum(1 for x in _open_items(group, kind)[0] if _swap_soon(x[3])) if kind == "urgent" else 0
        mark = {"daily": "☀️", "reminder": "⏰", "urgent": "⏰"}.get(kind, "📋")
        return f"{mark} <b>{n} TO DO{f', {soon} for today or tomorrow' if soon else ''}. Tap {'it' if n == 1 else 'one'}.</b>"
    wait, add, undo = _open_items(group)
    other = _open_gitems(group)
    if not (wait or add or undo or other):
        return "✅ Nothing is waiting."
    n, m = len(wait), len(add) + len(undo) + len(other)
    soon = sum(1 for x in wait if _swap_soon(x[3]))
    if kind == "urgent" and soon:
        out = [f"⏰ <b>REMINDER · {soon} swap{'s' if soon != 1 else ''} for today or tomorrow still need{'s' if soon == 1 else ''} "
               "an answer</b>"]
    elif kind in ("reminder", "urgent") and n:
        out = [f"🔔 <b>REMINDER · {n} swap{'s are' if n != 1 else ' is'} waiting for an answer</b>"]
    elif kind in ("reminder", "urgent"):
        out = [f"🔔 <b>REMINDER · {m} TO DO{'s are' if m != 1 else ' is'} waiting for Done</b>"]
    elif kind == "daily":
        out = [f"☀️ <b>DAILY SUMMARY · {_nice(_coord_local(_utcnow()).date())}</b>"]
    elif kind == "private":
        out = [f"🔔 <b>FOR YOU AS A COORDINATOR · {n + m} waiting in the coordinators' group</b>"]
    else:
        out = ["📋 <b>WAITING FOR A COORDINATOR</b>"]
    left = TODO_LIST_MAX
    for title, box in (("🟡 <b>Needs an answer", wait), ("📝 <b>Add to the schedule", add),
                       ("⚠️ <b>Undo on the schedule", undo), ("📝 <b>To do by hand", other)):
        if not box:
            continue
        out.append(f"{title} ({len(box)})</b>")
        out += [_todo_line(group, msg, tail, at, since=kind == "daily") for at, msg, tail, _rec in box[:max(left, 0)]]
        if len(box) > max(left, 0):
            out.append(f"… and {len(box) - max(left, 0)} more")
        left -= len(box)
    if kind == "private":
        out.append("<i>Please open the coordinators' group to answer. Send /todo there to get the buttons.</i>")
    elif str(group).startswith("-100"):
        out.append("<i>Tap a line to open its post.</i>")
    return "\n".join(out)


@english
def handle_group_text(chat_id, text, message=None) -> bool:
    """Text typed in a group. Only /todo (the list of open items) and /help
    are answered, and only in a coordinators' group; everything else is
    ignored silently. r5 group: a command addressed to ANOTHER bot is not
    ours; and the first plain message the bot is shown proves that it can
    read plain words in this group (privacy mode off, or the bot is an
    admin) -- only then does /help mention the plain word."""
    chat_id = _gid(chat_id)
    raw = str(text or "").strip()
    if not raw or chat_id not in _coord_groups():
        return False
    head = raw.split()[0]
    if head.startswith("/"):
        to = head.partition("@")[2]
        mine = BOT_USERNAME or _bot_username_cache.get("name") or ""
        if to and mine and to.lower() != mine.lower():
            return False  # /todo@AnotherBot
    else:
        _plain_seen(chat_id, raw, message)
    word = " ".join(raw.split("@")[0].strip().lower().split())
    if word == "/help":
        send_message(chat_id, _group_help(chat_id))
        return True
    if word not in _TODO_WORDS:
        return False
    send_message(chat_id, todo_message(chat_id), todo_markup(chat_id))
    return True


def _ring_one(group, kind: str, mention: str) -> bool:
    """v4.4: a reminder about one item is that item itself: one tap less. False: more than one, or it could not be sent."""
    wait, add, _undo = _open_items(group, kind)
    found = [("post", x[3]) for x in wait] + [("todo", x[3]) for x in add]
    if len(found) != 1:
        return False
    with _req_lock:
        aid = next((k for a in users.values() for k, rec in (a.get("approvals") or {}).items() if rec is found[0][1]), None)
    return bool(aid and _show_swap(group, aid, ring=found[0][0], mention=mention))


@english
def coord_tick() -> bool:
    """The cheap periodic check (once a minute): take away an Undo button
    after 10 minutes, the TO DO of a two-person swap with one form missing,
    one nudge to that volunteer, ONE combined reminder per group for posts
    nobody answered in 3 hours, and ONE daily summary per group. Everything
    it needs is in the saved state, so it carries on after a restart. True
    when something changed (the caller saves).

    r5 group: also a TO DO nobody marked Done in 3 hours is reminded; a swap
    for today / tomorrow that nobody answered gets ONE more reminder (and the
    owner is alerted); every reminder and summary carries Show buttons, is
    sent to each SWAP_APPROVERS coordinator privately and mentions them in
    the group (once a day each); and the volunteers are told the truth in
    time (_coord_tick_people)."""
    if not SWAP_ENABLED:
        return False
    now, quiet = _utcnow(), _quiet_hours()
    local = _coord_local(now)
    today = local.date().isoformat()
    stamp = now.isoformat(timespec="seconds")
    summary_at = local.replace(hour=max(SWAP_DAILY_SUMMARY_HOUR, 0) % 24, minute=0, second=0, microsecond=0)
    changed, refresh, nudges, last_rem, due, groups, summed, urgent = False, [], [], {}, {}, set(), {}, {}
    try:
        changed = _coord_tick_people(now, quiet, local)  # r5 group: expiry, kept swaps, the truth for the volunteers
    except Exception:  # noqa: BLE001 -- never in the way of the coordinators' reminders
        logger.exception("The volunteers' notices of the coordinator check failed")

    def seen(group, mark):
        if mark is not None and (group not in last_rem or mark > last_rem[group]):
            last_rem[group] = mark

    if SIMPLE:
        _on_its_own(_pin_form_groups)
        _on_its_own(_days_over)
    with _req_lock:
        for a_chat, a in list(users.items()):
            for aid, rec in (a.get("approvals") or {}).items():
                if rec.get("undo_btn") and not _undo_open(rec):
                    rec.pop("undo_btn", None)  # the 10 minutes are over: take the button away
                    refresh.append((a_chat, aid, rec))
                    changed = True
                for slot in ("todo", "undo") if SIMPLE else ():
                    cur = rec.get(slot) or {}
                    if cur.get("by_id") is not None and _done_undo(cur, "x") == _NO_BUTTONS:
                        cur.pop("by_id")
                        for g, m in cur.get("posts") or []:
                            _group_outbox.append((g, "", None, {"aid": aid, "slot": slot, "edit": m}))
                        changed = True
                forms = rec.get("forms") or {}
                first_form = _when(rec.get("forms_at"))
                if (rec.get("status") == "approved" and rec.get("partner") and len(forms) == 1 and not rec.get("back")
                        and first_form is not None):
                    near = _swap_near(rec, local)  # (S6) a swap for today / tomorrow cannot wait 24 hours
                    # (v4.4: the bot sends the other form too, or the group has it to send: that comes back, or asks, by itself)
                    ours = SIMPLE and any(r.get("swap_aid") == aid and r.get("auto") and not r.get("swap_off") for p in _swap_people(a_chat, rec)
                                          if p["key"] not in forms for r in (users.get(p["chat"]) or {}).get("requests") or [])
                    if now - first_form >= (URGENT_AFTER if near else TRADE_TODO_AFTER) and not rec.get("todo") and not ours:
                        _slot_open(a_chat, aid, rec, "todo")
                        refresh.append((a_chat, aid, rec))
                        changed = True
                    if now - first_form >= (URGENT_AFTER if near else NUDGE_AFTER) and not rec.get("nudged") and not quiet:
                        rec["nudged"] = True
                        changed = True
                        people = _swap_people(a_chat, rec)
                        sent = next(p for p in people if p["key"] in forms)
                        late = next(p for p in people if p["key"] not in forms)
                        late_user = users.get(late["chat"]) or {}
                        mine = next((r for r in _approved_unsent(late_user) if r.get("swap_aid") == aid), None)
                        if mine is not None and not mine.get("auto") and not (SIMPLE and (mine.get("fc") or {}).get("asked")):  # (simple: reminded once already)
                            if SIMPLE:
                                mine.setdefault("fc", {})["asked"] = now.isoformat(timespec="seconds")
                            nudges.append((late["chat"], str(sent["name"]).split(" ")[0], _unsent_url(late_user, mine), aid,
                                           sent["chat"], str(late["name"]).split(" ")[0], late, _sw_tag(aid, rec)))
                partner = rec.get("partner") or {}
                asked = _when(rec.get("since") or rec.get("created"))
                for group, _msg in _posts(rec):
                    group = _gid(group)
                    groups.add(group)
                    rem = _when(rec.get("rem_at"))
                    seen(group, rem)
                    if str(rec.get("sum_day") or "") > summed.get(group, ""):
                        summed[group] = rec["sum_day"]
                    live = rec.get("status") == "pending" and asked is not None and _dates_ok(*_ask_days(rec))
                    if live and rem is None and now - asked >= REMIND_AFTER:
                        due.setdefault(group, []).append(rec)
                    if live and not rec.get("urg_at") and now - asked >= URGENT_AFTER and _swap_urgent(rec, local):
                        urgent.setdefault(group, []).append(rec)
                    for slot in ("todo", "undo"):  # r5 group: a TO DO nobody marked Done is reminded too
                        cur = rec.get(slot) if isinstance(rec.get(slot), dict) else {}
                        seen(group, _when(cur.get("rem_at")))
                        opened = _when(cur.get("at"))
                        if SIMPLE and not (cur.get("state") == "open" and _slot_listed(a_chat, rec, slot, "reminder")):
                            continue  # (everything else waits for the morning's list)
                        if (cur.get("state") == "open" and not cur.get("rem_at") and opened is not None
                                and now - opened >= REMIND_AFTER):
                            due.setdefault(group, []).append(cur)
        for ident, it in list(_cs("items").items()) if SIMPLE else ():
            if isinstance(it, dict) and it.get("by_id") is not None and _done_undo(it, "x") == _NO_BUTTONS:
                it.pop("by_id")
                for g, m in [x for x in it.get("posts") or [] if x and len(x) == 2 and x[1] and x[1] is not True]:
                    _queue_message(g, "", None, gitem=ident, edit=m)
                changed = True
        for it in _gitems_open():  # r5 group: the group's TO DOs that are not swaps (post_group_todo)
            for group in it.get("groups") or []:
                group = _gid(group)
                groups.add(group)
                seen(group, _when(it.get("rem_at")))
                if str(it.get("sum_day") or "") > summed.get(group, ""):
                    summed[group] = it["sum_day"]
                opened = _when(it.get("at"))
                if not SIMPLE and not it.get("rem_at") and opened is not None and now - opened >= REMIND_AFTER:
                    due.setdefault(group, []).append(it)
    for a_chat, aid, rec in refresh:
        _refresh_post(a_chat, aid, rec)
    for chat, first, url, aid, sent_chat, late_first, late, tag in nudges:
        if SIMPLE:
            _tell(chat, [_L(N("⏰ <b>{name} has finished.</b> Now you: {shift}"), name=_esc(first), shift=_L_shift(late["day"], late["part"])),
                         "\n", _L(_FINISH_HOW)], {"f": "form", "a": [url, aid]}, key=f"nudge:{aid}:{chat}", quiet=True, tag=tag)
            continue
        # (kept and retried if Telegram refuses it; worded for the volunteer it goes to when it goes out)
        _tell(chat, _L(N("{name} has sent their form. Yours is still waiting. 👉"), name=_esc(first)),
              {"f": "form", "a": [url, aid]}, key=f"nudge:{aid}:{chat}", quiet=True)
        if sent_chat in users:
            # (S6) the one whose form is in believes the swap is done: it is not, until the other form arrives
            _tell(sent_chat, _L(N("⏳ I have not had {name}'s form yet, so the swap is not complete. I have reminded them. "
                                  "If it is urgent, please call a coordinator."), name=_esc(late_first)),
                  _L_MENU_ROW, key=f"half:{aid}:{sent_chat}", quiet=True)
    for group in sorted(groups, key=str):
        if quiet:
            break
        open_now = [x for box in _open_items(group, "daily") for x in box] + _open_gitems(group)
        said = _when(_cs("said").get(str(group)))
        kind = None
        if (0 <= SWAP_DAILY_SUMMARY_HOUR <= local.hour and summed.get(group, "") < today
                and any((_when(x[0]) or now) < summary_at for x in open_now)):
            # The daily summary: once per group per calendar day, also when the bot was down at 8:00.
            # (Nothing was open at 8:00 = no summary that day: a swap posted later is its own notice.)
            kind = "daily"
        elif 0 <= local.hour < SWAP_DAILY_SUMMARY_HOUR:
            pass  # early morning: the daily summary is about to list everything
        elif group in due and not (group in last_rem and now - last_rem[group] < REMIND_AFTER):
            kind = "reminder"  # never more than one reminder per group in 3 hours
        if kind is None and group in urgent and (said is None or now - said >= URGENT_AFTER):
            kind = "urgent"  # ...except ONE more for a swap whose shift is today / tomorrow
        if kind is None:
            continue
        mention = _approver_mentions(today)
        text = todo_message(group, kind) + (f"\n{mention}" if mention else "")
        if kind == "daily":
            # (the group cannot be reached: the summary waits in the queue and is tried again with
            #  back-off, listing what is open THEN; it is never sent twice for one day)
            _tell(group, {"f": "todo", "a": [group, "daily"] + ([mention] if mention else [])}, {"f": "todo", "a": [group, "daily"]},
                  key=f"daily:{group}:{today}", text=text, markup=todo_markup(group, "daily"),
                  replaces=f"daily:{group}:", quiet=True)
        elif SIMPLE and _ring_one(group, kind, mention):
            pass  # one item: it came again itself, with its buttons
        else:
            tag = "rem" if kind == "reminder" else "urg"
            _tell(group, {"f": "todo", "a": [group, kind] + ([mention] if mention else [])}, {"f": "todo", "a": [group, kind]},
                  key=f"{tag}:{group}:{now.isoformat(timespec='minutes')}", text=text, markup=todo_markup(group, kind),
                  replaces=f"{tag}:{group}:", quiet=True)
        with _req_lock:
            _cs("said")[str(group)] = stamp
            if kind == "daily":
                for rec in [x[3] for x in open_now]:
                    rec["sum_day"] = today
                    _mark_listed(rec, stamp)  # it was just listed
            else:
                for rec in due.get(group, []):
                    rec["rem_at"] = stamp
            if kind == "urgent":
                for rec in urgent.get(group, []):
                    rec["urg_at"] = stamp
                    rec.setdefault("rem_at", stamp)
        if kind == "urgent":
            _alert_owner("swap-unanswered", f"{len(urgent[group])} swap(s) for today or tomorrow have had no answer from a "
                                            "coordinator. Please look at the coordinators' group.")
        _dm_approvers(group, now)
        changed = True
    try:
        changed = trade_tick() or changed  # swap direct: the reminder to the asked volunteer, the notice to the asker
    except Exception:  # noqa: BLE001 -- never in the way of the coordinators' reminders
        logger.exception("Swap question reminders failed")
    if changed or _group_outbox or (_group_pending and _outbox_due(now)):
        _flush_group_outbox()
    return changed


# --------------------------------------------------------------------------
# Round 5 -- the coordinators' group in the real world (reality audit B).
#
# 1. Telegram turns a basic group into a supergroup the first time somebody
#    touches a setting: the group gets a NEW id and its old messages belong
#    to a chat that no longer exists. The bot learns of it three ways (the
#    service message migrate_to_chat_id / migrate_from_chat_id, the 400
#    answer with parameters.migrate_to_chat_id, a configured id that is
#    stale after a restart) and handles all three the same way
#    (_group_moved): old id -> new id is saved, every send resolves through
#    it (_gcall / _gid), and every open item is posted AGAIN in the new chat
#    with live buttons, once.
# 2. A post that was deleted or is 50 posts up is never a dead end: /todo,
#    the reminder and the daily summary carry one Show button per open item
#    that sends the item again with live buttons (todo_markup, _show_swap).
# 3. People mute groups: the reminder and the summary also go to each
#    SWAP_APPROVERS coordinator privately and mention them in the group.
# 4. The group's other TO DOs (not swaps): post_group_todo / close_group_todo.
# What must survive a restart is in _coord, saved in the state file under
# the reserved key "_coord" (a build without it keeps it aside, untouched).
# --------------------------------------------------------------------------
_COORD_KEY = "_coord"
_coord: dict = {}
ANON_ADMIN_ID = 1087968824          # "GroupAnonymousBot": what Telegram puts in `from` for an anonymous admin
URGENT_AFTER = datetime.timedelta(hours=1)        # a swap for today / tomorrow: ONE more reminder after this long
DONE_TRUTH_AFTER = datetime.timedelta(hours=24)   # nobody tapped Done: the volunteer is told "not confirmed yet"
DM_RETRY = datetime.timedelta(hours=24)           # a coordinator who has not started the bot: tried again this often
HELD_RETRY = datetime.timedelta(minutes=10)       # a swap the group refused: posted again this often
GITEM_KEEP = datetime.timedelta(days=14)          # a finished TO DO of the group is forgotten after this long
EVE_HOUR, URGENT_NOON = 18, 12                    # local hours: "the evening before", "midday the day before"
POST_WAIT_MAX = 5                                 # a 429 that asks for at most this many seconds is waited out
SHOW_MAX = 8                                      # Show buttons under one list (then "More")
try:
    SWAP_APPROVAL_THREAD = int(os.environ.get("SWAP_APPROVAL_THREAD", "").strip() or 0) or None  # a topic of a forum group
except ValueError:
    SWAP_APPROVAL_THREAD = None


def _alert_owner(key, text) -> None:
    """One plain line for the owner (r5 ops owns alert_owner; without it: the log)."""
    try:
        fn = globals().get("alert_owner")
        if callable(fn):
            fn(key, text)
        else:
            logger.error("OWNER ALERT (%s): %s", key, text)
    except Exception:  # noqa: BLE001 -- an alert must never be in the way
        logger.exception("The owner alert failed")


def _cs(name: str) -> dict:
    """One book of the coordinators' saved state (made when first used)."""
    box = _coord.get(name)
    if not isinstance(box, dict):
        box = _coord[name] = {}
    return box


def _coord_adopt(saved) -> None:
    """load_users: the saved book replaces the one in memory; a group id the
    environment still has from before an upgrade is brought up to date."""
    with _req_lock:
        _coord.clear()
        if isinstance(saved, dict):
            _coord.update(saved)
        for side, gid in list(SWAP_APPROVAL_CHATS.items()):
            SWAP_APPROVAL_CHATS[side] = _gid(gid)


def _gid(chat):
    """The id a group has NOW (Telegram gave it a new one when it upgraded it)."""
    moved = _coord.get("moved")
    if not isinstance(moved, dict) or not moved:
        return chat
    for _ in range(5):
        new = moved.get(str(chat))
        if isinstance(new, bool) or not isinstance(new, int) or new == chat:
            break
        chat = new
    return chat


def _coord_groups() -> set:
    return {_gid(g) for g in SWAP_APPROVAL_CHATS.values() if g is not None}


def _retry_after(result) -> "int | None":
    """Seconds Telegram asks to wait (429), else None."""
    if not isinstance(result, dict) or result.get("ok") or result.get("error_code") != 429:
        return None
    try:
        return max(int((result.get("parameters") or {}).get("retry_after") or 0), 1)
    except (TypeError, ValueError):
        return 1


def _edit_retry(result) -> bool:
    """An edit that was not made and may be made later: Telegram had no time
    (429), is in trouble (5xx) or did not answer. A 400 ('message to edit not
    found', 'message is not modified') is final."""
    if isinstance(result, dict) and result.get("ok"):
        return False
    if not isinstance(result, dict) or not result:
        return True
    code = result.get("error_code")
    return isinstance(code, int) and (code == 429 or code >= 500)


def _refused_for_good(result) -> bool:
    """Telegram's answer to a group post says that trying again in a few
    minutes cannot help: the bot was removed (403), has no right to write,
    the chat or the topic is gone (400)."""
    return isinstance(result, dict) and result.get("error_code") in (400, 401, 403, 404)


def _gcall(method: str, payload: dict) -> dict:
    """call() for anything that may go to a group. A group that Telegram
    upgraded is addressed by its new id; the 'upgraded' answer is followed
    once (and remembered: _group_moved); a message id of the old group is
    never used in the new one; SWAP_APPROVAL_THREAD puts the coordinators'
    posts into that topic. A private chat: exactly call()."""
    chat = payload.get("chat_id")
    if isinstance(chat, bool) or not isinstance(chat, int) or chat >= 0:
        return call(method, payload) or {}
    now_id = _gid(chat)
    if now_id != chat:
        if "message_id" in payload:
            return {"ok": False, "error_code": 400, "description": "Bad Request: that message stayed in the old group"}
        payload = {k: v for k, v in payload.items() if k not in ("reply_to_message_id", "allow_sending_without_reply")}
        payload["chat_id"] = now_id
    if method == "sendMessage" and SWAP_APPROVAL_THREAD and "message_thread_id" not in payload and now_id in _coord_groups():
        payload = dict(payload, message_thread_id=SWAP_APPROVAL_THREAD)
    result = call(method, payload) or {}
    to = (result.get("parameters") or {}).get("migrate_to_chat_id") if isinstance(result.get("parameters"), dict) else None
    if not result.get("ok") and isinstance(to, int) and not isinstance(to, bool) and to != now_id:
        _group_moved(now_id, to, force=True)
        if "message_id" in payload:
            return result
        payload = {k: v for k, v in payload.items() if k not in ("reply_to_message_id", "allow_sending_without_reply")}
        payload["chat_id"] = now_id = to
        result = call(method, payload) or {}
    if method == "sendMessage":
        _group_health(now_id, result)
    return result


def _group_health(group, result) -> None:
    """Remember whether a coordinators' group takes the bot's messages."""
    if group not in _coord_groups():
        return
    if result.get("ok"):
        if str(group) in (_coord.get("down") or {}):
            _group_up(group, retry=False)
    elif _refused_for_good(result):
        _group_down(group, "Telegram refuses the bot's messages there")


def _group_down(group, why: str) -> None:
    with _req_lock:
        book = _cs("down")
        new = str(group) not in book
        book.setdefault(str(group), {"at": _utcnow().isoformat(timespec="seconds"), "why": why})
    if new:
        logger.error("The coordinators' group cannot be reached (%s)", why)
    _alert_owner("group-unreachable", f"The bot cannot post in the coordinators' group ({why}). Swaps are kept and NOT posted; "
                                      "volunteers are told to contact a coordinator. Put the bot back into the group (as an "
                                      "admin) and it posts them by itself.")


def _group_up(group, retry: bool = True) -> None:
    with _req_lock:
        was = _cs("down").pop(str(group), None)
        for item in _group_pending:
            if _gid(item.get("chat")) == group:
                item.pop("next", None)  # whatever waited for this group is tried now
        _coord.pop("held_next", None)
    if was is not None:
        logger.warning("The coordinators' group can be reached again")
    if retry:
        _held_retry(_utcnow())
        _flush_group_outbox()


def _swap_held(rec: dict) -> bool:
    """A swap the coordinators' group refused: kept, not posted yet."""
    return bool(rec.get("held")) and isinstance(rec.get("_posting"), dict) and rec.get("status") == "pending"


def _held_retry(now) -> bool:
    """Post the swaps that are kept because the group refused the bot. Tried
    every 10 minutes, and at once when Telegram says the bot is back."""
    with _req_lock:
        held = [rec for a in users.values() for rec in (a.get("approvals") or {}).values()
                if isinstance(rec, dict) and rec.get("held")]
        for rec in held:
            if not _swap_held(rec):
                rec.pop("held", None)
        held = [rec for rec in held if rec.get("held")]
        due = _when(_coord.get("held_next"))
        if not held or (due is not None and now < due):
            return False
        _coord["held_next"] = (now + HELD_RETRY).isoformat(timespec="seconds")
    resume_after_restart()  # posts each one and sends the volunteers their "Swap sent to the coordinators"
    with _req_lock:
        for rec in held:
            if not _swap_held(rec):
                rec.pop("held", None)
    return True


# ---- 1. the group was upgraded -------------------------------------------------
def _group_moved(old, new, force: bool = False) -> bool:
    """Telegram upgraded a coordinators' group: `old` is gone, `new` is the
    same group. Safe to call any number of times for the same upgrade (the
    service message arrives in the old AND in the new chat, and a send may
    learn of it too): everything is moved once. force: Telegram's own answer
    to a message of ours named the new id."""
    def is_id(v):
        return isinstance(v, int) and not isinstance(v, bool)

    if not is_id(old) or not is_id(new) or old == new or old >= 0 or new >= 0 or _gid(new) == old:
        return False
    again, first = 0, False
    with _req_lock:
        known = force or old in SWAP_APPROVAL_CHATS.values() or old in _coord_groups()
        swept = []
        for a in users.values():
            for r in a.get("requests") or []:
                if isinstance(r, dict) and r.get("swap_group") == old:
                    swept.append(("req", None, r))
            for aid, rec in (a.get("approvals") or {}).items():
                if not isinstance(rec, dict):
                    continue
                slots = [rec.get(k) for k in ("todo", "undo") if isinstance(rec.get(k), dict)]
                if (rec.get("group") == old or any(p[0] == old for p in _posts(rec))
                        or any(isinstance(rec.get(k), dict) and rec[k].get("group") == old for k in ("_posting", "_tap"))
                        or any(isinstance(p, (list, tuple)) and p and p[0] == old for c in slots for p in c.get("posts") or [])):
                    swept.append(("swap", aid, rec))
        for ident, it in list(_cs("items").items()):
            if isinstance(it, dict) and old in (it.get("groups") or []):
                swept.append(("item", ident, it))
        queued = [i for i in _group_pending if i.get("chat") == old] + [i for i in _group_outbox if i and i[0] == old]
        if not (known or swept or queued):
            return False  # some other group the bot happens to be in
        moved = _cs("moved")
        first = moved.get(str(old)) != new
        moved[str(old)] = new
        for side, gid in list(SWAP_APPROVAL_CHATS.items()):
            if gid == old:
                SWAP_APPROVAL_CHATS[side] = new
        for name in ("plain", "down", "said"):
            if str(old) in _cs(name):
                _cs(name)[str(new)] = _cs(name).pop(str(old))
        # What waits in the queue for the old group goes to the new one; a reply to / an edit of a
        # message of the old group cannot be made there (message ids start again).
        for item in _group_pending:
            if item.get("chat") == old:
                item["chat"] = new
                item.pop("reply_to", None)
                if item.pop("edit", None):
                    item["void"] = True
        for i, entry in enumerate(_group_outbox):
            if entry and entry[0] == old:
                extra = dict(entry[3]) if len(entry) > 3 and isinstance(entry[3], dict) else {}
                extra.pop("reply_to", None)
                if extra.pop("edit", None):
                    extra["void"] = True
                _group_outbox[i] = (new, entry[1] if len(entry) > 1 else "", entry[2] if len(entry) > 2 else None, extra)
        notes = []
        for kind, ident, rec in swept:
            if kind == "req":
                rec["swap_group"] = new
            elif kind == "item":
                rec["groups"] = [new if g == old else g for g in rec.get("groups") or []]
                had = [p for p in rec.get("posts") or [] if p and p[0] == old]
                rec["posts"] = [p for p in rec.get("posts") or [] if not (p and p[0] == old)]
                if rec.get("state") == "open" and had:
                    notes.append((new, "", None, {"gitem": ident}))
            else:
                posts = [list(p) for p in _posts(rec)]
                for p in posts:
                    if p[0] == old:
                        p[0], p[1] = new, None  # the old post is out of reach: nothing is edited there any more
                rec["posts"] = posts
                if rec.get("group") == old:
                    rec["group"], rec["msg"] = new, None
                for k in ("_posting", "_tap"):
                    if isinstance(rec.get(k), dict) and rec[k].get("group") == old:
                        rec[k]["group"] = new
                        rec[k].pop("msg", None)
                if rec.get("status") == "pending" and not rec.get("_posting"):
                    notes.append((new, "", None, {"post": ident}))
                for slot in ("todo", "undo"):
                    cur = rec.get(slot)
                    if not isinstance(cur, dict):
                        continue
                    had = [p for p in cur.get("posts") or [] if isinstance(p, (list, tuple)) and p and p[0] == old]
                    cur["posts"] = [p for p in cur.get("posts") or [] if p not in had]
                    if had and cur.get("state") == "open":
                        notes.append((new, "", None, {"aid": ident, "slot": slot}))
        again = len(notes)
        if notes:
            if not SIMPLE:
                _group_outbox.append((new, "🔄 <b>This group was upgraded by Telegram.</b> Open items are posted again below."))
            _group_outbox.extend(notes)
    save_users(sync=True)
    if first:
        logger.warning("The coordinators' group was upgraded by Telegram: it has a new id; %d open item(s) are posted again", again)
        _alert_owner("group-migrated", "Telegram upgraded the coordinators' group to a supergroup, so its id changed. The bot "
                                       "follows it by itself. When you have time: send /chatid in that group and put the number it "
                                       "answers in SWAP_APPROVAL_CHAT in the hosting settings.")
        register_group_commands([new])
    _flush_group_outbox()
    return True


def _group_service(chat_id, message: dict) -> bool:
    """A group's service message about its upgrade (it arrives in the old
    group, as migrate_to_chat_id, and in the new one, as migrate_from_chat_id)."""
    to, frm = message.get("migrate_to_chat_id"), message.get("migrate_from_chat_id")
    if to is not None:
        _group_moved(chat_id, to)
        return True
    if frm is not None:
        _group_moved(frm, chat_id)
        return True
    return False


@english
def _chatid_text(chat_id) -> str:
    text = f"This group's id: <code>{chat_id}</code>"
    if not str(chat_id).startswith("-100"):
        text += ("\n⚠️ This is a basic group. Telegram gives it a NEW id the first time a group setting is changed. "
                 "The bot follows that by itself; send /chatid again afterwards and put the new id in the settings.")
    return text


def register_group_commands(groups=None) -> None:
    """/todo and /help in the "/" menu of the coordinators' group(s), so a
    tap sends /todo@<this bot> (which reaches the bot whatever its privacy
    setting). Never raises; nothing depends on it."""
    try:
        for group in sorted(groups or _coord_groups(), key=str):
            call("setMyCommands", {"commands": [{"command": "todo", "description": "What is waiting for a coordinator"},
                                                {"command": "help", "description": "What you can do in this group"}],
                                   "scope": {"type": "chat", "chat_id": group}})
    except Exception:  # noqa: BLE001
        logger.exception("Setting the group's command menu failed")


def group_startup() -> None:
    """Once per start: the group's command menu, and a loud line when a
    coordinators' group is still a basic group (its id WILL change)."""
    try:
        for group in sorted(_coord_groups(), key=str):
            if not str(group).startswith("-100"):
                logger.warning("The coordinators' group %s is a BASIC group: Telegram will give it a new id the first time a "
                             "group setting is changed. Upgrade it on purpose and set SWAP_APPROVAL_CHAT (see DEPLOY_NOTES 7).", group)
                _alert_owner("group-basic", "The approvals group works, nothing to do today. Before real coordinators use it: "
                                            "open the group > Edit > Chat history for new members > Visible, then send /chatid "
                                            "there. (Telegram changes a group's id once; better now than later.)")
        register_group_commands()
    except Exception:  # noqa: BLE001
        logger.exception("The group's start-up check failed")


def handle_my_chat_member(update: dict) -> None:
    """Telegram says the bot's own place in a chat changed. Only a
    coordinators' group matters: removed / may not write -> the owner is
    alerted and swaps are kept; back -> what was kept is posted."""
    try:
        info = update.get("my_chat_member")
        chat = info.get("chat") if isinstance(info, dict) else None
        member = info.get("new_chat_member") if isinstance(info, dict) else None
        if not isinstance(chat, dict) or not isinstance(member, dict):
            return
        group = _gid(chat.get("id"))
        if group not in _coord_groups():
            return
        status = member.get("status")
        if status in ("left", "kicked") or (status == "restricted" and member.get("can_send_messages") is False):
            _group_down(group, "the bot was removed from it" if status != "restricted" else "the bot may not write there")
        elif status in ("member", "administrator", "restricted", "creator"):
            _group_up(group)
        save_users(sync=False)
    except Exception:  # noqa: BLE001 -- an update type the rest of the bot never sees: it must not break anything
        logger.exception("Handling my_chat_member failed")


# ---- who tapped ---------------------------------------------------------------
def _note_name(from_user: dict) -> None:
    uid = from_user.get("id")
    if isinstance(uid, int) and not isinstance(uid, bool) and uid != ANON_ADMIN_ID:
        with _req_lock:
            book = _cs("names")
            book[str(uid)] = [str(from_user.get("first_name") or "").strip()[:40], str(from_user.get("last_name") or "").strip()[:40]]
            while len(book) > 200:
                book.pop(next(iter(book)))


def _by_first(from_user: dict, fallback: str = "a coordinator") -> str:
    """The name a post shows for the coordinator who tapped: the first name,
    plus the last initial when another coordinator has the same first name."""
    first = str(from_user.get("first_name") or "").strip() or fallback
    last = str(from_user.get("last_name") or "").strip()
    uid = str(from_user.get("id"))
    with _req_lock:
        same = any(k != uid and isinstance(v, list) and v and str(v[0]).lower() == first.lower() for k, v in _cs("names").items())
    return f"{first} {last[0].upper()}." if same and last else first


# ---- 2. open items are always reachable ----------------------------------------
def _set_post(rec: dict, group, msg_id) -> None:
    """The swap's post in this group is THIS message now. Caller holds _req_lock."""
    posts = [list(p) for p in _posts(rec) if _gid(p[0]) != group] + [[group, msg_id]]
    rec["posts"] = posts
    rec["group"], rec["msg"] = posts[0]


def _deliver_coord(item: dict) -> bool:
    """A queued (re-)post of an open item, worded when it goes out: a swap's
    post ({"post": id}) or a TO DO of the group ({"gitem": id}, with "edit"
    for a change of one already posted). True: out, or no longer needed."""
    chat = item["chat"] = _gid(item.get("chat"))
    with _req_lock:
        if item.get("post"):
            owner = _appr_index.get(item["post"])
            rec = ((users.get(owner) or {}).get("approvals") or {}).get(item["post"])
            if not isinstance(rec, dict) or rec.get("status") != "pending":
                return True
            text, markup = _post_render(owner, item["post"], rec)
        else:
            rec = _cs("items").get(item["gitem"])
            if not isinstance(rec, dict):
                return True
            if not item.get("edit") and (rec.get("state") != "open" or any(p and p[0] == chat for p in rec.get("posts") or [])):
                return True
            text, markup = _gitem_render(item["gitem"], rec)
    if item.get("edit"):
        result = _gcall("editMessageText", {"chat_id": chat, "message_id": item["edit"], "parse_mode": "HTML",
                                            "text": _tag(text), "reply_markup": markup})
        if _edit_retry(result):
            _note_refusal(item, result)
            return False
        return True
    result = _gcall("sendMessage", {"chat_id": chat, "text": _tag(text), "parse_mode": "HTML", "reply_markup": markup})
    chat = item["chat"] = _gid(chat)
    if not result.get("ok"):
        _note_refusal(item, result)
        return False
    msg_id = (result.get("result") or {}).get("message_id")
    with _req_lock:
        if item.get("post"):
            _set_post(rec, chat, msg_id)
        else:
            rec.setdefault("posts", []).append([chat, msg_id])
    return True


def _queue_refresh(aid, result) -> None:
    """A swap's post could not be edited now: once more, later."""
    with _req_lock:
        if (any(i.get("refresh") == aid and i.get("next") for i in _group_pending)
                or any(len(i) > 3 and isinstance(i[3], dict) and i[3].get("refresh") == aid and i[3].get("next") for i in _group_outbox)):
            return
        delay = (_refusal(result) or {}).get("delay") or RETRY_FIRST_SECONDS
        _group_outbox.append((None, "", None, {"refresh": aid, "next": (_utcnow() + datetime.timedelta(seconds=delay)
                                                                       ).isoformat(timespec="seconds")}))


@english
def _moved_line(tail: str) -> str:
    return f"⬇️ Moved to a newer message below · {tail}"


@english
def _resend(group, text, markup, old_msg, tail):
    """Send an open item as a NEW message with live buttons; the message it
    replaces (if it still exists) becomes one line. Returns the new id or None."""
    result = _gcall("sendMessage", {"chat_id": group, "text": _tag(text), "parse_mode": "HTML", "reply_markup": markup})
    if not result.get("ok"):
        return None
    if SIMPLE and old_msg and old_msg is not True and _group_delete(group, old_msg):
        old_msg = None
    if old_msg and old_msg is not True:
        try:  # deleted, too old, out of reach: all the same to us
            _gcall("editMessageText", {"chat_id": group, "message_id": old_msg, "parse_mode": "HTML",
                                       "text": _tag(_NEWER_BELOW if SIMPLE else _moved_line(tail)), "reply_markup": _NO_BUTTONS})
        except Exception:  # noqa: BLE001
            logger.exception("Marking the older post failed; the new one is out")
    return (result.get("result") or {}).get("message_id") or True


@english
def _show_swap(group, aid, ring: str = "", mention: str = "") -> str:
    """'Show' under the list of open items: this swap's open post / TO DO is
    sent again, as the newest message, with its buttons. ring (v4.4): the
    reminder about ONE item is that item itself, sent again with a ⏰
    ("post" / "todo"); "" is returned when it could not be sent."""
    with _req_lock:
        owner = _appr_index.get(aid)
        u = users.get(owner) if owner is not None else None
        rec = (u.get("approvals") or {}).get(aid) if u else None
        if not isinstance(rec, dict) or group not in {_gid(g) for g in _swap_groups(u, rec)}:
            return "This swap is closed."
        parts = (["post"] if rec.get("status") == "pending" else []) + [
            slot for slot in ("todo", "undo") if (rec.get(slot) or {}).get("state") == "open" and not (SIMPLE and slot == "undo" and _only_dont(rec))]
        if ring:
            parts = [x for x in parts if x == ring]
            for x in parts:
                (rec if x == "post" else rec[x])["rung"] = True
        tail = _swap_tail(owner, rec)
    if not parts:
        _refresh_post(owner, aid, rec)
        return "Nothing is waiting for this swap any more."
    for part in parts:
        with _req_lock:
            if part == "post":
                text, markup = _post_render(owner, aid, rec)
                old = next((m for g, m in _posts(rec) if _gid(g) == group), None)
            else:
                text, markup = _slot_render(owner, aid, rec, part)
                old = next((m for g, m in (rec[part].get("posts") or []) if _gid(g) == group), None)
        new_id = _resend(group, text + (f"\n{mention}" if mention else ""), markup, old, tail)
        if new_id is None and ring:
            return ""
        if new_id is None:
            return "I could not post it. Please try again in a minute."
        with _req_lock:
            if part == "post":
                _set_post(rec, group, new_id)
            elif isinstance(rec.get(part), dict):
                rec[part]["posts"] = [p for p in rec[part].get("posts") or [] if _gid(p[0]) != group] + [[group, new_id]]
    save_users(sync=False)
    return "Posted again below, with its buttons."


def _g_entries(group, kind: str, wait, add, undo) -> list:
    """v4.4: the list's buttons, the nearest day first (of one day: the older one first)."""
    far, out = datetime.date.max, {}
    with _req_lock:
        ids = {id(rec): aid for a in users.values() for aid, rec in (a.get("approvals") or {}).items()}
        for part, box in (("post", wait), ("todo", add), ("undo", undo)):
            for at, _msg, _tail, rec in box:
                aid = ids.get(id(rec))
                if aid is None:
                    continue
                owner = _appr_index.get(aid)
                days = [_swap_first_day(rec)] if part == "post" else _task_days(owner, rec, _slot_tasks(owner, rec, part))
                new = (min([x for x in days if x] or [far]), at, _slot_label(owner, rec, part), _part_plain(rec.get("give_part")))
                data = f"appr:show:{aid}"
                out[data] = min(out.get(data, new), new, key=lambda x: x[:2])  # (a tap shows both posts of a swap)
        for at, _msg, tail, it in _open_gitems(group) if kind in ("todo", "daily", "private") else ():
            first = max(_parse_form_date(it.get("day")) or far, _today())
            out[f"appr:gshow:{it.get('id')}"] = (first, at, it.get("short") or f"📝 {html.unescape(tail)[:40]}", it.get("half") or "")
    rows = sorted(((data, *x) for data, x in out.items()), key=lambda x: x[1:3])
    labels, names, done = [x[3] for x in rows], sorted({_full_name(u) for u in users.values() if isinstance(u, dict)}, key=len, reverse=True), []
    for data, _day, _at, label, half in rows:
        if half and labels.count(label) > 1:  # (two about one person on one day)
            label = f"{label} {half}"
            name = next((x for x in names if x and x in label), None)
            label = _g_label(label.replace(name, "{}", 1), name) if name else label
        done.append((label, data))
    return done


def _show_entries(group, kind: str = "todo") -> list:
    """(button label, callback data) of every open item of this group, in the
    order todo_message lists them."""
    group = _gid(group)
    wait, add, undo = _open_items(group, kind)
    if SIMPLE:
        return _g_entries(group, kind, wait, add, undo)
    with _req_lock:
        ids = {id(rec): aid for a in users.values() for aid, rec in (a.get("approvals") or {}).items()}
        out = []
        for mark, box in (("🟡", wait), ("📝", add), ("⚠️", undo)):
            for _at, _msg, _tail, rec in box:
                aid = ids.get(id(rec))
                if aid is not None:
                    out.append((mark, _show_label(_appr_index.get(aid), rec), f"appr:show:{aid}"))
        for _at, _msg, _tail, it in _open_gitems(group):
            title = re.sub(r"^\W*TO DO · ", "", " ".join(str(it.get("title") or "").split())) or "TO DO"
            first = _short_line(next((str(x) for x in it.get("lines") or [] if str(x).strip()), ""))
            out.append(("📝", (title.upper() if title[0].isalnum() else title)[:40] + (f" · {first}" if first else ""),
                        f"appr:gshow:{it.get('id')}"))
    done, seen = [], set()
    for mark, label, data in out:
        if data in seen:
            continue  # (a swap with a TO DO and an UNDO open: one button shows both)
        seen.add(data)
        done.append((f"{mark} Show · {label}", data))
    return done


@english
def _show_label(a_chat, rec: dict) -> str:
    """A Show button's words: who, and the shift given up. Short enough for a
    phone, and never cut (a date keeps its weekday and its year)."""
    people = _swap_people(a_chat, rec)
    return f"{' ↔ '.join(str(p['name']) for p in people)} · {_short_shift(people[0]['day'], people[0]['part'])}"


_HALF_DATE_RE = re.compile(r"[\s,·(]*\b(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s*)?(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
                           r"[a-z]*\.?(?:\s+\d{1,2})?,?)?\s*$")


def _short_line(text: str, limit: int = 36) -> str:
    """The start of a line for a button: whole words, at most `limit`
    characters, and no date cut in half at the end."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit + 1].rsplit(" ", 1)[0]
    cut = _HALF_DATE_RE.sub("", cut).rstrip(" ,·:;(") or text[:limit]
    return cut + "…"


@english
def todo_markup(group, kind: str = "todo", start: int = 0):
    """The buttons under a list of open items: one Show button per item (at
    most 8, then More), and under a reminder / summary a button that sends
    today's list (a reminder gets old). None when nothing is open."""
    entries = _show_entries(group, kind)
    if not entries:
        return None
    if SIMPLE:
        rows = [[{"text": label, "callback_data": data}] for label, data in entries[start:start + _G_SHOW_MAX]]
        rest = len(entries) - start - _G_SHOW_MAX
        return {"inline_keyboard": rows + ([[{"text": f"⬇️ {rest} more", "callback_data": f"appr:more:{start + _G_SHOW_MAX}"}]] if rest > 0 else [])}
    rows = [[{"text": label, "callback_data": data}] for label, data in entries[start:start + SHOW_MAX]]
    rest = len(entries) - start - SHOW_MAX
    if rest > 0:
        rows.append([{"text": f"⬇️ More ({rest})", "callback_data": f"appr:more:{start + SHOW_MAX}"}])
    if kind != "todo":
        rows.append([{"text": "📋 What is waiting now?", "callback_data": "appr:list:0"}])
    return {"inline_keyboard": rows}


@english
def _show_more(group, start) -> str:
    try:
        start = max(int(start), 0)
    except (TypeError, ValueError):
        start = 0
    entries = _show_entries(group)
    if start >= len(entries):
        send_message(group, todo_message(group), todo_markup(group))
        return "Here is the list as it is now."
    if SIMPLE:
        send_message(group, f"📋 <b>{len(entries) - start} MORE TO DO. Tap one.</b>", todo_markup(group, "todo", start))
        return "More below."
    last = min(start + SHOW_MAX, len(entries))
    send_message(group, f"📋 <b>WAITING FOR A COORDINATOR</b> · {start + 1} to {last} of {len(entries)}", todo_markup(group, "todo", start))
    return "More below."


@english
def _group_help(group) -> str:
    if SIMPLE:
        return "Tap the buttons under a post.\nSend /todo to see what is left to do."
    lines = ["ℹ️ <b>WHAT YOU CAN DO HERE</b>",
             "1. 🟡 A swap needs an answer: tap ✅ Approve or ❌ Decline under it.",
             "2. 📝 A TO DO: change the schedule, then tap ✅ Done under it.",
             "3. Send /todo to see everything that is waiting. Tap a Show button to bring that item down here with its buttons."]
    if (_coord.get("plain") or {}).get(str(_gid(group))):
        lines.append("You can also just type: todo")
    return "\n".join(lines)


def _plain_seen(group, raw: str, message) -> None:
    """The bot was shown an ordinary message of this group (not a command, not
    a reply to the bot, not a mention of it): it can read plain words here."""
    msg = message if isinstance(message, dict) else {}
    reply = msg.get("reply_to_message")
    if isinstance(reply, dict) or "@" in raw or (_coord.get("plain") or {}).get(str(group)):
        return
    with _req_lock:
        _cs("plain")[str(group)] = True


# ---- 3. reminders that reach people ----------------------------------------------
def _swap_first_day(rec: dict):
    days = [_parse_mdy(d) for d in (_ask_days(rec) if rec.get("status") == "pending" else (rec.get("give_day"), (rec.get("partner") or {}).get("day"))) if d]
    days = [d for d in days if d is not None]
    return min(days) if days else None


def _swap_soon(rec: dict) -> bool:
    """The swap's (first) shift is today or tomorrow."""
    day = _swap_first_day(rec)
    return day is not None and (day - _today()).days <= 1


def _swap_urgent(rec: dict, local) -> bool:
    """Nobody answered and the shift is close: today, or tomorrow and it is
    past midday (the morning belongs to the daily summary)."""
    day = _swap_first_day(rec)
    if day is None:
        return False
    left = (day - _today()).days
    return left <= 0 or (left == 1 and local.hour >= URGENT_NOON)


def _day_close(day, local) -> bool:
    """'The evening before': the day is today, or tomorrow and it is evening."""
    if day is None:
        return False
    left = (day - _today()).days
    return left <= 0 or (left == 1 and local.hour >= EVE_HOUR)


def _swap_near(rec: dict, local) -> bool:
    return _swap_soon(rec)


def _mark_listed(rec: dict, stamp: str) -> None:
    """A reminder or summary just listed this swap / TO DO."""
    if rec.get("status") == "pending" or "key" in rec:
        rec.setdefault("rem_at", stamp)
    for slot in ("todo", "undo"):
        cur = rec.get(slot)
        if isinstance(cur, dict) and cur.get("state") == "open":
            cur.setdefault("rem_at", stamp)


def _approver_mentions(today: str) -> str:
    """A line that mentions each SWAP_APPROVERS coordinator by name (a mention
    notifies even when the group is muted), at most once a day per person."""
    if not SWAP_APPROVERS:
        return ""
    out = []
    with _req_lock:
        book, names = _cs("mention"), _cs("names")
        for uid in sorted(SWAP_APPROVERS):
            if uid <= 0 or uid == ANON_ADMIN_ID or book.get(str(uid)) == today:
                continue
            book[str(uid)] = today
            known = names.get(str(uid)) if isinstance(names.get(str(uid)), list) else []
            name = (known[0] if known else "") or (users.get(uid) or {}).get("first_name") or "coordinator"
            out.append(f'<a href="tg://user?id={uid}">{_esc(name)}</a>')
    return "👋 " + ", ".join(out) if out else ""


def _dm_approvers(group, now) -> None:
    """The list of open items, to each SWAP_APPROVERS coordinator's own chat
    with the bot (a private chat is not muted with the group). They must have
    started the bot once: a refusal is remembered and that person is tried
    again only after a day."""
    if not SWAP_APPROVERS:
        return
    with use_lang("en"):
        text = todo_message(group, "private")
        if SIMPLE:
            n = len(_show_entries(group, "daily"))
            if not n:
                return
            text = f"⏰ <b>{n} TO DO in the coordinators' group.</b>"
    for uid in sorted(SWAP_APPROVERS):
        if uid <= 0 or uid == ANON_ADMIN_ID:
            continue
        off = _when(_cs("dm_off").get(str(uid)))
        if off is not None and now - off < DM_RETRY:
            continue
        try:
            result = call("sendMessage", {"chat_id": uid, "text": _tag(text), "parse_mode": "HTML"}) or {}
        except Exception:  # noqa: BLE001
            logger.exception("A coordinator's private reminder failed")
            continue
        with _req_lock:
            if result.get("ok"):
                _cs("dm_off").pop(str(uid), None)
            elif _refused_for_good(result):
                _cs("dm_off")[str(uid)] = now.isoformat(timespec="seconds")
        if not result.get("ok") and _refused_for_good(result):
            logger.warning("A coordinator on SWAP_APPROVERS cannot be messaged privately (has not started the bot, or blocked it)")
            _alert_owner(f"approver-dm-{uid}", f"The coordinator with Telegram id {uid} cannot get private reminders: they have "
                                               "not started the bot (or blocked it). Ask them to open the bot and press Start.")
        elif not result.get("ok"):
            _queue_message(uid, text, None, idem=f"dm:{group}:{uid}:{now.isoformat(timespec='minutes')}", ttl=6, quiet=True)


def _coord_tick_people(now, quiet: bool, local) -> bool:
    """Once a minute, for the VOLUNTEERS of a swap (nobody has to write first):
    - a swap the group refused is posted as soon as it can be (_held_retry);
    - a swap whose day has passed is closed and both are told;
    - the evening before the shift (or on the day) and still no answer:
      'No coordinator has answered. Your shift is unchanged ...';
    - a TO DO nobody marked Done in 24 hours (or by the evening before the new
      shift): 'Your new shift is NOT confirmed yet ...', once.
    Nothing is sent at night. True when something changed."""
    changed = _held_retry(now)
    if quiet:
        return changed
    stamp = now.isoformat(timespec="seconds")
    expire, eve, late, asked_eve = [], [], [], []
    with _req_lock:
        for a_chat, a in list(users.items()):
            for aid, rec in (a.get("approvals") or {}).items():
                if not isinstance(rec, dict):
                    continue
                status = rec.get("status")
                if status not in ("pending", "approved"):
                    continue
                partner = rec.get("partner") or {}
                if not _dates_ok(*(_ask_days(rec) if status == "pending" else [d for d in (rec.get("give_day"), partner.get("day")) if d])):
                    if SIMPLE and status == "approved" and rec.get("auto"):
                        if not rec.get("over") and _swap_over(a_chat, rec):
                            expire.append((a_chat, a))
                    elif not rec.get("forms"):
                        expire.append((a_chat, a))
                    continue
                asked = _when(rec.get("since") or rec.get("created"))
                if (status == "pending" and not rec.get("eve_told") and asked is not None and now - asked >= URGENT_AFTER
                        and _day_close(min(filter(None, map(_parse_mdy, filter(None, (rec.get("give_day"), partner.get("day"))))), default=None), local)):
                    rec["eve_told"] = stamp
                    eve.append((a_chat, aid, rec))
                cur = rec.get("todo") if isinstance(rec.get("todo"), dict) else {}
                opened = _when(cur.get("at"))
                if not SIMPLE and status == "approved" and cur.get("state") == "open" and not cur.get("vol_told") and opened is not None \
                        and not rec.get("back"):
                    people = _swap_people(a_chat, rec)
                    takes = [_parse_mdy(p["take"][0]) for p in people if p["take"] and p["take"][0]]
                    takes = [d for d in takes if d is not None]
                    if now - opened >= DONE_TRUTH_AFTER or (now - opened >= URGENT_AFTER and takes and _day_close(min(takes), local)):
                        cur["vol_told"] = stamp
                        late.append((aid, people, dict(rec.get("forms") or {})))
            for code, t in (a.get("trades") or {}).items() if SIMPLE and has_profile(a) else ():
                # nobody answered the question (or opened the link): this shift is still theirs
                made = _when(t.get("created")) if isinstance(t, dict) else None
                if (made is None or t.get("status") != "open" or t.get("eve_told") or not _dates_ok(t.get("give_day")) or now - made < URGENT_AFTER
                        or not _day_close(_parse_mdy(t["give_day"]), local)):
                    continue
                t["eve_told"] = stamp
                if (_come_on(a_chat, t["give_day"], t["give_part"]) and _approved_hit(a, t["give_day"], t["give_part"]) is None
                        and _swap_conflict(a_chat, a, t["give_day"], t["give_part"], links=False, skip=code) is None
                        and not any(r.get("swap_aid") and _parse_mdy(r.get("single_day")) == _parse_mdy(t["give_day"]) for r in active_shifts(a))):
                    asked_eve.append((a_chat, code, t))
    for a_chat, code, t in asked_eve:
        _tell(a_chat, _L_come(_L(_S_NOT_YET), a_chat, t["give_day"], t["give_part"]),
              [[[_L(SWAP_CANCEL), f"swstop:trade:cancel:{code}"]]] + _L_MENU_ROW, key=f"sweve:{code}", quiet=True, tag=f"sw:{code}")
    seen = set()
    for a_chat, a in expire:
        if a_chat not in seen:
            seen.add(a_chat)
            _expire_swaps(a_chat, a, here=False)
    for a_chat, aid, rec in eve:
        for p in _swap_people(a_chat, rec):
            if p["chat"] not in users:
                continue
            stop = f"swstop:swdrop:{aid}" if p["key"] == "a" else f"swstop:trade:out:{rec.get('trade')}"
            if SIMPLE:
                if not _come_on(p["chat"], p["day"], p["part"]):
                    continue
                _tell(p["chat"], _L_come(_L(_S_NOT_YET), p["chat"], p["day"], p["part"]),
                      [[[_L(SWAP_CANCEL), stop]]] + _L_MENU_ROW, key=f"sweve:{aid}:{p['chat']}", quiet=True, tag=_sw_tag(aid, rec))
                continue
            _tell(p["chat"], _L(N("⏰ No coordinator has answered your swap for {shift} yet. Your shift is unchanged: "
                                  "please come, or call a coordinator."), shift=_L_shift(p["day"], p["part"])),
                  [[[_L(SWAP_CANCEL), stop]]] + _L_MENU_ROW, key=f"sweve:{aid}:{p['chat']}", quiet=True)
    for aid, people, forms in late:
        for p in people:
            if p["key"] not in forms or p["chat"] not in users:
                continue
            day, part = p["take"]
            new = _L_esc(_L_shift(day, part) if day and part else _L_old(p.get("instead") or ""))
            if (forms[p["key"]] or {}).get("s") == "Applied":
                spec = _L(N("⚠️ You are marked off for {old}. Your new shift {new} is <b>NOT confirmed yet</b>. "
                            "Please check with a coordinator."), old=_L_shift(p["day"], p["part"]), new=new)
            else:
                spec = _L(N("⚠️ Your new shift {new} is <b>NOT confirmed yet</b>. Please check with a coordinator."), new=new)
            _tell(p["chat"], spec, _L_MENU_ROW, key=f"swlate:{aid}:{p['chat']}", quiet=True)
    _gitems_prune(now)
    return changed or bool(expire or eve or late or asked_eve)


# ---- 6. the group's other TO DOs --------------------------------------------------
def _gitems_open() -> list:
    return [it for it in _cs("items").values() if isinstance(it, dict) and it.get("state") == "open"]


def _gitems_prune(now) -> None:
    """Finished items are forgotten. An open one about a volunteer's form ends
    by the rule for swaps (prune_state): a month old AND its day a week over."""
    over = (_today() - datetime.timedelta(days=PRUNE_BUTTON_DAYS)).isoformat()
    old = [str(it.get("key")) for it in _gitems_open() if (_when(it.get("at")) or now) < now - datetime.timedelta(days=PRUNE_SETTLED_DAYS)]
    old = [k for k in old if k.partition(":")[0] in ("form-missing", "pending", "by-hand")]
    if old:
        with _req_lock:
            ahead = {r.get("ref") for u in list(users.values()) for r in u.get("requests") or [] if (r.get("last") or "9") >= over}
        for key in old:
            if key.partition(":")[2] not in ahead:
                close_group_todo(key, "nobody tapped Done, and the day is long past")
    with _req_lock:
        items = _cs("items")
        for ident, it in list(items.items()):
            closed = _when(it.get("closed_at")) if isinstance(it, dict) else None
            if not isinstance(it, dict) or (it.get("state") != "open" and (closed is None or now - closed > GITEM_KEEP)):
                del items[ident]


@english
def _gitem_title(it: dict) -> str:
    title = " ".join(str(it.get("title") or "").split()) or "TO DO"
    return _esc(title) if not title[0].isalnum() else f"📝 TO DO · {_esc(title.upper())}"


@english
def _gitem_tail(it: dict) -> str:
    """One line for the lists: 'FORM RESULT MISSING · <who> · <which shift>'.
    The heading above the list already says TO DO, so the title drops it. A
    first line that is only the person is followed by the second (the dates)."""
    title = re.sub(r"^\W*TO DO\s*·\s*", "", str(it.get("title") or "")).strip() or _gitem_title(it)
    lines = [re.sub(r"^\W+", "", str(x)).strip() for x in it.get("lines") or []]
    lines = [x for x in lines if x]
    keep = lines[:1] if lines and re.search(r"\d", lines[0]) else lines[:2]
    return _esc(" · ".join([title.upper() if title[0].isalnum() else title] + keep))


@english
def _gitem_render(ident, it: dict):
    """(text, buttons) of a TO DO of the group, from its saved state alone."""
    state = it.get("state")
    if SIMPLE and state != "open":
        who = _esc(it["who"]) if it.get("who") else _gitem_tail(it)
        return (f"✅ <b>Done by {_esc(it.get('by') or 'a coordinator')}</b> · Nothing to do · {who}", _done_undo(it, f"appr:gredo:{ident}")
                ) if state == "done" else (f"✅ Nothing to do · {who}", _NO_BUTTONS)
    if state == "done":
        return f"✅ <b>DONE by {_esc(it.get('by') or 'a coordinator')}</b> · {_gitem_tail(it)}", _done_undo(it, f"appr:gredo:{ident}")
    if state != "open":
        note = _esc(it.get("note") or "")
        return f"✅ <b>NO LONGER NEEDED</b>{' · ' + note if note else ''} · {_gitem_tail(it)}", _NO_BUTTONS
    lines = [f"<b>{_gitem_title(it)}</b>"] + [_esc(x) for x in it.get("lines") or []]
    form = [[{"text": "📝 Open the form" if SIMPLE else "👉 Finish (opens the form)", "url": it["url"]}]] if it.get("url") else []
    return "\n".join(lines), {"inline_keyboard": form + kb([[(it.get("done") or "✅ Done", f"appr:gdone:{ident}")]])["inline_keyboard"]}


def _open_gitems(group) -> list:
    """The open TO DOs of this group that are not swaps, oldest first, in the
    shape of _open_items' entries: (time, message id, one-line text, record)."""
    group = _gid(group)
    with _req_lock:
        out = [(it.get("at") or "", next((p[1] for p in it.get("posts") or [] if p and _gid(p[0]) == group), None),
                _gitem_tail(it), it)
               for it in _gitems_open() if group in {_gid(g) for g in it.get("groups") or []}]
    return sorted(out, key=lambda x: x[0])


def _lock_is_mine() -> bool:
    try:
        return bool(_req_lock._is_owned())  # (RLock: true when THIS thread holds it)
    except Exception:  # noqa: BLE001
        return True


def post_group_todo(side, title, lines, key, url: str = "", say=None) -> bool:
    """Post ONE item in that side's coordinators' group that somebody has to
    do by hand:
        📝 TO DO · <TITLE>          (a title that starts with its own emoji is used as it is)
        <lines ...>                  (plain text; names etc. are escaped here)
        [✅ Done]
    It is in /todo, the reminders and the daily summary until a coordinator
    taps Done (first tap wins) or close_group_todo(key) takes it away.
    Idempotent per key: a second call with a key that was already posted
    (open, done or closed, for 14 days) does nothing. side: "e" / "i"; any
    other value posts in every coordinators' group. The post goes through
    the durable queue (saved, retried). True when the item exists (now or
    from before); False when there is no coordinators' group to post in.
    Never raises. When Done is tapped, on_group_todo_done(key, first name)
    is called if a function of that name exists."""
    try:
        if not SWAP_ENABLED:
            return False
        groups = [SWAP_APPROVAL_CHATS.get(side)] if side in SWAP_APPROVAL_CHATS else list(SWAP_APPROVAL_CHATS.values())
        groups = [_gid(g) for g in groups if g is not None]
        groups = [g for i, g in enumerate(groups) if g not in groups[:i]]
        if not groups:
            return False
        if isinstance(lines, str):
            lines = lines.split("\n")
        ident = hashlib.sha1(str(key).encode("utf-8")).hexdigest()[:12]
        with _req_lock:
            items = _cs("items")
            if ident in items:
                return True
            items[ident] = {"id": ident, "key": str(key), "side": side if side in SWAP_APPROVAL_CHATS else None,
                            "title": str(title or "")[:120], "lines": [str(x)[:300] for x in list(lines or [])[:12]],
                            "state": "open", "at": _utcnow().isoformat(timespec="seconds"), "groups": groups, "posts": []}
            if url:
                items[ident]["url"] = url
            if say:  # v4.4: {"done": its button, "who": for the closed line, "short": for the lists}
                items[ident].update({k: str(say[k])[:200] for k in ("done", "who", "short", "title", "half", "day") if say.get(k)})
            for g in groups:
                _group_outbox.append((g, "", None, {"gitem": ident}))
        if not _lock_is_mine():
            _flush_group_outbox()  # (called with the lock held: the retry clock sends it within 20 seconds)
        return True
    except Exception:  # noqa: BLE001
        logger.exception("post_group_todo failed")
        return False


def close_group_todo(key, note: str = "") -> bool:
    """The condition that caused a post_group_todo item is gone (the result
    arrived, the volunteer cancelled): the item leaves the lists and its post
    becomes one line, '✅ NO LONGER NEEDED · <note> · ...'. True when an open
    item was closed. Never raises."""
    try:
        ident = hashlib.sha1(str(key).encode("utf-8")).hexdigest()[:12]
        with _req_lock:
            it = _cs("items").get(ident)
            if not isinstance(it, dict) or it.get("state") != "open":
                return False
            it.update({"state": "closed", "note": str(note or "")[:200], "closed_at": _utcnow().isoformat(timespec="seconds")})
            for g, m in [p for p in it.get("posts") or [] if p and len(p) == 2]:
                if m and m is not True:
                    _group_outbox.append((g, "", None, {"gitem": ident, "edit": m}))
        if not _lock_is_mine():
            _flush_group_outbox()
        return True
    except Exception:  # noqa: BLE001
        logger.exception("close_group_todo failed")
        return False


def _gitem_redo(group, ident, from_user: dict) -> str:
    """'Undo my tap' under a TO DO of the group that was marked Done by mistake."""
    with _req_lock:
        it = _cs("items").get(ident)
        if not isinstance(it, dict) or it.get("state") != "done" or group not in {_gid(g) for g in it.get("groups") or []}:
            return "There is nothing to undo."
        if it.get("by_id") != from_user.get("id"):
            return f"Only {it.get('by') or 'that coordinator'} can undo this."
        late = _done_undo(it, "x") == _NO_BUTTONS
        if not late:
            it.update({"state": "open", "at": _utcnow().isoformat(timespec="seconds")})
        for key in ("by_id",) if late else ("by", "by_id", "done_at", "closed_at", "rem_at"):
            it.pop(key, None)
        posts = [tuple(x) for x in it.get("posts") or [] if x and len(x) == 2 and x[1] and x[1] is not True]
    if not late and str(it.get("key") or "").startswith(("form-missing:", "by-hand:")):
        _nf_by_hand(it["key"].partition(":")[2], False)
        if NO_FORM:
            _asked_for_nothing()  # (answered, or cancelled by the volunteer since: it does not stay open)
    for g, m in posts:
        _queue_message(g, "", None, gitem=ident, edit=m)
    _flush_group_outbox()
    return "Too late to undo: more than 10 minutes have passed." if late else "Undone. This is still to do."


@english
def _gitem_done(group, ident, from_user: dict, message_id) -> str:
    """'Done' under a TO DO of the group. First tap wins."""
    with _req_lock:
        it = _cs("items").get(ident)
        if not isinstance(it, dict) or group not in {_gid(g) for g in it.get("groups") or []}:
            return "This is no longer needed."
        won = it.get("state") == "open"
        if won:
            it.update({"state": "done", "by": _by_first(from_user), "closed_at": _utcnow().isoformat(timespec="seconds")})
            if SIMPLE and from_user.get("id") is not None:
                it.update({"by_id": from_user["id"], "done_at": it["closed_at"]})
        text, markup = _gitem_render(ident, it)
        targets = [tuple(p) for p in it.get("posts") or [] if p and len(p) == 2 and p[1] and p[1] is not True]
        state, by, key = it.get("state"), it.get("by"), it.get("key")
    if message_id and (group, message_id) not in targets:
        targets.append((group, message_id))
    for g, m in targets:
        result = _gcall("editMessageText", {"chat_id": g, "message_id": m, "parse_mode": "HTML", "text": _tag(text),
                                            "reply_markup": markup})
        if _edit_retry(result):
            _queue_message(g, "", None, gitem=ident, edit=m)
    if not won:
        return f"Already done by {by or 'a coordinator'}." if state == "done" else "This is no longer needed."
    try:
        hook = globals().get("on_group_todo_done")
        if callable(hook):
            hook(key, by)
    except Exception:  # noqa: BLE001
        logger.exception("on_group_todo_done failed")
    return "Done. Thank you."


@english
def _show_gitem(group, ident) -> str:
    with _req_lock:
        it = _cs("items").get(ident)
        if not isinstance(it, dict) or it.get("state") != "open" or group not in {_gid(g) for g in it.get("groups") or []}:
            return "This is no longer needed."
        text, markup = _gitem_render(ident, it)
        old = next((p[1] for p in it.get("posts") or [] if p and _gid(p[0]) == group), None)
        tail = _gitem_tail(it)
    new_id = _resend(group, text, markup, old, tail)
    if new_id is None:
        return "I could not post it. Please try again in a minute."
    with _req_lock:
        it["posts"] = [p for p in it.get("posts") or [] if not (p and _gid(p[0]) == group)] + [[group, new_id]]
    save_users(sync=False)
    return "Posted again below, with its button."



def coord_loop() -> None:
    while True:
        time.sleep(COORD_TICK_SECONDS)
        try:
            if coord_tick():
                save_users()
        except Exception:  # noqa: BLE001 -- the reminder must never take the bot down
            logger.exception("Coordinator check failed")


# --------------------------------------------------------------------------
# Update handling
# --------------------------------------------------------------------------


# ---- language (GUJARATI_ENABLED=1) ----------------------------------------
# A volunteer's language is u["lang"] ("en" when missing). It can be changed
# at any moment: the 🌐 button (menu, first sign-up screen, My details),
# /language, /gujarati, /english, or the typed words English / Gujarati /
# ગુજરાતી / અંગ્રેજી. Changing it never changes anything else: the question
# they are on is sent again in the new language (resend_current).


def _typed_cancel(text) -> bool:
    """'cancel' typed during a profile change, or the ❌ Cancel key of the
    phone keyboard (which sends its label, in either language)."""
    def letters(s):
        return "".join(ch for ch in str(s or "").lower() if ch.isalpha())
    got = letters(text)
    label = letters(i18n.GU.get(CANCEL_TEXT) or "")
    return got == "cancel" or letters(to_latin(text)) == "cancel" or bool(label and got == label)


def ask_language(chat_id) -> None:
    """/language: both languages, each named in its own script."""
    send_message(chat_id, i18n.LANG_PROMPT,
                 kb([[(i18n.LANG_NAMES["en"], "lang:en"), (i18n.LANG_NAMES["gu"], "lang:gu")]]))


def _lang_twin(u: dict, message_id):
    """After a language switch the question is on screen twice (old language
    and new). Both are 'the newest question': a tap on the older copy is
    treated as a tap on the newer one. Only while that copy is still the
    newest question / calendar."""
    tw = u.get("_tw")
    if not isinstance(tw, dict) or message_id is None:
        return message_id
    for key in ("cal", "q"):
        chain = tw.get(key)
        if (isinstance(chain, dict) and chain.get("cur") is not None and chain.get("cur") == u.get("_" + key)
                and message_id in (chain.get("ids") or [])):
            return chain["cur"]
    return message_id


def set_lang(chat_id, u: dict, code: str, from_user=None) -> None:
    """Switch this volunteer's language and show the screen they are on once
    more. Nothing else changes: no answer, no step, no request."""
    u["lang"] = code if code in i18n.LANGS else "en"
    u["_at"] = _utcnow().isoformat(timespec="seconds")  # the question was just asked again: it is not "old"
    before = {"q": u.get("_q"), "cal": u.get("_cal")}
    with use_lang(lang_for(chat_id)):
        resend_current(chat_id, u, from_user)
    old_tw = u.get("_tw") if isinstance(u.get("_tw"), dict) else {}
    tw = {}
    for key in ("q", "cal"):
        was, cur = before[key], u.get("_" + key)
        chain = old_tw.get(key) if isinstance(old_tw.get(key), dict) else {}
        if was is None or was == cur:
            if chain.get("cur") == cur and cur is not None:
                tw[key] = chain  # this question was not sent again: its older copies stay valid
            continue
        ids = list(chain.get("ids") or []) if chain.get("cur") == was else []
        tw[key] = {"ids": (ids + [was])[-6:], "cur": cur}
    if tw:
        u["_tw"] = tw
    else:
        u.pop("_tw", None)


def resend_current(chat_id, u=None, from_user=None) -> None:
    """Send the question or screen the volunteer is on once more, worded in
    the current language (use_lang). Changes nothing they did: same step,
    same answers, no new request. With no question open: the menu."""
    u = u if u is not None else get_user(chat_id)
    step = u.get("step")
    asked = {k: u.get(k) for k in ("_hist", "_nh")}  # (what ⬅️ Back knows: the same question again adds nothing)
    try:
        if not has_profile(u) or "_np" in u or step in SIGNUP_STEPS:
            resume_signup(chat_id, u, from_user)
            return
        if _resend_step(chat_id, u, step):
            return
    except (KeyError, ValueError, TypeError):
        logger.exception("Could not show the current question again; showing the menu")
    finally:
        if u.get("step") == step:
            for key, was in asked.items():
                if was is None:
                    u.pop(key, None)
                else:
                    u[key] = was
    ask_entry_choice(chat_id)


def _resend_step(chat_id, u: dict, step) -> bool:
    """The screen of one step, from the saved state alone. False: no question
    is open (the caller shows the menu)."""
    a = u.get("answers") if isinstance(u.get("answers"), dict) else {}
    today = _today()
    start = _range_start(u)

    def cal(min_date=None):
        year, month = u.get("cal_year"), u.get("cal_month")
        if not (isinstance(year, int) and isinstance(month, int) and 1 <= month <= 12):
            year, month = today.year, today.month
        return _cal_kb(year, month, min_date=min_date, u=u)

    td = u.get("_td") if isinstance(u.get("_td"), dict) else None
    if td and td.get("step") == step and td.get("first"):
        send_message(chat_id, *_typed_screen(td))  # "Is that right?" after a typed date
    elif step in _CAL_STEPS and u.get("_far"):
        send_message(chat_id, *_far_screen(datetime.date.fromisoformat(u["_far"])))
    elif step == "sickday":
        u["_sday"] = today.isoformat()
        send_message(chat_id, *_sick_day_screen())
    elif step == "sickpart":
        ask_today_part(chat_id)
    elif step == "part_of_day":
        ask_part_of_day(chat_id)
    elif step == "time_text":
        ask_time_text(chat_id)
    elif step == "reason":
        ask_reason(chat_id)
    elif step == "days":
        ask_cancel_start(chat_id)
    elif step == "single_day":
        send_message(chat_id, _single_day_text(u), cal())
    elif step == "first_day":
        send_message(chat_id, (T_dyn(_STEP2_OF_2) + "\n" if a.get("_step2") else "") + _first_day_text(u), cal())
    elif step == "range" and start is not None:
        send_message(chat_id, *_range_screen(u, start))
    elif step == "last_day" and start is not None:
        send_message(chat_id, _last_day_text(start), cal(min_date=start))
    elif step in ("early", "early_day") and u.get("_early"):
        rec = next((r for r in u.get("requests") or [] if r.get("ref") == u["_early"]), None)
        first, last = _rec_dates(rec or {})
        if first is None:
            return False
        first = max(first, today)
        if step == "early":
            send_message(chat_id, *_early_screen(u, first, last))
        else:
            send_message(chat_id, T("Tap the first day you <b>can come</b>:"), cal(min_date=first))
    elif step == "confirm":
        if not _answers_ok(u):
            return False
        if u.get("mode") == "B":
            send_message(chat_id, summary_text(u),
                         kb([[(T("Submit"), "confirm:yes"), (T("Start over"), "confirm:no")]]))
            return True
        ref = u.get("_last_ref")
        last = next((r for r in u.get("requests") or [] if ref and r.get("ref") == ref), None)
        if tracking_enabled() and (last is None or last.get("status") != "opened"):
            return False  # that form already went through (or is gone): nothing is open
        if SIMPLE and last is not None and _form_over(u, ref):
            return False  # "No, forget it" was tapped on the reminder: the menu, not that form again
        _send_confirm(chat_id, u, ref)  # the same request and the same link, never a second one
    elif step == "mine":
        show_my_absences(chat_id, u)
    elif step == "cancel_pick":
        recs = [r for r in active_shifts(u) if _waiting_back(u, r) is None]
        if len(recs) < 2:
            return False
        send_message(chat_id, *_cancel_pick_screen(recs))
    elif str(step or "").startswith("swap_") and SWAP_ENABLED:
        return _swap_reask(chat_id, u, keep_month=True)
    elif step == "trade_answer" and u.get("_trade") and SWAP_ENABLED:
        show_trade_offer(chat_id, u, u["_trade"])  # the other volunteer's Yes / No question
    elif step == "profile_view":
        show_profile(chat_id, u)
    else:
        return False
    return True


def _lang_update(update: dict, chat_id) -> bool:
    """A language button, /language, /gujarati, /english or a typed language
    word. Handled before everything else (no expiry, no old-button rule, no
    reset). True when the update was one of those."""
    cq = update.get("callback_query")
    if cq is not None:
        data = cq.get("data", "")
        if not data.startswith("lang:") or data[5:] not in i18n.LANGS:
            return False
        u = get_user(chat_id)
        answer_callback(cq["id"])
        if not is_double_tap(chat_id, cq["message"].get("message_id"), data) and not _too_quick(chat_id, cq["message"].get("message_id")):
            _hold_do(chat_id, u, cq["message"].get("message_id"))
            if SIMPLE:
                _tap_begin(chat_id, cq["message"].get("message_id"))
            try:
                set_lang(chat_id, u, data[5:], cq.get("from", {}))
            finally:
                _out.box = None
        return True
    message = update.get("message") or {}
    what = i18n.typed_lang(message.get("text")) if isinstance(message.get("text"), str) else None
    if what is None:
        return False
    u = get_user(chat_id)
    _hold_do(chat_id, u)
    if what == "ask":
        with use_lang(lang_for(chat_id)):
            ask_language(chat_id)
    else:
        set_lang(chat_id, u, what, message.get("from", {}))
    return True


def handle_command(chat_id, u, text, from_user):
    parts = text.split()
    cmd = parts[0].lower().split("@")[0]
    if cmd == "/start" and parts[1:] == ["sent"]:
        # Deep link t.me/<bot>?start=sent from the form's thank-you page.
        rec = mark_latest_sent(u)
        if rec is not None:
            send_message(chat_id, receipt_text(rec), _menu_kb())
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
            if u.get("step") != "trade_answer":
                # (a link that is over, and another volunteer's question waits here: that one, too)
                waiting = [q for q in _open_questions(chat_id) if q[2] != trade_code]
                if waiting:
                    show_trade_offer(chat_id, u, waiting[0][2])
            return True
        # No profile yet: set it up first, then show the offer.
        u["_pending_trade"] = trade_code
        found = _find_trade(trade_code)
        if not has_profile(u) and (not found or not _trade_open(found[2]) or not found[2].get("want_day")):
            # A dead link: say so now, not after phone, side and name.
            u.pop("_pending_trade", None)
            resume_signup(chat_id, u, from_user, T("That swap is no longer open.") + "\n")  # (final review: never the word "request")
            return True
    if cmd in ("/start", "/absence", "/trade", "/switch"):  # /switch (direct submit) is retired: just the menu
        if "_np" in u:
            cancel_profile_change(chat_id, u)
        elif has_profile(u):
            if needs_last_name(u):
                prompt_last_name_heal(chat_id, u)
                return True
            reset_answers(u)
            waiting = _open_questions(chat_id) if SWAP_ENABLED and cmd == "/start" else []
            if waiting:
                # Another volunteer's question waits for an answer: /start shows it first, whatever came with it.
                show_trade_offer(chat_id, u, waiting[0][2])
                return True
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


# Typed at any question of an absence or a swap (Dec 26: "Menu" typed at a swap question got "Please tap a date on the calendar").
_WORDS_MENU = {"menu", "main menu", "home", "start", "start over", "restart", "help", "?", "hi", "hello", "hey", "stop", "exit", "quit",
               "cancel", "never mind", "nevermind", "jsn", "jai swaminarayan", "jay swaminarayan"}
_WORDS_BACK = {"back", "go back"}
_BACK_AT = {"swap_give_part": "swgive:back", "swap_want_day": "swwant:backday", "swap_want_part": "swwant:back",
            "swap_how": "swhow:back", "swap_who": "back", "swap_ok": "swok:back"}
_IDLE_STEPS = (None, "", "entry", "mine", "profile_view", "trade_answer")  # no question of theirs is open: "back" is the menu
_TYPED_STEPS = set(_BACK_AT) | {"confirm", "mine", "profile_view", "trade_answer", "entry", None, "",
                                "swap_give_day", "sickday", "sickpart", "single_day", "first_day", "last_day", "part_of_day", "time_text", "early", "early_day"}


def _word_typed(chat_id, u, text, from_user) -> bool:
    """"Menu" and "Back" typed do what the buttons do, at every question."""
    step = u.get("step")
    if not SIMPLE or step not in _TYPED_STEPS or not has_profile(u) or "_np" in u:
        return False
    words = {_norm(w).strip(" .!/") for w in (text, to_latin(text))}
    if step == "confirm" and not any(r.get("ref") == u.get("_last_ref") and r.get("status") == "opened" for r in u.get("requests") or []):
        step = "entry"  # that form went through: they look at "Got it", not at "Is this right?"
    if step in _IDLE_STEPS + ("confirm",) and step != "trade_answer" and words & {"stop", "cancel", "never mind", "nevermind", "exit", "quit"}:
        return False  # (after a report "cancel" means that absence: _absence_typed)
    if text.strip() == "?" or words & _WORDS_MENU or text.strip().lower() == T_dyn(_CMD_MENU).lower():
        return handle_command(chat_id, u, "/start", from_user) is not False
    if step in _IDLE_STEPS and step != "trade_answer":
        said = {" ".join(re.sub(r"[^\w\s]", " ", w).split()) for w in words | {_norm(text)}}
        plain = lambda b: " ".join(re.sub(r"[^\w\s]", " ", _norm(b)).split())  # noqa: E731 (the button's own words, typed)
        for data, known in (("entry:swap", {"swap", "swap shift", "swap my shift", "swap shifts", plain(T_dyn(MENU_SWAP))} if SWAP_ENABLED else set()),
                            ("mine:list", {"my absences", "my absence", "absences", plain(T_dyn(MENU_MINE))})):
            if said & known:
                handle_callback(chat_id, u, data, from_user)
                return True
    if words & _WORDS_BACK and step != "swap_who":  # (there "back" is understood already)
        if step in _BACK_AT:
            handle_callback(chat_id, u, _BACK_AT[step], from_user)
        elif step in _IDLE_STEPS:
            handle_command(chat_id, u, "/start", from_user)
        elif _back_to(u):
            handle_callback(chat_id, u, f"goback:{step}", from_user)
        else:
            handle_command(chat_id, u, "/start", from_user)
        return True
    return False


def handle_text(chat_id, u, text, from_user):
    if text.strip().lower() == "profile":
        text = "/profile"
    if text.startswith("/"):
        if text.split()[:1] and text.split()[0].lower().split("@")[0] in (("/menu", "/help", "/back", "/cancel", "/stop") if SIMPLE and has_profile(u) and "_np" not in u else ("/menu",)):
            text = "/start"  # r5 vol: /menu is in the "/" list (ensure_commands)
        if handle_command(chat_id, u, text, from_user):
            return
        if _unknown_command(chat_id, u, text, from_user):  # r5 vol: never stored as an answer
            return
    step = u.get("step")

    if "_np" in u and _typed_cancel(text):
        cancel_profile_change(chat_id, u)
        return
    if SIMPLE and step in ("phone", "phone_check", "side") + tuple(_NAME_STEPS) and _norm(text).strip(" .!/") in _WORDS_MENU | _WORDS_BACK:
        # "Menu", "Hi", "Back" are not a name or a number: changing the details ends, a sign-up asks its question again.
        if "_np" in u:
            cancel_profile_change(chat_id, u)
        else:
            resume_signup(chat_id, u, from_user)
        return
    if step in ("full_name", "first_name_typed"):
        trouble = _name_trouble(text)
        first, last = ("", "") if trouble else split_full_name(text)
        if trouble in _NAME_NOTES:
            ask_full_name(chat_id, u, T_dyn(_NAME_NOTES[trouble]))
        elif not first or _too_short(first) or (last and _too_short(last)):
            ask_full_name(chat_id, u)
        elif last:
            _name_typed(chat_id, u, first, last, text, from_user)
        else:
            u["_guess_first"] = first
            u["step"] = "last_name_typed"
            send_message(chat_id, T("Thanks, {first}. And your <b>last name</b>?", first=html.escape(first, quote=False)) + _name_hint(),
                         _signup_kb(u, []))
        return
    if step in ("last_name_typed", "last_name_only"):
        first = _clean_name(u.get("_guess_first") or u.get("first_name", ""))
        trouble = _name_trouble(text)
        last = "" if trouble else last_name_from(text, first)
        if not first:
            ask_full_name(chat_id, u)
        elif trouble in _NAME_NOTES:
            ask_last_name_typed(chat_id, u, first, T_dyn(_NAME_NOTES[trouble]))
        elif not last or _too_short(last) or last.casefold() == first.casefold():
            # 'yes', 'H', '123', or the first name again: not a last name.
            ask_last_name_typed(chat_id, u, first)
        else:  # (last_name_only: the first name is Telegram's, not theirs, so a last name alone is shown back)
            both = step == "last_name_typed" and len(_clean_name(text).split()) == 1
            _name_typed(chat_id, u, first, last, f"{first} {text}" if both else text, from_user)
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
            _name_typed(chat_id, u, first, last, text, from_user)
        else:
            hint = T_dyn(_NAME_NOTES[trouble]) if trouble in _NAME_NOTES else T("Please tap ✅ Yes or ✏️ No.")
            resume_signup(chat_id, u, from_user, hint)
        return
    if step == "phone":
        phone = _typed_phone(text)
        if phone:
            # Typed the number instead of tapping the share button: show it
            # back first, a typed number can have a typo.
            u["_guess_phone"] = phone
            ask_phone_check(chat_id, u)
        elif SIMPLE and "_np" in u and text.strip().lower() in ("menu", "/menu", T_dyn(_CMD_MENU).lower()):
            cancel_profile_change(chat_id, u)  # changing the details: "Menu" leaves it, like the ❌ Cancel key
        else:
            send_message(chat_id, T_dyn(PHONE_HELP), _phone_kb(u))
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
            resume_signup(chat_id, u, from_user, T("Please tap ✅ Yes or ✏️ No."))
        return
    if step == "profile_view":
        if typed_yes(text):
            handle_callback(chat_id, u, "profile:reset", from_user)
            return
        if typed_no(text):
            _back_to_menu(chat_id, u)
            return
        u["step"] = step = "entry"
    if _word_typed(chat_id, u, text, from_user):
        return
    if _absence_typed(chat_id, u, text, step):  # absence / cancel / undo screens
        return
    if step in ("single_day", "first_day", "last_day"):
        typed = _parse_mdy(text.strip())
        if typed is None or typed < _today() or (step == "last_day" and _range_start(u) and typed < _range_start(u)):
            # "ok", "saturday", a past date: don't save it as the date.
            send_message(chat_id, T_dyn(TAP_CALENDAR), kb([[(T("🏠 Menu"), "latest:menu:")]]))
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
            ask_side(chat_id, T("Please tap one of the two buttons."))
        return
    if step in ("sickday", "sickpart", "part_of_day"):
        send_message(chat_id, T_dyn(TAP_BUTTONS), kb([[(T("🏠 Menu"), "latest:menu:")]]))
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
                "reason": "Sick" if "sick" in to_latin(text).lower() else "",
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
    if SWAP_ENABLED and has_profile(u) and "_np" not in u and u.get("step") == "swap_who" and _swap_ready(u.get("_swap") or {}):
        # "Who are you swapping with?" is open: this card is the OTHER volunteer's.
        _who_contact(chat_id, u, contact)
        return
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
        send_message(chat_id, T("Please share your own number with the button below."), _phone_kb(u))
        return
    phone = "".join(ch for ch in i18n.gu_digits(contact.get("phone_number")) if ch.isdigit())
    if len(phone) < 7:
        resume_signup(chat_id, u, from_user, T("Please use the buttons, or type your answer."))
        return
    if not owner:
        # r5 vol (reality a #6): the Share button always sends contact.user_id = the sender. A card
        # WITHOUT it comes from the attach menu / the address book (a relative, anybody): never saved
        # as the volunteer's own number unasked. "Is this your number?" Yes / No.
        u["_guess_phone"] = phone
        ask_phone_check(chat_id, u)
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
    if kind == "goback":  # (an older message's Back never gets here: _vol_tap_gate)
        _go_back(chat_id, u, value, from_user)
        return

    # ONE guard for every old button: nothing but sign-up works without a
    # complete profile, and nothing is stored.
    if kind == "appr":
        send_message(chat_id, T("Only the coordinators' group can answer this."),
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
            send_message(chat_id, T_dyn(PHONE_HELP), _phone_kb(u))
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
                if not was_new:
                    with _req_lock:
                        _keep_who(chat_id, u)
                if np is not None:
                    # Profile change finished: only now replace the old one.
                    u["phone"] = np.get("phone") or u.get("phone")
                    u["side"] = np.get("side") or u.get("side")
                u["first_name"] = first
                u["last_name"] = last
                reset_answers(u)
                if SWAP_ENABLED and (was_new or np is not None):
                    waiting = _claim_questions(chat_id, u)  # asked before they signed up: the question comes first
                    if waiting and not u.get("_pending_trade"):
                        u["_pending_trade"] = waiting
                if was_new:
                    u["_hello"] = T("You're all set, {first}. 🙏", first=html.escape(f"{first} {last}" if SIMPLE else first, quote=False)) + "\n"
                elif np is not None:
                    u["_hello"] = T("Your details are updated. 🙏") + "\n"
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
    if kind == "swstop" and SWAP_ENABLED:
        swap_stop_ask(chat_id, u, value)
        return
    if kind == "swundo" and SWAP_ENABLED:
        undo_swap_cancel(chat_id, u, value)
        return
    if kind == "swdrop" and SWAP_ENABLED:
        withdraw_swap(chat_id, u, value)
        return
    if kind == "swcancel" and SWAP_ENABLED:
        cancel_approved_swap(chat_id, u, value)
        return
    if SWAP_ENABLED and kind in ("latest", "mine") and value.startswith("undo:") and swap_undo(chat_id, u, value[5:]):
        return
    if kind in ("swgive", "swto", "swwant", "swhow", "swwho", "swok", "trade") and SWAP_ENABLED:
        handle_swap_callback(chat_id, u, kind, value, message_id)
        return

    if _absence_callback(chat_id, u, kind, value, message_id):  # absence / cancel / undo buttons
        return
    if kind == "entry":
        first = u.get("_hist") or []
        came = ({k: u[k] for k in ("_hist", "_kept") if u.get(k)} if value == "planned" and u.get("step") == "sickday"
                and first and first[-1].get("step") == "sickday" else {})  # "📅 Another day": Back leads to that question
        if value == "swap" and SIMPLE and _simple_swaps(chat_id, u):
            return
        reset_answers(u)
        u.update(came)
        if value in ("swap", "swapnew") and SWAP_ENABLED:
            ask_swap_give_day(chat_id, u)
        elif value == "sick":
            ask_sick_day(chat_id, u)
        elif value == "planned" and SIMPLE and not came:  # (a button of an older menu)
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
            opened, u["_calm"] = not u.get("_calm"), True
            min_date = _range_start(u) if u.get("step") == "last_day" else None
            if message_id:
                edit_markup(chat_id, message_id, _swap_cal_markup(u, year, month) if u.get("step") in ("swap_give_day", "swap_want_day")
                            else build_calendar_kb(year, month, min_date=min_date))
                if SIMPLE and opened:
                    _changed_under(chat_id, message_id)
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
                    edit_message(chat_id, message_id, T("📅 Coming on <b>{day}</b>", day=_nice(picked)) if u.get('_cancel')
                                 else T("📅 Away on <b>{day}</b>", day=_nice(picked)))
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
                        T("First day: <b>{day}</b>\nNow tap your last day:", day=_nice(picked)),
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
                    edit_message(chat_id, message_id, T("📅 Coming <b>{dates}</b>", dates=label) if u.get('_cancel')
                                 else T("📅 Away <b>{dates}</b>", dates=label))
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
    if isinstance(update, dict) and "my_chat_member" in update:
        return handle_my_chat_member(update)  # r5 group: the bot was removed from / put back into a group
    update = _clean_update(update)
    if update is None:
        return  # not for this bot
    if _update_repeat(update):
        # Telegram sent it a second time: it was handled (or is finished by
        # resume_after_restart). A tap still gets its answer, so the button
        # does not keep spinning.
        cq = update.get("callback_query")
        if isinstance(cq, dict) and cq.get("id"):
            answer_callback(cq["id"])
        return
    try:
        with _chat_turn(update):  # r5 vol: one chat = one update at a time, in the order they arrived
            _dispatch_update(update)
            _sweep_all_forms()
    finally:
        # Persist after every update, whatever happened -- see DATA_DIR /
        # load_users() / save_users() above. It's exactly what stops a
        # container sleep/restart from losing phone/name/side or an
        # in-progress report.
        _touch(update)
        save_users(sync=False)


# r5 vol (reality a #5): the webhook runs one thread per update and Telegram keeps up to 10 connections
# open, so two updates of ONE chat (an album, two fast taps, a contact followed by a tap) were handled
# at the same moment on the same record. Now each chat (a volunteer's, and a coordinators' group) has a
# line: updates are handled one after another, first come first served. Different chats never wait for
# each other. Nobody waits for ever: after CHAT_TURN_WAIT seconds an update goes ahead anyway.
CHAT_TURN_WAIT = 60.0
_chat_lines: dict = {}
_chat_lines_lock = threading.Lock()
_chat_held = threading.local()


def _update_chat(update):
    if not isinstance(update, dict):
        return None
    for key in ("callback_query", "message", "edited_message"):
        holder = update.get(key)
        if isinstance(holder, dict):
            msg = holder.get("message") if key == "callback_query" else holder
            chat = msg.get("chat") if isinstance(msg, dict) else None
            if isinstance(chat, dict) and _is_chat_id(chat.get("id")):
                return chat["id"]
    return None


class _chat_turn:
    def __init__(self, update):
        self.chat = _update_chat(update)
        self.me = None

    def __enter__(self):
        held = getattr(_chat_held, "chats", None)
        if held is None:
            held = _chat_held.chats = set()
        if self.chat is None or self.chat in held:
            return self  # (no chat, or this thread already has this chat's turn)
        self.me = threading.Event()
        with _chat_lines_lock:
            line = _chat_lines.setdefault(self.chat, [])
            line.append(self.me)
            first = line[0] is self.me
        if not first and not self.me.wait(CHAT_TURN_WAIT):
            logger.error("An update waited %d s for its chat's turn; handled anyway", int(CHAT_TURN_WAIT))
        held.add(self.chat)
        return self

    def __exit__(self, *exc):
        if self.me is None:
            return False
        _chat_held.chats.discard(self.chat)
        with _chat_lines_lock:
            line = _chat_lines.get(self.chat) or []
            if self.me in line:
                line.remove(self.me)
            if line:
                line[0].set()
            else:
                _chat_lines.pop(self.chat, None)
        return False


def _run_update(update) -> None:
    """Thread target for one webhook update: nothing escapes the thread."""
    try:
        process_update(update)
    except Exception:  # noqa: BLE001
        logger.exception("Handling an update failed")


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
        if kind == "fc" and data.startswith("fc:yes:"):
            # r5 vol: keep the form button ("Open the form again") under the question they answered Yes to
            keep = [row for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []) if any(b.get("url") for b in row)]
            edit_markup(chat_id, message_id, {"inline_keyboard": keep})
            return
        if kind == "confirm":
            # Keep the summary's formatting; just take the buttons away.
            edit_markup(chat_id, message_id, {"inline_keyboard": []})
            return
        if kind in ("change", "swstop"):
            # Step 2 of "Change it": keep the form button (step 1 may not be
            # submitted yet), drop the rest. Same for "Cancel this swap" under
            # a form / share button: "No, keep it" must not have cost the button.
            keep = [row for row in (msg.get("reply_markup") or {}).get("inline_keyboard", [])
                    if any(b.get("url") for b in row)]
            if SIMPLE and kind == "swstop":
                keep = _menu_kb()["inline_keyboard"]  # (↩️ Undo brings ✅ Finish back)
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
        edit_message(chat_id, message_id, T("{question}\nYou chose: <b>{choice}</b>", question=html.escape(text, quote=False),
                                            choice=html.escape(label, quote=False)))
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
    """One update, worded for whoever it comes from: a volunteer's private
    chat in that volunteer's language, a group in English. Messages this
    update causes for OTHER people are worded for them where they are built
    (use_lang(lang_for(recipient)))."""
    holder = update.get("callback_query") or update.get("message")
    msg = (holder.get("message") if "callback_query" in update else holder) if isinstance(holder, dict) else None
    chat = msg.get("chat") if isinstance(msg, dict) else None
    if not isinstance(chat, dict) or (chat.get("type") or "private") != "private":
        with use_lang("en"):
            return _dispatch_inner(update)
    if GUJARATI_ENABLED and _lang_update(update, chat.get("id")):
        return None
    with use_lang(lang_for(chat.get("id"))):
        if not SIMPLE or not _is_chat_id(chat.get("id")):
            return _dispatch_inner(update)
        was = _turn_begin(chat["id"], update)
        try:
            return _dispatch_inner(update)
        finally:
            _turn_end(chat["id"], was)
            if "callback_query" not in update:
                _wipe_word(chat["id"], msg)


def _wipe_word(chat_id, msg: dict) -> None:
    """A key under the message box ("⬅️ Back") is posted by Telegram as if the volunteer had typed it. Once it is answered,
    that bubble goes away again; "Menu", "Hi" and the like typed by hand too. Everything else they write stays."""
    text, mid = msg.get("text"), msg.get("message_id")
    if not isinstance(text, str) or not isinstance(mid, int) or len(text) > 40 or not has_profile(users.get(chat_id) or {}):
        return
    letters = lambda x: "".join(ch for ch in str(x or "").lower() if ch.isalpha() or unicodedata.category(ch).startswith("M"))  # noqa: E731
    known = {letters(w) for w in _WORDS_MENU | _WORDS_BACK} | {letters(f(w)) for w in (BACK, CANCEL_TEXT, _CMD_MENU) for f in (str, lambda w: i18n.GU.get(w) or w)}
    if KEEP_MESSAGES and "\u2b05" not in text:
        return  # (they typed it themselves: it stays. Only the ⬅️ Back key's own bubble goes)
    if letters(text) in known - {""}:
        try:
            call("deleteMessage", {"chat_id": chat_id, "message_id": mid})
        except Exception:  # noqa: BLE001 -- only tidying up
            logger.exception("Could not remove a typed word")


def _dispatch_inner(update: dict):
    if "callback_query" in update:
        cq = update["callback_query"]
        chat_id = cq["message"]["chat"]["id"]
        message_id = cq["message"].get("message_id")
        if (cq["message"]["chat"].get("type") or "private") != "private":
            # A group: only swap approvals happen here.
            data = cq.get("data", "")
            if data.startswith("appr:") and SWAP_ENABLED:
                if _too_quick(chat_id, message_id, data):  # (the second half of a double tap on Decline undid it)
                    answer_callback(cq["id"], "This just changed. Please look again.")
                    return
                toast = None
                try:
                    toast = handle_approval_tap(chat_id, message_id, data, cq.get("from", {}))
                finally:
                    if SIMPLE and message_id:
                        _changed_under(chat_id, message_id)
                    answer_callback(cq["id"], toast)  # every tap gets a short answer
                _flush_group_outbox()  # the group is reachable: send notes that were kept
            else:
                answer_callback(cq["id"], "Please message the bot directly.")
            return
        u = get_user(chat_id)
        if _too_quick(chat_id, message_id, cq.get("data", "")):
            with use_lang(lang_for(chat_id)):
                answer_callback(cq["id"], "" if _too_quick(chat_id, message_id) else T("Please tap once more."))  # a double tap: its second half landed on the next question's buttons
            return
        data = str(cq.get("data", ""))
        if u.get("_held_tap") and data == f"swstop:{u['_held_tap'].get('v')}" and message_id == u["_held_tap"].get("mid"):
            answer_callback(cq["id"])  # a late second tap on Cancel: "Swap cancelled" and its Undo stay
            return
        if u.get("_held_tap") and not data.startswith("swstop:undo:") and not _tap_repeat(chat_id, message_id, data):
            if data.startswith("trade:yes:") and u["_held_tap"].get("v") == "trade:nosure:" + data[10:]:
                u.pop("_held_tap")  # asked once more meanwhile, and now it is a Yes
            else:
                _hold_do(chat_id, u, message_id)
        if SIMPLE:
            _tap_begin(chat_id, message_id)
        try:
            gated = _vol_tap_gate(chat_id, u, cq, message_id)  # r3 vol: idle step / stray tap, answered there
        finally:
            _out.box = None
        if gated:
            return
        answer_callback(cq["id"])
        if is_double_tap(chat_id, message_id, cq.get("data", "")):
            return
        _prev_contact.pop(chat_id, None)
        _expire_swaps(chat_id, u)
        if not str(cq.get("data", "")).startswith("fc:"):  # ("I pressed Submit" about that very form: it is theirs)
            _adopt_old_swaps(chat_id, u, message_id)
        _tap_begin(chat_id, message_id)  # r5 vol: the old buttons go AFTER the next screen is out (_tap_end below)
        try:
            handle_callback(chat_id, u, cq.get("data", ""), cq.get("from", {}), message_id)
        except (KeyError, ValueError, TypeError):
            logger.exception("Stale or unexpected button; back to the menu")
            if has_profile(u):
                reset_answers(u)
                _say_first(chat_id, T_dyn(NOTE_STALE))
                ask_entry_choice(chat_id)
            else:
                u["step"] = "phone"
                start_profile(chat_id)
        _tap_end(chat_id, cq)
        return

    message = update.get("message")
    if not message:
        return  # (r5 vol: also an edited_message -- an edit of an earlier answer is ignored on purpose)
    chat_id = message["chat"]["id"]
    if (message["chat"].get("type") or "private") != "private":
        # A group: never start a conversation there. /chatid tells an admin
        # the number to put in SWAP_APPROVAL_CHAT.
        if _group_service(chat_id, message):
            return  # r5 group: Telegram upgraded the group (its id changed); open items were posted again
        if (message.get("text") or "").split("@")[0].strip().lower() == "/chatid":
            send_message(chat_id, _chatid_text(chat_id))
        elif SWAP_ENABLED:
            handle_group_text(chat_id, message.get("text") or "", message)  # /todo, /help; everything else is ignored silently
        return
    u = get_user(chat_id)
    if u.get("_held_tap"):
        _hold_do(chat_id, u)
    if SIMPLE:
        u.pop("_last_mid", None)  # (what was above the answer goes in _turn_end)
    _dispatch_message(chat_id, u, message)


def _dispatch_message(chat_id, u: dict, message: dict) -> None:
    """A message in a volunteer's private chat."""
    _vol_idle(u)  # r3 vol: a question left open for 30 minutes is dropped
    _expire_swaps(chat_id, u)
    _adopt_old_swaps(chat_id, u)
    repeat = _prev_contact.pop(chat_id, False)  # the update just before this one was a contact too
    asked = u.pop("_asked", None)  # the newest message here is another volunteer's Yes / No question

    if "users_shared" in message or "user_shared" in message:
        handle_users_shared(chat_id, u, message, message.get("from", {}))  # 👥 Choose from my contacts
        return
    if "contact" in message:
        _prev_contact[chat_id] = True
        handle_contact(chat_id, u, message["contact"], message.get("from", {}), repeat)
        return

    text = message.get("text", "")
    if text and asked and _answer_typed(chat_id, u, asked, text):
        return
    if text and _late_day_word(chat_id, u, message, text):  # r5 vol: "sick today", delivered the next day
        return
    if text:
        handle_text(chat_id, u, text, message.get("from", {}))
    else:
        handle_other(chat_id, u, message, message.get("from", {}))


# --------------------------------------------------------------------------
# Round 5, volunteer side: the form clock (reality d: B1-B4, B8, B10, B11, B15, B16, S2, S3; c: #1)
# --------------------------------------------------------------------------
# The bot cannot see a tap on the form button, the form opening, or Submit. It
# knows a form went through only when the flow reports a result. So every
# last-step screen (absence, cancel, undo, both steps of "Change dates", an
# approved swap) starts a clock on its request record, kept in the saved state
# (rec["fc"]) and driven by form_tick() once a minute:
#   10 min without a result  -> the volunteer is ASKED (a pushed, queued message)
#                               "Did you press Submit on the form for <dates>?"
#   Yes                      -> thanked; 20 min later (5 when the shift is today
#                               or tomorrow morning) still no result: ONE item in
#                               the coordinators' group + ONE owner alert
#   no answer for 2 h        -> one reminder (never at night; sooner before a shift)
#   shift time or 24 h       -> closed with a final message. Never silently.
# A result that arrives at any point is handled as always (the record still
# matches for MATCH_WINDOW), and closes the coordinators' item.
FORM_ASK_AFTER = datetime.timedelta(minutes=10)
FORM_ESCALATE_AFTER = datetime.timedelta(minutes=20)
FORM_ESCALATE_SOON = datetime.timedelta(minutes=5)     # the shift is today or tomorrow morning
REFUSED_AFTER = datetime.timedelta(hours=1)
FORM_REMIND_AFTER = datetime.timedelta(hours=2)
FORM_REMIND_MIN = datetime.timedelta(minutes=20)
FORM_CLOSE_AFTER = datetime.timedelta(hours=24)
FORM_CLOSE_MIN = datetime.timedelta(hours=3)           # never closed sooner than this after its screen
FORM_LEGACY = datetime.timedelta(hours=72)             # older than this with no clock: a form of an earlier build
LINK_UNOPENED_AFTER = datetime.timedelta(hours=3)      # a swap link that nobody opened: the asker is told once
PENDING_STALE = datetime.timedelta(days=3)
PENDING_NEAR_DAYS = 7
FORM_TICK_SECONDS = 60
_NOT_DONE_HEAD = N("⚠️ <b>NOT done yet: one more step</b>")
_ONE_MORE_STEP = N("👉 Tap the button below, then press the <b>Submit</b> button at the very bottom of the form.")
_DONE_ONLY_WHEN = N("You are done only when the form page says “Jai Swaminarayan”.")
_WILL_MESSAGE = N("I'll message you here when the form reaches me (usually a minute).")
_NOT_HEARD = N("I haven't heard from the form yet.")
_FC_YES = N("✅ Yes, I pressed Submit")
_FC_OPEN = N("👉 Open the form again")
_FC_NO = N("❌ I don't need it")
_FC_ASK = {"absence": N("Did you press <b>Submit</b> on the form for {when}?"),
           "back_in": N("Did you press <b>Submit</b> on the form to say you can come {when}?"),
           "swap": N("Did you press <b>Submit</b> on the form for your swap ({when})?")}
_S_ASK = {"absence": N("Did you press <b>Submit</b>? {when}"),
          "back_in": N("Did you press <b>Submit</b>? You can come: {when}"), "swap": _FC_ASK["swap"]}
_FC_REMIND = N("⏰ I still haven't heard from the form for {when}. Did you press <b>Submit</b> on the form?")
_FC_FINAL = {"absence": N("I never heard from the form for {when}. If you still can't come, please tell a coordinator or start again."),
             "back_in": N("I never heard from the form for {when} (you can come). If you want to come, please tell a coordinator "
                          "or start again."),
             "swap": N("I never heard from the form for your swap ({when}). As far as I know your shift has NOT changed. "
                       "Please tell a coordinator.")}
_FC_TOLD = N("I still have not received your form for {when}. I've told the coordinators so nobody misses it.")
_FC_NOT_TOLD = N("I still have not received your form for {when}. I could not tell the coordinators myself: "
                 "please tell a coordinator, so nobody misses it.")
_C2_ASK_ON = N("✅ You are back on the schedule for {when}.\n⚠️ <b>You have NOT reported new dates yet.</b>")
_C2_ASK = N("⚠️ <b>You have NOT reported new dates yet.</b> (You were changing {when}.)")
_C2_FINAL = N("⚠️ You never reported new dates after cancelling {when}. You are <b>NOT marked off for any new dates</b>. "
              "If you will be away, please report it from the menu.")
# v4 simple: shorter, and every button they name is under them.
_S_FINAL = {"absence": N("⚠️ I never got your form for {when}. If you still can't come, tap <b>🤒 Can't come</b>."),
            "back_in": N("⚠️ I never got your form to say you can come {when}. If you still want to come, tap <b>🗓 My absences</b>."),
            "swap": N("⚠️ I never got your swap form, so as far as I know your shift has <b>NOT changed</b>: {when}. "
                      "Please call a coordinator.")}
_S_NOT_TOLD = N("⚠️ Your form for {when} did not reach me. Please call a coordinator.")
_S_C2_ASK = N("<b>Away on another day?</b>")
_form_stats = {"last_result": ""}  # r5 ops reads form_clock_stats()


def _fc_kind(rec: dict) -> str:
    if rec.get("swap") or rec.get("swap_aid"):
        return "swap"
    return "back_in" if rec.get("kind") == "back_in" else "absence"


def _shift_start(rec: dict) -> "datetime.datetime | None":
    """When the first shift of this request starts, in UTC: 7:00 New York on
    its first day (12:00 for an afternoon). The bot has no shift times; this
    is 'the morning of' / 'noon of' the day."""
    first, _last = _rec_dates(rec)
    if first is None:
        return None
    hour = 12 if rec.get("part_of_day") == PART_LABELS["pm"] else 7
    guess = datetime.datetime(first.year, first.month, first.day, hour, tzinfo=datetime.timezone.utc)
    offset = _coord_local(guess).utcoffset() or datetime.timedelta(hours=-5)
    return guess - offset


def _shift_soon(rec: dict) -> bool:
    """The shift is today, or tomorrow morning."""
    first, _last = _rec_dates(rec)
    today = _today()
    if first is None:
        return False
    return first <= today or (first == today + datetime.timedelta(days=1) and rec.get("part_of_day") != PART_LABELS["pm"])


def _form_url_of(u: dict, rec: dict) -> str:
    if rec.get("form_url"):
        return rec["form_url"]
    try:
        return _unsent_url(u, rec) if rec.get("swap_aid") and rec.get("part_of_day") in _PART_KEY else ""
    except Exception:  # noqa: BLE001
        return ""


def _open_forms(u: dict) -> list:
    """Every request of this volunteer whose last-step screen was shown and
    for which no result has come and the clock is not closed (any date: a
    form for a day that has passed still gets its final message)."""
    reqs = u.get("requests") or []
    out = []
    for r in reqs:
        # ("sent": she came back through the thank-you page's link. That is her word, not a result: same clock.)
        if (not isinstance(r, dict) or r.get("status") not in ("opened", "sent") or r.get("rid") or r.get("gone") or r.get("swap_off")
                or r.get("superseded") or (r.get("fc") or {}).get("closed") or r.get("hand") or (r.get("auto") or {}).get("s") in ("wait", "handed")):
            continue
        if r.get("swap") or r.get("swap_aid"):
            if (not SWAP_ENABLED or not r.get("swap_aid") or r.get("kind") != "absence" or r.get("part_of_day") not in _PART_KEY
                    or any(x is not r and x.get("swap_aid") == r["swap_aid"] and x.get("kind") == "absence" and x.get("ref") != (r.get("undoes") or 0)
                           and not x.get("superseded") and x.get("status") in ("sent", "applied", "pending", "review")
                           for x in reqs)):
                continue
        elif not r.get("form_url") and r.get("status") != "sent":
            continue
        out.append(r)
    return out


def _fc_due(rec: dict, now, quiet: bool) -> "str | None":
    """What the clock of one open form asks for right now."""
    created = _created(rec)
    if created is None:
        return None
    fc = rec.get("fc") or {}
    if rec.get("auto") or _nf_said(rec):
        # The bot sent this form itself: counted from then (the swap may be much older), and never "I never got your form".
        sent = _when(fc.get("claimed"))
        late = sent is not None and now - sent >= (FORM_ESCALATE_SOON if _shift_soon(rec) else FORM_ESCALATE_AFTER)
        return "escalate" if late and not fc.get("esc") else None
    start = _shift_start(rec)
    close_at = created + FORM_CLOSE_AFTER
    if start is not None:
        close_at = min(close_at, max(start, created + FORM_CLOSE_MIN))
    since = _when(_ops.get("fc_since"))
    if not fc and (now - created > FORM_LEGACY or (since is not None and created < since)):
        return "drop"  # shown by a build without the clock: closed quietly, no message to anybody
    if SIMPLE and _fc_kind(rec) != "swap":
        first, last = _rec_dates(rec)
        if last is None or (last if rec.get("kind") == "back_in" else first) < _today():
            return "close"  # its day is over: off the menu, and nothing is said
        if now >= close_at and rec.get("status") == "sent" and not fc.get("claimed"):
            return "reopen"
        if rec.get("refused") and not fc.get("claimed") and not fc.get("esc"):  # (they confirmed it, the bot could not send it, and they did not either)
            soon = _shift_soon(rec)
            if now - (_when(rec["refused"]) or now) >= (FORM_ESCALATE_AFTER if soon else REFUSED_AFTER) and (soon or not quiet):
                return "escalate"
    elif now >= close_at:
        return None if quiet else "close"
    asked = _when(fc.get("asked"))
    if asked is None and SIMPLE and _fc_kind(rec) == "swap":
        # (one reminder only, so not ten minutes after "approved", which they may not even have read)
        due = created + FORM_REMIND_AFTER
        if start is not None:
            due = min(due, max(created + FORM_REMIND_MIN, start - datetime.timedelta(hours=1)))
        return "ask" if now >= due and not quiet else None
    if asked is None:
        return "ask" if now - created >= FORM_ASK_AFTER else None
    claimed = _when(fc.get("claimed"))
    if claimed is not None:
        if fc.get("esc"):
            return None
        return "escalate" if now - claimed >= (FORM_ESCALATE_SOON if _shift_soon(rec) else FORM_ESCALATE_AFTER) else None
    if fc.get("rem") or SIMPLE:  # (simple: they were asked once; the next message is the last one)
        return None
    due = asked + FORM_REMIND_AFTER
    if start is not None:
        due = min(due, max(asked + FORM_REMIND_MIN, start - datetime.timedelta(hours=1)))
    return "remind" if now >= due and not quiet else None


def _fc_rows(u: dict, rec: dict) -> list:
    """The three answers under the question, as data (worded when it goes out)."""
    ref, url = rec.get("ref"), _form_url_of(u, rec)
    if _nf_ask(rec):  # (the same two as on the menu)
        go, no = (_L(N("❌ Finish cancelling")), _L(N("🔁 Keep my swap"))) if _of_swap(rec) else (_L(_FINISH), _L(FORGET_BTN))
        return [[[go, f"nf:go:{ref}"]], [[no, f"unsent:no:{ref}"]]]
    rows = [[[_L(_FC_YES), f"fc:yes:{ref}"]]]
    if url:
        rows.append([{"t": _L(_FC_OPEN), "url": url}])
    if _fc_kind(rec) == "swap":
        rows.append([[_L(SWAP_CANCEL), f"swstop:swcancel:{rec.get('swap_aid')}"]])
    else:
        rows.append([[_L(_FC_NO), f"fc:no:{ref}"]])
    return rows


def _fc_when(chat, rec: dict):
    """The request's dates as data (worded in the reader's language when sent)."""
    return {"f": "recwhen", "a": [chat, rec.get("ref")]}


def _recwhen_say(chat, ref) -> str:
    rec = next((r for r in (users.get(chat) or {}).get("requests") or [] if r.get("ref") == ref), None)
    if rec is None:
        raise KeyError("the request of a queued question is gone")
    return _esc(_rec_when(rec))


def _helper(name):
    """A helper another area owns (alert_owner: r5 ops; post_group_todo / close_group_todo: r5 group), or None."""
    fn = globals().get(name)
    return fn if callable(fn) else None


def _owner_alert(key: str, text: str) -> None:
    try:
        globals().get("alert_owner", lambda *a, **k: None)(key, text)
    except Exception:  # noqa: BLE001 -- an alert never stops the clock
        logger.exception("alert_owner failed")


def _group_todo(side, title: str, lines: list, key: str, say=None) -> bool:
    """One item for the coordinators. True only when it was really handed over."""
    fn = _helper("post_group_todo")
    if fn is None:
        logger.error("No way to tell the coordinators (%s): post_group_todo is not available", title)
        return False
    try:
        return fn(side, title, lines, key, **({"say": say} if say else {})) is not False
    except Exception:  # noqa: BLE001
        logger.exception("post_group_todo failed")
        return False


def _group_todo_close(key: str, note: str) -> None:
    fn = _helper("close_group_todo")
    if fn is None:
        return
    try:
        fn(key, note)
    except Exception:  # noqa: BLE001
        logger.exception("close_group_todo failed")


@english
def _todo_lines(u: dict, rec: dict) -> list:
    """Who and what, in English, for the coordinators' group (no phone, no email)."""
    u = _then(u, rec)
    side = T_dyn(SIDE_SHORT[u["side"]]) if u.get("side") in SIDE_SHORT else ""
    who = f"{_full_name(u)} · {side}" if side else _full_name(u)
    what = {"absence": "Absence", "back_in": "Can come after all", "swap": "Swap, gives up"}[_fc_kind(rec)]
    return [who, f"{what}: {_rec_when(rec)}"]  # plain text: post_group_todo escapes it once


def form_tick() -> bool:
    """The form clock, once a minute (see the comment above). Everything it
    needs is on the request records, so it carries on after a restart. True
    when something changed (the caller saves)."""
    now = _utcnow()
    quiet = _quiet_hours(now)
    acts, links = [], []
    with _req_lock:
        for chat, u in list(users.items()):
            if not isinstance(u, dict) or not _is_chat_id(chat) or chat <= 0 or not has_profile(u):
                continue
            busy = _in_a_question(chat, u, now)
            for rec in _open_forms(u):
                what = _fc_due(rec, now, quiet)
                if what and not (busy and what in ("ask", "remind", "close")):
                    acts.append((what, chat, u, rec))
            acts += [(what, chat, u, rec) for what, rec in _slow_items(u, now) if not (busy and what in ("c2ask", "c2close"))]
            if SWAP_ENABLED and not quiet:
                for code, t in (u.get("trades") or {}).items():
                    made = _when(t.get("created")) if isinstance(t, dict) else None
                    if (not SIMPLE and made is not None and t.get("link") and not t.get("shown") and not t.get("opened") and not t.get("link_nudged")
                            and not _is_chat_id(t.get("to")) and now - made >= LINK_UNOPENED_AFTER and _trade_open(t)):
                        t["link_nudged"] = True
                        links.append((chat, u, code, t))
    for chat, u, code, t in links:
        try:
            # reality a #2: the share button only puts a DRAFT into the other chat; nothing is sent until Send is pressed
            # (as data: worded in the language she reads when it goes out -- it may wait in the queue)
            share = _share_url(u, code, t)
            rows = [[{"t": _L(_SEND_BTN), "url": share}]] if share else []
            rows += ([] if SIMPLE else [[[_L(N("👥 Didn't get it? Choose them")), f"trade:pick:{code}"]]]) + [[[_L(SWAP_CHANGE), f"trade:change:{code}"]],
                     [[_L(SWAP_CANCEL), f"swstop:trade:cancel:{code}"]], [[_L(N("🏠 Menu")), "trade:menu"]]]
            _tell(chat, _L(N("🟡 Nobody has opened your swap question for {shift} yet. It is only sent once you press Send ➤ "
                             "in their chat."), shift=_L_shift(t["give_day"], t["give_part"])), rows, key=f"linknudge:{code}", quiet=True)
        except Exception:  # noqa: BLE001
            logger.exception("The reminder about an unopened swap link failed")
    stamp = now.isoformat(timespec="seconds")
    for what, chat, u, rec in acts:
        try:
            _fc_act(what, chat, u, rec, stamp)
        except Exception:  # noqa: BLE001 -- one record never stops the others
            logger.exception("The form clock failed for one request")
    return bool(acts or links)


def _fc_final_rows(kind: str) -> list:
    """v4 simple: under the last message about a form that never came: the button it names."""
    first = {"absence": [[[_L(N("🤒 Can't come")), "entry:sick"]]], "back_in": [[[_L(MENU_MINE), "mine:list"]]]}
    return first.get(kind, []) + _L_MENU_ROW


def _fc_act_simple(what: str, chat, u: dict, rec: dict) -> bool:
    """v4 simple: the volunteer's messages of the form clock, one per form (each takes the place of the last)."""
    ref, kind = rec.get("ref"), _fc_kind(rec)
    when = _fc_when(chat, rec)
    owner = users.get(rec.get("swap_owner")) or {}
    tag = _sw_tag(rec["swap_aid"], (owner.get("approvals") or {}).get(rec["swap_aid"])) if kind == "swap" and rec.get("swap_aid") else f"fc:{ref}"
    if what == "ask" and _nf_ask(rec) and (u.get("_tags") or {}).get(tag) != u.get("_last_mid"):
        pass  # (they went on from "Is this right?" to the menu, and it says "Not finished")
    elif what == "ask":
        _tell(chat, {"f": "nf", "a": [chat, ref, "left"]} if _nf_ask(rec) else _L(_S_ASK[kind], when=when), _fc_rows(u, rec), key=f"fq:{ref}", tag=tag)
    elif what == "close":
        if kind == "swap":  # (an absence: asked once, and it stays on the menu until its day is over; nothing more is said)
            _tell(chat, _L(_S_FINAL[kind], when=when), _fc_final_rows(kind), key=f"fx:{ref}", quiet=True, tag=tag)
    elif what == "c2ask":
        _tell(chat, _L(_S_C2_ASK),
              [[[_L(REPORT_NEW), "change:new"]], [[_L(N("❌ No new dates")), f"change:none:{ref}"]]], key=f"c2:{ref}", tag=_result_tag(u, rec))
    elif what == "c2close":
        pass  # ("You cancelled Mon. Will you be away on another day?" is on the screen: it already says everything)
    else:
        return False
    return True


def _cancel_of(rec: dict) -> "dict | None":
    """The cancel form of this request that was really sent (not only opened)."""
    mine = (users.get(_ref_index.get(rec.get("ref"))) or {}).get("requests") or []
    return next((x for x in mine if x.get("kind") == "back_in" and rec.get("ref") and x.get("cancels") == rec["ref"] and not x.get("gone")
                 and (x.get("status") != "opened" or x.get("rid") or (x.get("fc") or {}).get("claimed"))), None)


def _no_answer(rec: dict) -> bool:
    """The bot sent an approved swap's form and the flow never answered: the coordinators get the swap's ordinary TO DO
    ("please check it by hand"). The volunteer is told nothing new: "approved, nothing to do" is still true, and "Your swap
    is done" comes when a coordinator taps Done. False: nobody to hand it to."""
    with _req_lock:
        hit = _swap_appr(rec)
        if hit is not None and any(m and m is not True for _g, m in _posts(hit[2])):
            owner, aid, appr, key = hit
            me = next(p for p in _swap_people(owner, appr) if p["key"] == key)
            if _cancel_of(rec) is not None or appr.get("back") == me["name"] and not rec.get("undoes"):
                rec["hand"] = True
                return True  # they cancelled it since: the cancel has its own result and its own TO DO
            if appr.get("status") != "approved" or appr.get("back") and (appr["back"] != me["name"] or not rec.get("undoes")):
                rec["hand"] = True
                asked = NO_FORM and appr.get("status") in ("approved", "cancelled") and not rec.get("swap_off")  # ("Can you come ...?": off until they say so)
                _slot_open(owner, aid, appr, "undo", do=[["check", key, _g_shift(me["day"], me["part"])]] if asked else _late_tasks(me, "NoAnswer"))
                _group_outbox.append((None, "", None, {"refresh": aid}))  # ("Nothing to do" -> "Nothing to do here")
                _flush_group_outbox()
                return True
        if hit is None or hit[2].get("status") != "approved" or not any(m and m is not True for _g, m in _posts(hit[2])):
            return False
        rec["hand"] = True
        _swap_form_in(rec, "NoAnswer")
    _owner_alert("flow-silent", "The bot sent the form of an approved swap, but no result has come back. "
                                "Please check that the Power Automate flow is on and its runs succeed.")
    _flush_group_outbox()
    return True


def _unhand(*recs, note: str = "") -> None:
    """The swap is off: the coordinators must not send its form any more."""
    for r in recs:
        if not isinstance(r, dict) or not r.get("ref"):
            continue
        keys = {(r.get("auto") or {}).pop("key", None)}
        with _req_lock:  # (also one whose Done was taken back, and one of an older build)
            keys |= {it.get("key") for it in _cs("items").values() if isinstance(it, dict) and it.get("state") == "open"
                     and (str(it.get("key") or "").startswith(f"form-send:{r['ref']}:") or it.get("key") in (f"form-missing:{r['ref']}", f"pending:{r['ref']}", f"by-hand:{r['ref']}"))}
        for key in keys - {None}:
            _group_todo_close(key, note or "The swap was cancelled. Please don't send the form." if str(key).startswith("form-send:") else "It was cancelled.")


def on_group_todo_done(key: str, _by) -> None:
    """A coordinator sent the form of an approved swap for the bot (TO DO · SEND THIS FORM) and tapped Done: now it is
    waited for like any other form the bot sends."""
    kind, _, rest = str(key).partition(":")
    ref = rest.partition(":")[0]
    if kind in ("form-missing", "by-hand"):
        _nf_by_hand(ref, True)
    if kind != "form-send":
        return
    stamp = _utcnow().isoformat(timespec="seconds")
    with _req_lock:
        rec = next((r for u in users.values() for r in u.get("requests") or [] if r.get("ref") == ref), None)
        if rec is not None and rec.get("status") == "opened" and not rec.get("rid") and not rec.get("swap_off") and rec.get("auto"):
            rec["auto"]["s"], rec["status"], rec["fc"] = "sent", "sent", {"asked": stamp, "claimed": stamp}
            hit = _swap_appr(rec)
            if hit is not None:
                hit[2]["auto_sent"] = True
                if SIMPLE:  # (its post said "Send the form below")
                    _group_outbox.append((None, "", None, {"refresh": hit[1]}))


def _fc_act(what: str, chat, u: dict, rec: dict, stamp: str) -> None:
    ref, kind = rec.get("ref"), _fc_kind(rec)
    with _req_lock:
        flag = {"ask": "asked", "remind": "rem", "escalate": "esc", "close": "closed", "drop": "closed"}.get(what)
        if flag:
            fc = rec.setdefault("fc", {})
            if fc.get(flag):
                return
            fc[flag] = stamp
            if flag == "closed" and rec.get("status") == "sent":
                rec["status"] = "opened"  # no longer listed as "waiting"; a late result still finds it
        if what == "c2ask":
            rec["c2_asked"] = stamp
        elif what in ("c2close", "c2done"):
            rec["c2_closed"] = stamp
        elif what == "pending":
            rec["pend_esc"] = stamp
        elif what == "escalate" and rec.get("refused") and not (rec.get("fc") or {}).get("claimed"):
            # nobody sent it: from now on it is the coordinators', like any form the bot sent and nobody answered (a late Submit still closes it)
            rec.update(status="sent", nf={"s": "sent", "at": stamp, "n": AUTO_TRIES}, by_you=True)
            rec["fc"]["claimed"] = stamp
        elif what == "reopen":  # (they said they had sent it, and nothing came: it is on the menu again)
            rec["status"] = "opened"
    if what == "escalate" and kind == "back_in" and NO_FORM:  # (no answer, but it may be on the schedule all the same)
        with _req_lock:
            _mark_again(u, _halves(rec), rec)
            off = set().union(*(_halves(r) for r in _live_off(u, rec) if r.get("ref") != rec.get("trims")))
        if not _of_swap(rec) and _halves(rec) <= off:
            _nf_by_hand(ref, True)  # they said since that they can't come on those days: "is X back on?" is no question any more
            return
    if what == "escalate" and kind == "back_in" and NO_FORM and not _of_swap(rec):
        gone = next((r for r in u.get("requests") or [] if r.get("ref") in (rec.get("cancels"), rec.get("trims"))), None) or {}
        if gone.get("status") == "review" and gone.get("none"):  # (they were never on the schedule that day: there is nothing to put back)
            _nf_by_hand(ref, True)
            return
    if what == "escalate" and rec.get("auto") and _no_answer(rec):
        return
    if what == "escalate" and SIMPLE and kind == "back_in" and rec.get("cancels") and not rec.get("group_told"):
        # They cancelled an approved swap and the flow never answered: the swap is off all the same. The other volunteer
        # is told, and the coordinators look at the schedule ("CHECK: is ... back on?").
        with _req_lock:
            _queue_group_note(u.get("requests") or [], rec, "back_in", "Check")
            off = bool(rec.get("group_told"))
        if off:
            _owner_alert("flow-silent", "The cancel of a swap was sent, but no result has come back. Please check that the Power Automate flow is on and its runs succeed.")
            _flush_group_outbox()
            return
    if SIMPLE and _fc_act_simple(what, chat, u, rec):
        return
    if what == "ask":
        _tell(chat, [_L(_FC_ASK[kind], when=_fc_when(chat, rec)), "\n", _L(_DONE_ONLY_WHEN)], _fc_rows(u, rec), key=f"fq:{ref}")
    elif what == "remind":
        _tell(chat, _L(_FC_REMIND, when=_fc_when(chat, rec)), _fc_rows(u, rec), key=f"fr:{ref}", quiet=True)
    elif what == "escalate":
        say = (_back_item(u, rec) if NO_FORM and kind == "back_in" else _missing_item(u, rec)) if SIMPLE else None
        told = _group_todo(_then(u, rec).get("side"), say["title"], say["lines"], f"form-missing:{ref}", say) if say else _group_todo(_then(u, rec).get("side"), "⚠️ TO DO · FORM RESULT MISSING", _todo_lines(u, rec) + [
            "The volunteer says they submitted the form but no result reached the bot. Please check the schedule by hand."],
            f"form-missing:{ref}")
        with _req_lock:
            rec["fc"]["told"] = bool(told)
        _owner_alert("flow-silent", ("The bot sent a volunteer's form, but no result has come back. " if _nf_said(rec) else
                                     "A volunteer says they pressed Submit on the form, but no result has reached the bot. ") +
                                    "Please check that the Power Automate flow is on and its runs succeed.")
        if SIMPLE and told:
            return  # the coordinators have it: nothing for the volunteer to do or to read
        words = _S_NOT_TOLD if SIMPLE else (_FC_TOLD if told else _FC_NOT_TOLD)
        _tell(chat, {"f": "nf", "a": [chat, ref, "call"]} if _nf_said(rec) else _L(words, when=_fc_when(chat, rec)), {"f": "menu"}, key=f"fe:{ref}", **({"tag": f"fc:{ref}"} if SIMPLE else {}))
    elif what == "close":
        _tell(chat, _L(_FC_FINAL[kind], when=_fc_when(chat, rec)), {"f": "menu"}, key=f"fx:{ref}", quiet=True)
    elif what == "c2ask":
        _tell(chat, _L(_C2_ASK_ON if rec.get("status") == "applied" else _C2_ASK, when=_fc_when(chat, rec)),
              [[[_L(REPORT_NEW), "change:new"]], [[_L(N("❌ No new dates")), f"change:none:{ref}"]]], key=f"c2:{ref}")
    elif what == "c2close":
        _tell(chat, _L(_C2_FINAL, when=_fc_when(chat, rec)), {"f": "menu"}, key=f"c2x:{ref}", quiet=True)
    elif what == "pending" and SIMPLE and _late_swap(rec):
        pass  # the swap's own TO DO says it
    elif what == "pending":
        say = _g_item(u, _saved_from(rec), "mark") if SIMPLE else None
        told = _group_todo(_then(u, rec).get("side"), say["title"], say["lines"], f"pending:{ref}", say) if say else _group_todo(_then(u, rec).get("side"), "⚠️ TO DO · SAVED BUT NOT ON THE SCHEDULE", _todo_lines(u, rec) + [
            "The form was saved because that month's schedule was not ready. It is still not applied. "
            "Please mark it on the schedule by hand."], f"pending:{ref}")
        with _req_lock:
            rec["pend_told"] = bool(told)
        _owner_alert("pending-stale", "A saved form is still waiting for its month's schedule. "
                                      "Please check that the schedule file exists and that the nightly replay ran.")


def _late_swap(rec: dict) -> bool:
    """A saved swap whose day is near, and its TO DO is still open: that TO DO now asks to mark it by hand (never a second one)."""
    with _req_lock:
        hit = _swap_appr(rec) if rec.get("swap_aid") else None
        if hit is None or hit[2].get("status") != "approved" or hit[2].get("back") or (hit[2].get("todo") or {}).get("state") not in ("open", None) or not (hit[2].get("forms") or {}).get(hit[3]):
            return SIMPLE and hit is not None and bool(((hit[2].get("forms") or {}).get(hit[3]) or {}).get("ok"))  # (marked by hand already)
        hit[2]["forms"][hit[3]]["s"] = "Late"
        _slot_open(hit[0], hit[1], hit[2], "todo")
    _flush_group_outbox()
    return True


def _saved_from(rec: dict) -> dict:
    """The part of a saved absence that its month's schedule still has to get. Something of it was written: that was its first
    month (a trip from January to February, and February is not there yet)."""
    first, last = _rec_dates(rec)
    if SIMPLE and first and _rows_changed(rec):
        after = (first.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)
        if after <= last:
            return dict(rec, first=after.isoformat())
    return rec


def _slow_items(u: dict, now) -> list:
    """(action, record) for the two slower watchdogs: step 2 of "Change dates"
    never done (d: B15) and a result "Pending" that stays pending (d: B6)."""
    out = []
    reqs = u.get("requests") or []
    today = _today()
    waiting = change_waiting(u)
    in_step2 = bool((u.get("answers") or {}).get("_step2"))
    form_open = any(r.get("kind") == "absence" for r in _open_forms(u))  # the new dates have their own clock
    for i, r in enumerate(reqs):
        if not isinstance(r, dict):
            continue
        first, last = _rec_dates(r)
        if r.get("status") == "pending" and not r.get("pend_esc") and first is not None and last >= today and not (
                SIMPLE and (_cancel_of(r) is not None or r.get("swap") and _swap_is_off(r) or r.get("kind") == "back_in" and _of_swap(r))):
            if SIMPLE and _rows_changed(r) and _saved_from(r) is r and any(b.get("trims") == r.get("ref") and b.get("trimmed") for b in reqs):
                continue  # (cut short: the days that are left are in the month that was written)
            base = _when(r.get("res_at")) or _created(r)
            # (v4.4: what waits for a month that is not loaded waits until a week before it: nobody can mark it earlier)
            if (_rec_dates(_saved_from(r))[0] - today).days <= PENDING_NEAR_DAYS or (base is not None and now - base >= PENDING_STALE and not SIMPLE):
                out.append(("pending", r))
        if r.get("kind") != "back_in" or not r.get("change") or r.get("no_new") or r.get("c2_closed"):
            continue
        got = _when(r.get("res_at"))
        if got is None:
            continue
        if r is waiting:
            if not r.get("c2_asked") and not in_step2 and not form_open and now - got >= FORM_ASK_AFTER:
                out.append(("c2ask", r))
        elif r.get("c2_asked"):
            old = r.get("cancels") or r.get("trims")
            went = ("sent", "applied", "pending", "review", "cancelled", "opened")
            done = any(x.get("kind") == "absence" and x.get("status") in went and not x.get("gone")
                       and (x.get("replaces") == old and old or x in reqs[i + 1:]) for x in reqs)
            if done:
                out.append(("c2done", r))      # new dates were reported: nothing to say
            elif not _quiet_hours(now):
                out.append(("c2close", r))     # the 24 hours are over and nothing was reported
    return out


def _fc_tap(chat_id, u: dict, value: str) -> bool:
    """✅ Yes, I pressed Submit / ❌ I don't need it, under the bot's question."""
    sub, _, ref = value.partition(":")
    rec = next((r for r in u.get("requests") or [] if r.get("ref") == ref), None)
    if rec is None or sub not in ("yes", "no"):
        _menu_with_note(chat_id, u, T_dyn(NOTE_STALE))
        return True
    if rec.get("status") not in ("opened", "sent") or rec.get("rid"):
        # The result came meanwhile: say what is true for it now.
        send_message(chat_id, _status_line(u, rec), _menu_kb())
        return True
    if sub == "no":
        _fc_forget(chat_id, u, rec)
        return True
    if SIMPLE and not rec.get("gone") and (_rec_dates(rec)[1] or _today()) < _today():
        _back_to_menu(chat_id, u)  # (that day is over)
        return True
    if rec.get("gone") or (rec.get("fc") or {}).get("closed"):
        kind = _fc_kind(rec)
        send_message(chat_id, T_dyn((_S_FINAL if SIMPLE else _FC_FINAL)[kind], when=_esc(_rec_when(rec))),
                     _say_kb(_fc_final_rows(kind), chat_id) if SIMPLE else _menu_kb())
        return True
    with _req_lock:
        fc = rec.setdefault("fc", {})
        fc.setdefault("asked", _utcnow().isoformat(timespec="seconds"))
        fc.setdefault("claimed", _utcnow().isoformat(timespec="seconds"))
    minutes = int((FORM_ESCALATE_SOON if _shift_soon(rec) else FORM_ESCALATE_AFTER).total_seconds() // 60)
    if _helper("post_group_todo") is not None:
        text = T("Thank you. I have not received it yet. If it has not reached me in {n} minutes, I will tell the "
                 "coordinators so nobody misses it.", n=minutes)
    else:
        text = T("Thank you. I have not received it yet. If it has not reached me in {n} minutes, I will message you again.",
                 n=minutes)
    if SIMPLE:
        text = T("✅ <b>Thank you.</b>")
    send_message(chat_id, text, _menu_kb())
    if SIMPLE:
        _tag_last(chat_id, f"fc:{ref}")
    return True


def _fc_forget(chat_id, u: dict, rec: dict) -> None:
    """❌ Forget it / ❌ I don't need it: the form is taken off the list, and
    the answer is true whether or not Submit was pressed (d: B2)."""
    with _req_lock:
        rec["gone"] = True
        url = rec.pop("form_url", None)
        if SIMPLE and url:
            rec["_url"] = url  # (↩️ Undo)
            u["_forgot"] = rec.get("ref")
        rec.setdefault("fc", {})["closed"] = _utcnow().isoformat(timespec="seconds")
    when = _esc(_rec_when(rec, button="line"))
    if rec.get("kind") == "back_in":
        note = T("OK, {when} is off this list. If you already pressed Submit, the form WAS sent; "
                 "to undo that use 🤒 Undo: I can't come. Otherwise nothing was sent.", when=when)
    else:
        note = T("OK, {when} is off this list. If you already pressed Submit, your absence WAS sent; to undo it use "
                 "↩️ I can come. Otherwise nothing was sent.", when=when)
    if SIMPLE:
        note = T("OK, removed: {when}", when=when)
    _menu_with_note(chat_id, u, note)


def _fc_after_result(chat_id, ref) -> None:
    """A result arrived for this request: the clock's questions that still
    wait are dropped, and the coordinators' item is closed (called outside
    _req_lock, right before the result message)."""
    if not ref:
        return
    _form_stats["last_result"] = _utcnow().isoformat(timespec="seconds")
    close = []
    with _req_lock:
        rec = next((r for r in (users.get(chat_id) or {}).get("requests") or [] if r.get("ref") == ref), None)
        if rec is None:
            return
        rec.setdefault("res_at", _form_stats["last_result"])
        keys = tuple(f"{p}:{ref}" for p in ("fq", "fr", "fx"))
        _group_pending[:] = [i for i in _group_pending if i.get("idem") not in keys]
        if (rec.get("fc") or {}).get("esc") and not rec["fc"].get("esc_closed"):
            rec["fc"]["esc_closed"] = True
            close.append((f"form-missing:{ref}", "The form's result has arrived. Nothing more to check."))
        if (rec.get("auto") or {}).get("key"):
            close.append((rec["auto"].pop("key"), "The form has arrived."))
        if rec.get("pend_esc") and rec.get("status") in ("applied", "cancelled") and not rec.get("pend_closed"):
            rec["pend_closed"] = True
            close.append((f"pending:{ref}", "It has been applied to the schedule."))
        u = users.get(chat_id) or {}
        for r in u.get("requests") or [] if SIMPLE and rec.get("kind") == "back_in" else []:
            if r.get("ref") not in (rec.get("cancels"), rec.get("trims")) or not r.get("pend_esc") or r.get("pend_closed"):
                continue
            it = next((i for i in _cs("items").values() if isinstance(i, dict) and i.get("key") == f"pending:{r['ref']}" and i.get("state") == "open"), None)
            if not rec.get("trims") or r.get("status") == "cancelled":
                r["pend_closed"] = True
                close.append((f"pending:{r['ref']}", "They can come after all."))
            elif it is not None:  # (cut short: the post says the days that are left)
                with use_lang("en"):
                    say = _g_item(u, _saved_from(r), "mark")
                it.update({k: say[k] for k in ("title", "lines", "who", "short", "done", "half", "day")})
                for g, m in [p for p in it.get("posts") or [] if p and len(p) == 2 and p[1] and p[1] is not True]:
                    _group_outbox.append((g, "", None, {"gitem": it["id"], "edit": m}))
    for key, note in close:
        _group_todo_close(key, note)


def form_clock_stats() -> dict:
    """For the owner's /status and the "flow is silent" watchdog (r5 ops):
    how many forms wait for a result, how many of them the volunteer says
    were submitted, how long the oldest has waited, when a result last came."""
    now, waiting, claimed, oldest = _utcnow(), 0, 0, 0
    with _req_lock:
        for u in list(users.values()):
            if not isinstance(u, dict):
                continue
            for r in _open_forms(u):
                created = _created(r)
                if created is None or now - created > FORM_CLOSE_AFTER:
                    continue
                waiting += 1
                claimed += 1 if (r.get("fc") or {}).get("claimed") else 0
                oldest = max(oldest, int((now - created).total_seconds() // 60))
    return {"waiting": waiting, "claimed": claimed, "oldest_min": oldest, "last_result": _form_stats["last_result"]}


def form_loop() -> None:
    while True:
        time.sleep(FORM_TICK_SECONDS)
        try:
            if form_tick():
                save_users()
        except Exception:  # noqa: BLE001 -- the clock must never take the bot down
            logger.exception("The form clock failed")


# --------------------------------------------------------------------------
# r3 robust: crash ordering, resend memory, pruning, log hygiene, rate limit
# --------------------------------------------------------------------------

_LOG_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+(?:@|%40)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")  # (r5 ops: also as written inside a URL)
_LOG_PHONE_RE = re.compile(r"\+?\d{7,}|\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}")


def _scrub_log(text: str) -> str:
    """No email address and no phone-like run of digits reaches a log line."""
    return _LOG_PHONE_RE.sub("[…]", _LOG_EMAIL_RE.sub("[…]", text))


class _LogScrub(logging.Filter):
    """Last line of defence for every logger call, tracebacks included (an
    exception text can quote what a volunteer typed)."""

    def filter(self, record):
        try:
            record.msg, record.args = _scrub_log(record.getMessage()), None
            if record.exc_info and not record.exc_text:
                record.exc_text = _scrub_log(logging.Formatter().formatException(record.exc_info))
            elif record.exc_text:
                record.exc_text = _scrub_log(record.exc_text)
        except Exception:  # noqa: BLE001 -- logging must never fail
            pass
        return True


_log_scrub = _LogScrub()
logger.addFilter(_log_scrub)
logging.getLogger().addFilter(_log_scrub)


def _secret_ok(given) -> bool:
    """Constant-time check of the result secret. False when none is set."""
    if not FLOW_RESULT_SECRET:
        return False
    return hmac.compare_digest(str(given or "").encode("utf-8", errors="replace"), FLOW_RESULT_SECRET.encode())


# Result endpoints: callers without the valid secret are limited, so the
# last 4 digits of a phone cannot be guessed by trying them all.
# r5 ops (c#18): Power Automate calls from addresses it shares with every other
# tenant, and one form can be reported up to three times (retries). The
# count per address is therefore generous (it was 60); what stops guessing
# is the number of DIFFERENT phone endings one address may try in a minute.
# A caller with the valid secret (FLOW_RESULT_SECRET, &k=) is never limited.
RESULT_RATE_PER_IP = 300
RESULT_RATE_GLOBAL = 1500
RESULT_RATE_DISTINCT = 40
RESULT_RATE_WINDOW = 60.0
_rate_lock = threading.Lock()
_rate_hits: dict = {}  # ip (None = everybody) -> [window start, count]


def _rate_ok(ip, who=None) -> bool:
    now = time.monotonic()
    with _rate_lock:
        if len(_rate_hits) > 5000:
            for key in [k for k, v in _rate_hits.items() if now - v[0] >= RESULT_RATE_WINDOW]:
                del _rate_hits[key]
        for key, cap in ((ip, RESULT_RATE_PER_IP), (None, RESULT_RATE_GLOBAL)):
            slot = _rate_hits.get(key)
            if slot is None or now - slot[0] >= RESULT_RATE_WINDOW:
                slot = _rate_hits[key] = [now, 0]
            slot[1] += 1
            if slot[1] > cap:
                return False  # one busy address does not use up everybody's share
            if key is not None and who:
                tried = slot[2] if len(slot) > 2 else None
                if tried is None:
                    tried = set()
                    slot.append(tried)
                tried.add(str(who)[:16])
                if len(tried) > RESULT_RATE_DISTINCT:
                    return False
    return True


def _rate_refused() -> None:
    """A result was refused as 'too many': if that was the real flow, a
    volunteer's confirmation is lost -- the owner must know."""
    globals().get("alert_owner", lambda *a, **k: None)(
        "result-rate-limited", "Requests to the bot's result address were refused because there were too many in one minute. "
        "If that was the real flow, a volunteer's confirmation was lost. Set FLOW_RESULT_SECRET and add &k= to the flow's "
        "address: requests with the secret are never limited.")


def _is_chat_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _clean_update(update):
    """The update with harmless defaults filled in, or None when it is not
    something this bot handles (other update types, wrong shapes). Nothing a
    stranger can POST makes a handler raise because of the update's shape."""
    if not isinstance(update, dict):
        return None
    if "callback_query" in update:
        cq = update["callback_query"]
        msg = cq.get("message") if isinstance(cq, dict) else None
        if not isinstance(msg, dict) or not isinstance(cq.get("data"), str) or not cq["data"]:
            return None
        if not isinstance(cq.get("id"), str):
            cq["id"] = str(cq.get("id") or "")
        holder = cq
    else:
        msg = holder = update.get("message")
        if not isinstance(msg, dict):
            return None
    chat = msg.get("chat")
    if not isinstance(chat, dict) or not _is_chat_id(chat.get("id")):
        return None
    if "type" in chat and not isinstance(chat["type"], str):
        del chat["type"]
    sender = holder.get("from")
    if not isinstance(sender, dict):
        sender = holder["from"] = {}
    for key in ("first_name", "last_name", "username"):
        if key in sender and not isinstance(sender[key], str):
            del sender[key]
    if "text" in msg and not isinstance(msg["text"], str):
        del msg["text"]
    if "reply_markup" in msg and not isinstance(msg["reply_markup"], dict):
        del msg["reply_markup"]
    if "contact" in msg:
        contact = msg["contact"]
        if isinstance(contact, dict) and _is_chat_id(contact.get("phone_number")):
            contact["phone_number"] = str(contact["phone_number"])
        if not isinstance(contact, dict) or not isinstance(contact.get("phone_number"), str):
            del msg["contact"]
    return update


def _update_repeat(update: dict) -> bool:
    """Telegram sends an update again when it got no answer (the bot died or
    was slow). The last SEEN_UPDATES_MAX ids are remembered (and saved), so
    the same update is handled once."""
    uid = update.get("update_id")
    if not _is_chat_id(uid):
        return False
    with _req_lock:
        if uid in _seen_update_set:
            return True
        _seen_updates.append(uid)
        _seen_update_set.add(uid)
        while len(_seen_updates) > SEEN_UPDATES_MAX:
            _seen_update_set.discard(_seen_updates.pop(0))
    return False


def _touch(update: dict) -> None:
    """Day of a volunteer's last message, for pruning sign-ups nobody finished."""
    msg = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
    chat = msg.get("chat") or {}
    u = users.get(chat.get("id"))
    if u is not None and (chat.get("type") or "private") == "private":
        u["last_seen"] = _today().isoformat()
        _seen_at[chat["id"]] = _utcnow()


_BUSY = datetime.timedelta(minutes=5)
_seen_at: dict = {}  # chat -> when they last tapped or typed (only for _in_a_question; not saved)


def _in_a_question(chat, u: dict, now) -> bool:
    """They are answering something right now (Dec 26: "Did you press Submit?" about an old form landed in the middle of picking a
    day). Questions about other forms wait until they are done, or gone for five minutes."""
    at = _seen_at.get(chat)
    return SIMPLE and at is not None and now - at < _BUSY and u.get("step") not in _IDLE_STEPS + ("confirm",)


# ---- growth ---------------------------------------------------------------

PRUNE_EVERY_SECONDS = 3600
PRUNE_REQUEST_DAYS = 60     # a request whose last day is further back than this
PRUNE_SETTLED_DAYS = 30     # a settled swap / swap link older than this ...
PRUNE_BUTTON_DAYS = 7       # ... whose shifts are at least this far in the past
PRUNE_IDLE_SIGNUP_DAYS = 30
RECENT_TAPS_MAX = 5000
_prune_last = None


def _iso_age_days(text, now) -> "float | None":
    try:
        dt = datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return (now - dt).total_seconds() / 86400


def _days_gone(today, days, *texts) -> bool:
    """Every M/D/YYYY day is more than `days` days in the past (a day that
    can't be read counts as gone)."""
    for text in texts:
        d = _parse_mdy(text) if isinstance(text, str) else None
        if d is not None and (today - d).days <= days:
            return False
    return True


def _request_stale(r: dict, today, now) -> bool:
    day = None
    for key in ("last", "first"):
        try:
            day = datetime.date.fromisoformat(r.get(key) or "")
            break
        except (TypeError, ValueError):
            continue
    if day is not None:
        return (today - day).days > PRUNE_REQUEST_DAYS
    age = _iso_age_days(r.get("created"), now)
    return age is not None and age > PRUNE_REQUEST_DAYS


def _swap_rec_stale(rec: dict, today, now, live: tuple) -> bool:
    partner = rec.get("partner") if isinstance(rec.get("partner"), dict) else {}
    days = (rec.get("give_day"), rec.get("want_day"), partner.get("day"))
    days = [d for d in days if d]
    age = _iso_age_days(rec.get("created"), now)
    if rec.get("status") in live:
        # Still waiting for somebody: only once it is long dead.
        return _days_gone(today, PRUNE_REQUEST_DAYS, *days) and (age is None or age > PRUNE_REQUEST_DAYS)
    return age is not None and age > PRUNE_SETTLED_DAYS and _days_gone(today, PRUNE_BUTTON_DAYS, *days)


def prune_state() -> dict:
    """Drop what no button can need any more. Returns counts (for the log)."""
    today, now = _today(), _utcnow()
    gone = {"requests": 0, "approvals": 0, "trades": 0, "users": 0}
    with _req_lock, _lock:
        for chat_id, u in list(users.items()):
            reqs = u.get("requests")
            if isinstance(reqs, list) and reqs:
                keep = [r for r in reqs if not _request_stale(r, today, now)]
                if len(keep) != len(reqs):
                    for r in reqs:
                        if r not in keep:
                            _ref_index.pop(r.get("ref"), None)
                    gone["requests"] += len(reqs) - len(keep)
                    reqs[:] = keep
            for name, index, live in (("approvals", _appr_index, ("pending",)), ("trades", _trade_index, ("open",))):
                box = u.get(name)
                if not isinstance(box, dict):
                    continue
                for key in [k for k, rec in box.items() if isinstance(rec, dict) and _swap_rec_stale(rec, today, now, live)]:
                    del box[key]
                    index.pop(key, None)
                    gone[name] += 1
            if not has_profile(u) and not (u.get("requests") or u.get("approvals") or u.get("trades") or u.get("_aside")):
                seen = u.get("last_seen")
                try:
                    idle = (today - datetime.date.fromisoformat(seen)).days
                except (TypeError, ValueError):
                    u["last_seen"] = today.isoformat()  # unknown: the 30 days start now
                    continue
                if idle > PRUNE_IDLE_SIGNUP_DAYS:
                    del users[chat_id]
                    _prev_contact.pop(chat_id, None)
                    gone["users"] += 1
        while len(_prev_contact) > RECENT_TAPS_MAX:
            _prev_contact.pop(next(iter(_prev_contact)))
        del _unmatched_rids[:-200]
    mono = time.monotonic()
    with _tap_lock:
        for k, t in list(_recent_taps.items()):
            if mono - t > DOUBLE_TAP_SECONDS or len(_recent_taps) > RECENT_TAPS_MAX:
                del _recent_taps[k]
    if any(gone.values()):
        logger.info("Pruned old state: %s", ", ".join(f"{v} {k}" for k, v in gone.items() if v))
    return gone


def _prune_if_due() -> None:
    """At most once an hour, from the save path."""
    global _prune_last
    mono = time.monotonic()
    if _prune_last is not None and mono - _prune_last < PRUNE_EVERY_SECONDS:
        return
    _prune_last = mono
    try:
        prune_state()
    except Exception:  # noqa: BLE001 -- pruning must never stop a save
        logger.exception("Pruning failed")


# ---- state first, Telegram second ----------------------------------------
# A swap sent to the coordinators and a coordinator's Approve / Decline tap
# are written to disk BEFORE the first Telegram call they cause. Whatever was
# not finished when the process died is finished by resume_after_restart().

_crash_tls = threading.local()


def _swap_store(chat_id, u, aid, rec) -> None:
    """_swap_submit calls this just before it posts to the coordinators'
    group; _post_to_group (below) then saves the swap, with the post's
    buttons, before anything is sent."""
    _crash_tls.posting = (chat_id, u, aid, rec)


_post_to_group_plain = _post_to_group


def _post_to_group(group, text, markup):  # noqa: F811 -- wraps the function of the same name above
    held = getattr(_crash_tls, "posting", None)
    _crash_tls.posting = None
    if held is None:
        return _post_to_group_plain(group, text, markup)
    chat_id, u, aid, rec = held
    with _req_lock:
        rec["_posting"] = {"group": group, "markup": markup}
        u.setdefault("approvals", {})[aid] = rec
        _appr_index[aid] = chat_id
    save_users(sync=True)
    used, msg_id = _post_to_group_plain(group, text, markup)
    if used is None and _refused_for_good(getattr(_crash_tls, "refused", None)):
        # r5 group: the group refuses the bot (removed, no rights): trying again in a few minutes
        # cannot help. The swap is kept as it is, with its post still to be made (_held_retry).
        with _req_lock:
            rec["held"] = _utcnow().isoformat(timespec="seconds")
        return used, msg_id
    with _req_lock:
        rec.pop("_posting", None)
        if used is None:
            # Could not be posted: as before, nothing is kept.
            if (u.get("approvals") or {}).get(aid) is rec:
                del u["approvals"][aid]
                _appr_index.pop(aid, None)
        else:
            rec["group"], rec["msg"] = used, msg_id
    if used is not None:
        save_users(sync=True)  # the post is out: a restart must not post it again
    return used, msg_id


_approval_tap_plain = handle_approval_tap


@english
def handle_approval_tap(group_chat, message_id, data, from_user):  # noqa: F811 -- wraps the one above
    """The coordinator's tap is on disk before it is acted on, and the note is
    removed when everything it causes has been sent."""
    verdict, _, aid = str(data).partition(":")[2].partition(":")
    from_user = from_user if isinstance(from_user, dict) else {}
    with _req_lock:
        owner = _appr_index.get(aid)
        rec = ((users.get(owner) or {}).get("approvals") or {}).get(aid) if owner is not None else None
        fresh = isinstance(rec, dict) and rec.get("status") == "pending" and verdict in ("yes", "no")
        if fresh:
            rec["_tap"] = {"group": group_chat, "msg": message_id, "verdict": verdict,
                           "from": {k: from_user[k] for k in ("id", "first_name", "last_name") if isinstance(from_user.get(k), (str, int))}}
    if fresh:
        save_users(sync=True)
    toast = _approval_tap_plain(group_chat, message_id, data, from_user)
    if fresh:
        with _req_lock:
            rec.pop("_tap", None)
    return toast


# ---- r5 group: every tap in the coordinators' group passes here first ----------
_approval_tap_r3 = handle_approval_tap


@english
def handle_approval_tap(group_chat, message_id, data, from_user):  # noqa: F811 -- wraps the one above
    """r5 group: a tap on a post that stayed in the old (upgraded) group is
    understood (but that message is never edited); the Show / More / list
    buttons of the lists; Done of the group's own TO DOs; an anonymous admin
    is 'an admin' (and is refused when SWAP_APPROVERS is set: nobody can tell
    who it is)."""
    from_user = dict(from_user) if isinstance(from_user, dict) else {}
    now_id = _gid(group_chat)
    if now_id != group_chat:
        group_chat, message_id = now_id, None
    verdict, _, ident = str(data).partition(":")[2].partition(":")
    if verdict in ("more", "list"):
        if group_chat not in _coord_groups():
            return "This swap is closed."
        if verdict == "more":
            return _show_more(group_chat, ident)
        send_message(group_chat, todo_message(group_chat), todo_markup(group_chat))
        return "Here is the list as it is now."
    if verdict == "show":
        return _show_swap(group_chat, ident)
    if verdict == "gshow":
        return _show_gitem(group_chat, ident)
    if from_user.get("id") == ANON_ADMIN_ID or from_user.get("is_bot") is True:
        if SWAP_APPROVERS:
            return 'Please switch off "Remain anonymous" in your admin rights for this group, then tap again.'
        from_user = {"id": ANON_ADMIN_ID, "first_name": "an admin"}
    elif verdict in ("gdone", "gredo") and SWAP_APPROVERS and from_user.get("id") not in SWAP_APPROVERS:
        return "Only coordinators can answer this."
    else:
        _note_name(from_user)
    if verdict == "gredo":
        return _gitem_redo(group_chat, ident, from_user)
    if verdict == "gdone":
        return _gitem_done(group_chat, ident, from_user, message_id)
    return _approval_tap_r3(group_chat, message_id, data, from_user)



_OLD_PART_RE = re.compile(r"· (AM|PM)\b(?!\))")
_OLD_PART_NEW = {"AM": "· Morning (AM)", "PM": "· Afternoon (PM)"}


def _new_part_words(value):
    """'Wed, Dec 30 · AM' (stored by an earlier build) -> '... · Morning (AM)'."""
    if not isinstance(value, str) or "· " not in value:
        return value
    return _OLD_PART_RE.sub(lambda m: _OLD_PART_NEW[m.group(1)], value)


def _migrate_old_wording() -> None:
    """Texts that an earlier build stored and that are shown again (or
    compared with a newly worded one): part of day in today's words, and the
    first name of the coordinator who answered."""
    for u in users.values():
        for r in u.get("requests") or []:
            for key in ("summary", "picked_summary", "swap", "swap_shift", "partner_shift"):
                if key in r:
                    r[key] = _new_part_words(r[key])
        for rec in (u.get("approvals") or {}).values():
            rec["instead"] = _new_part_words(rec.get("instead"))
            if isinstance(rec.get("partner"), dict):
                rec["partner"]["instead"] = _new_part_words(rec["partner"].get("instead"))
            if rec.get("by") and not rec.get("by_first"):
                rec["by_first"] = str(rec["by"]).split(" ")[0]


def _repair_after_load() -> None:
    """No network. A swap that two volunteers agreed on, saved just before
    its post: the link's record points at it again."""
    with _req_lock:
        _migrate_old_wording()
        for u in users.values():
            for aid, rec in (u.get("approvals") or {}).items():
                code = rec.get("trade")
                if rec.get("_posting") and isinstance(code, str):
                    t = (u.get("trades") or {}).get(code)
                    if isinstance(t, dict) and not t.get("aid"):
                        t["aid"] = aid


@english
def resume_after_restart() -> int:
    """Finish what was saved but not finished when the process died:
    - a swap that was stored but whose post to the coordinators is not known
      to have arrived is posted (again);
    - a coordinator's tap that was received is carried out (again).
    'Again' can mean a second copy of a message; it never means a lost one.
    Returns how many things are still waiting (the group could not be reached)."""
    todo, left = [], 0
    with _req_lock:
        for chat_id, u in list(users.items()):
            for aid, rec in list((u.get("approvals") or {}).items()):
                if isinstance(rec.get("_posting"), dict) or isinstance(rec.get("_tap"), dict):
                    todo.append((chat_id, u, aid, rec))
    for chat_id, u, aid, rec in todo:
        post = rec.get("_posting")
        if isinstance(post, dict):
            if rec.get("status") != "pending" or rec.get("msg"):
                rec.pop("_posting", None)
            else:
                used, msg_id = _post_to_group_plain(post.get("group"), rec.get("text", ""), post.get("markup"))
                if used is None:
                    left += 1
                    continue
                with _req_lock:
                    rec["group"], rec["msg"] = used, msg_id
                    rec["posts"] = [[used, msg_id]]
                    rec.pop("_posting", None)
                    if rec.get("status") == "pending":
                        _queue_swap_sent(chat_id, aid, rec)  # the volunteer(s) never got their confirmation
                        if rec.get("partner") and not _busy_elsewhere(users.get(rec["partner"]["chat"]) or {}, rec.get("trade")):
                            reset_answers(users.get(rec["partner"]["chat"]) or {})
                        if not rec.get("partner") and str(u.get("step") or "").startswith("swap_"):
                            reset_answers(u)
                save_users(sync=True)
        tap = rec.get("_tap")
        if isinstance(tap, dict):
            with _req_lock:
                rec.pop("_tap", None)
                status = rec.get("status")
                verdict = {"approved": "yes", "declined": "no"}.get(status, tap.get("verdict"))
                sender = tap.get("from") if isinstance(tap.get("from"), dict) else {}
                redo = status in ("pending", "approved", "declined", "expired") and verdict in ("yes", "no")
                if redo and status != "pending":
                    # Decided, but the messages may not have gone out: decide again, the same way.
                    if rec.get("by"):
                        sender = {"first_name": rec.pop("by")}
                    rec["status"] = "pending"
            if redo:
                try:
                    handle_approval_tap(tap.get("group"), tap.get("msg"), f"appr:{verdict}:{aid}", sender)
                except Exception:  # noqa: BLE001
                    logger.exception("Finishing a coordinator's tap after a restart failed")
    if todo or _group_pending:
        _flush_group_outbox()  # also: messages that were on disk but not out when the process died
        save_users(sync=True)
    return left


def _resume_loop() -> None:
    group_startup()  # r5 group: /todo and /help in the "/" menu of the coordinators' group; a basic group is reported
    while True:
        try:
            if not resume_after_restart():
                return
        except Exception:  # noqa: BLE001
            logger.exception("Resuming after a restart failed")
        time.sleep(60)


def startup_warnings() -> None:
    for line in i18n.selfcheck():  # the translation file: missing, damaged, texts that cannot be used
        logger.warning("Gujarati: %s", line)
    if FLOW_RESULT_RSS and not FLOW_RESULT_SECRET:
        logger.warning("FLOW_RESULT_SECRET is not set: the result endpoint %s is OPEN to anyone who knows the address", RSS_PATH)


def _on_sigterm(signum, frame) -> None:
    flush_state()
    raise SystemExit(0)


# --------------------------------------------------------------------------
# r5 ops: the owner is told, in plain English and within minutes, when the
# bot, the flow, the group or the storage stops working.
#   alert_owner(key, text)        one line to OWNER_ALERT_CHAT, once per key per 6 h
#   ops_tick()                    the minute check: watchdogs, hourly webhook check,
#                                 daily backup, 8:05 heartbeat
#   health_report()               GET /health for an outside monitor
#   lease_*                       two copies of the bot never write the same file
# Nothing here is stored in users.json: the small file ops.json next to it
# holds the alert queue and the counters (an older build ignores it).
# --------------------------------------------------------------------------
import shutil


def _owner_chats_env() -> list:
    out = []
    for part in re.split(r"[,;\s]+", os.environ.get("OWNER_ALERT_CHAT", "")):
        if part.lstrip("-").isdigit() and int(part) not in out:
            out.append(int(part))
    return out[:2]


OWNER_ONLY = "🔒 Only you see this"  # first line of every owner message: it shares the chat with the volunteer screens
OWNER_ALERT_CHATS = _owner_chats_env()  # the owner's private chat id and/or a small "bot health" group
OWNER_BACKUP_TO_CHAT = os.environ.get("OWNER_BACKUP_TO_CHAT", "").strip() == "1"
OWNER_ALERT_EVERY = datetime.timedelta(hours=6)   # the same key is not sent again sooner
OWNER_KEEP = datetime.timedelta(hours=24)         # an alert that cannot be delivered is retried this long
OWNER_QUEUE_MAX = 50
OWNER_LOG_PER_HOUR = 10                           # forwarded ERROR lines per hour, whatever happens
OWNER_TEXT_MAX = 700
OPS_TICK_SECONDS = 60
OPS_FAST_SECONDS = 5
HEARTBEAT_AT = (8, 5)                             # New York
BACKUP_KEEP = 7
BACKUP_SUFFIX = ".bak-"
FLOW_SILENT_AFTER = datetime.timedelta(minutes=30)
FLOW_SILENT_WINDOW = datetime.timedelta(hours=6)
QUEUE_STUCK_AFTER = datetime.timedelta(minutes=15)
TELEGRAM_DOWN_AFTER = datetime.timedelta(minutes=5)
TELEGRAM_PING_AFTER = datetime.timedelta(minutes=4)
WEBHOOK_PENDING_MAX = 20
DISK_FREE_MIN = 10 * 1024 * 1024
SHUTDOWN_WAIT_SECONDS = 8.0                       # SIGTERM: in-flight updates get this long (the host should give 15)
SHUTDOWN_HARD_SECONDS = 9.5


def _build_id() -> str:
    given = (os.environ.get("BUILD_ID") or os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "").strip()
    if given:
        return re.sub(r"[^A-Za-z0-9._-]", "", given)[:12] or "unknown"
    try:
        with open(os.path.abspath(__file__), "rb") as f:
            return "f" + hashlib.sha1(f.read()).hexdigest()[:7]
    except Exception:  # noqa: BLE001
        return "unknown"


BUILD_ID = _build_id()
_ops_lock = threading.RLock()
_ops: dict = {"alerts": {}, "queue": [], "results": {}, "last_result": "", "hb_day": "", "starts": []}
# What is only true for this process (never saved).
_ops_mem: dict = {"started": None, "tg_ok": None, "tg_fail": None, "save_failed": None, "last_error": None,
                  "volume": "", "recovery": "", "webhook": "", "hourly": None, "superseded": False, "lease": False,
                  "fresh_disk": False, "probe": None, "log_times": [], "rate_alert": None, "unreachable_logged": set()}
_ops_stop = threading.Event()
_owner_wake = threading.Event()
_owner_send_lock = threading.Lock()
_owner_tls = threading.local()
_inflight_lock = threading.Lock()
_inflight = [0]
_http_server = None
_LEASE_ID = secrets.token_hex(8)
_OWNER_LOG_SKIP = ("Failed to save state",)  # these have an alert of their own, in plainer words


def _ops_file(name: str) -> str:
    return os.path.join(os.path.dirname(STATE_FILE) or ".", name)


def _ops_load() -> None:
    """ops.json: the alert queue and the counters of earlier runs. Anything unreadable = start empty."""
    try:
        with open(_ops_file("ops.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        data = {}
    data = data if isinstance(data, dict) else {}
    with _ops_lock:
        _ops["alerts"] = {str(k): v for k, v in (data.get("alerts") or {}).items() if isinstance(v, str)} if isinstance(data.get("alerts"), dict) else {}
        _ops["queue"] = [i for i in data.get("queue") or [] if isinstance(i, dict) and isinstance(i.get("text"), str)][-OWNER_QUEUE_MAX:] if isinstance(data.get("queue"), list) else []
        _ops["results"] = {str(k): int(v) for k, v in (data.get("results") or {}).items() if isinstance(v, int)} if isinstance(data.get("results"), dict) else {}
        _ops["starts"] = [s for s in data.get("starts") or [] if isinstance(s, str)][-20:] if isinstance(data.get("starts"), list) else []
        for key in ("last_result", "hb_day", "fc_since"):
            _ops[key] = data.get(key) if isinstance(data.get(key), str) else ""


def _ops_save() -> bool:
    """Never raises, never logs an ERROR (a full disk is reported by the state save)."""
    if _ops_mem["superseded"]:
        return False
    try:
        with _ops_lock:
            text = json.dumps(_ops)
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        _atomic_write(_ops_file("ops.json"), text)
        return True
    except Exception:  # noqa: BLE001
        return False


def _owner_clean(text) -> str:
    """One plain line: no phone number, no email address, no markup, not too long."""
    line = " ".join(str(text or "").split())
    line = _scrub_log(html.unescape(re.sub(r"<[^>]{0,80}>", "", line)))
    return line[:OWNER_TEXT_MAX]


def _owner_enqueue(key: str, line: str) -> bool:
    now = _utcnow()
    with _ops_lock:
        last = _when(_ops["alerts"].get(key))
        if last is not None and datetime.timedelta(0) <= now - last < OWNER_ALERT_EVERY:
            return False
        _ops["alerts"][key] = now.isoformat(timespec="seconds")
        for old in [k for k, v in _ops["alerts"].items() if (_when(v) or now) < now - datetime.timedelta(days=3)]:
            del _ops["alerts"][old]
        _ops["queue"].append({"key": key, "text": line, "at": now.isoformat(timespec="seconds")})
        del _ops["queue"][:-OWNER_QUEUE_MAX]
    _ops_save()
    _owner_wake.set()
    return True


def alert_owner(key, text) -> bool:
    """One plain-English line for the owner (OWNER_ALERT_CHAT; nothing happens
    when it is unset). The same key is sent at most once in 6 hours. The line
    is put on a small durable queue (ops.json) and sent by the ops thread, so
    this can be called from anywhere -- inside a save, inside a log call --
    and never blocks, never raises. Phone numbers and email addresses are
    taken out. True when it was queued."""
    try:
        if not OWNER_ALERT_CHATS:
            return False
        line = _owner_clean(text)
        if not line:
            return False
        return _owner_enqueue(str(key or "alert")[:80], "⚠️ " + line)
    except Exception:  # noqa: BLE001 -- an alert must never be the next problem
        return False


def owner_flush() -> int:
    """Send what waits for the owner. Refused or unreachable: kept, tried
    again with back-off for 24 hours. Returns how many lines went out."""
    if not OWNER_ALERT_CHATS or _ops_mem["superseded"]:
        return 0
    if not _owner_send_lock.acquire(blocking=False):
        return 0
    sent, changed = 0, False
    try:
        now = _utcnow()
        with _ops_lock:
            items = list(_ops["queue"])
        label = f"[{ENV_LABEL}] " if ENV_LABEL else ""
        dead = False  # Telegram gave no answer at all: the rest waits for the next round (one failed call, not one per line)
        for item in items:
            made = _when(item.get("at")) or now
            if now - made > OWNER_KEEP:
                with _ops_lock:
                    _ops["queue"][:] = [x for x in _ops["queue"] if x is not item]
                changed = True
                logger.warning("An alert for the owner could not be delivered for 24 hours; dropped")
                continue
            wait = _when(item.get("next"))
            if dead or (wait is not None and now < wait):
                continue
            targets = [c for c in (item.get("to") or OWNER_ALERT_CHATS) if _is_chat_id(c)]
            left = []
            for chat in targets:
                if dead:
                    left.append(chat)
                    continue
                _owner_tls.sending = True
                try:
                    result = call("sendMessage", {"chat_id": chat, "text": f"{label}{OWNER_ONLY}\n{item['text']}", "disable_web_page_preview": True})
                except Exception:  # noqa: BLE001
                    result = {}
                finally:
                    _owner_tls.sending = False
                if isinstance(result, dict) and result.get("ok"):
                    continue
                left.append(chat)
                code = result.get("error_code") if isinstance(result, dict) else None
                dead = not isinstance(result, dict) or "ok" not in result
                if code in (400, 403) and chat not in _ops_mem["unreachable_logged"]:
                    _ops_mem["unreachable_logged"].add(chat)
                    logger.warning("The owner alert chat refuses messages (HTTP %s): has the owner pressed START in this bot, "
                                   "or is the bot a member of that group?", code)
            changed = True
            if left:
                item["to"], item["tries"] = left, int(item.get("tries") or 0) + 1
                item["next"] = (now + datetime.timedelta(seconds=min(30 * 2 ** min(item["tries"], 8), 1800))).isoformat(timespec="seconds")
            else:
                with _ops_lock:
                    _ops["queue"][:] = [x for x in _ops["queue"] if x is not item]
            if len(left) < len(targets):
                sent += 1
    finally:
        _owner_send_lock.release()
    if changed:
        _ops_save()
    return sent


class _OwnerLogHandler(logging.Handler):
    """Every ERROR line (scrubbed, first line only, never a traceback) is
    forwarded to the owner once per distinct message per 6 hours."""

    def emit(self, record):
        try:
            if getattr(_owner_tls, "sending", False):
                return  # the alert itself could not be sent: not an alert about that
            line = _scrub_log(record.getMessage()).strip().splitlines()[0][:300] if record.getMessage().strip() else "(no text)"
            if record.exc_info and record.exc_info[0] is not None:
                line += f" ({record.exc_info[0].__name__})"
            _ops_mem["last_error"] = (line, _utcnow())
            if not OWNER_ALERT_CHATS or line.startswith(_OWNER_LOG_SKIP):
                return
            key = "log:" + hashlib.sha1(re.sub(r"\d+", "#", line).encode()).hexdigest()[:12]
            now = time.monotonic()
            with _ops_lock:
                last = _when(_ops["alerts"].get(key))
                if last is not None and datetime.timedelta(0) <= _utcnow() - last < OWNER_ALERT_EVERY:
                    return
                times = _ops_mem["log_times"] = [t for t in _ops_mem["log_times"] if now - t < 3600]
                if len(times) >= OWNER_LOG_PER_HOUR:
                    return
                times.append(now)
            alert_owner(key, "The bot logged an error: " + line)
        except Exception:  # noqa: BLE001 -- logging must never fail
            pass


_owner_log_handler = _OwnerLogHandler(level=logging.ERROR)
logging.getLogger().addHandler(_owner_log_handler)
for _h in logging.getLogger().handlers:
    _h.addFilter(_log_scrub)  # (also what other libraries log reaches every handler scrubbed)


# ---- Telegram reachable? ---------------------------------------------------

def _ops_note_call(result) -> None:
    """After every Telegram call: an answer (even a refusal) means Telegram
    is reachable; no answer or a 5xx starts the 'unreachable since' clock."""
    try:
        now = _utcnow()
        code = result.get("error_code") if isinstance(result, dict) else None
        if isinstance(result, dict) and "ok" in result and not (isinstance(code, int) and code >= 500):
            _ops_mem["tg_ok"], _ops_mem["tg_fail"] = now, None
        elif _ops_mem["tg_fail"] is None:
            _ops_mem["tg_fail"] = now
    except Exception:  # noqa: BLE001
        pass


_call_plain = call


def call(method: str, payload: dict, timeout: int = 15) -> dict:  # noqa: F811 -- wraps the function of the same name above
    result = _call_plain(method, payload, timeout)
    _ops_note_call(result)
    return result


def _telegram_down(now=None) -> bool:
    since = _ops_mem["tg_fail"]
    return since is not None and (now or _utcnow()) - since > TELEGRAM_DOWN_AFTER


# ---- one process owns the data folder --------------------------------------

def lease_take() -> None:
    """Start-up: this process is now the one that writes. A copy that was
    started earlier sees the new lease and goes passive (lease_check)."""
    started = _utcnow()
    _ops_mem["started"] = _ops_mem["started"] or started
    try:
        try:
            with open(_ops_file("bot.beat"), "r", encoding="utf-8") as f:
                beat = json.load(f)
            seen = _when(beat.get("at")) if isinstance(beat, dict) else None
            if seen is not None and beat.get("id") != _LEASE_ID and datetime.timedelta(0) <= started - seen < datetime.timedelta(seconds=150):
                logger.warning("Another copy of the bot was running on this data folder %d s ago; this newer copy takes over",
                               int((started - seen).total_seconds()))
        except Exception:  # noqa: BLE001
            pass
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        _atomic_write(_ops_file("bot.lease"), json.dumps({"id": _LEASE_ID, "started": _ops_mem["started"].isoformat(), "pid": os.getpid()}))
        _ops_mem["lease"] = True
    except Exception as exc:  # noqa: BLE001 -- no lease = no protection, but the bot serves
        logger.warning("The start-up lease could not be written (%s)", type(exc).__name__)


def lease_check() -> bool:
    """True while this process may write. False for good once a copy that
    started LATER has taken the lease: this one stops its timers, stops
    writing and answers 503, so Telegram and the flow try again and reach the
    newer copy."""
    if _ops_mem["superseded"]:
        return False
    if not _ops_mem["lease"]:
        return True
    try:
        with open(_ops_file("bot.lease"), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001 -- missing or unreadable: nobody took over
        return True
    if not isinstance(data, dict) or data.get("id") == _LEASE_ID:
        return True
    theirs, mine = _when(data.get("started")), _ops_mem["started"]
    if theirs is not None and mine is not None and theirs < mine:
        lease_take()  # an OLDER copy wrote after this one: the lease goes back to the newer process
        return True
    _ops_mem["superseded"] = True
    logger.warning("A newer copy of the bot has started on the same data folder: this copy stops its timers and stops writing")
    return False


def _ops_passive() -> bool:
    return _ops_mem["superseded"] or _ops_stop.is_set()


def _lease_beat() -> None:
    try:
        if lease_check():
            _atomic_write(_ops_file("bot.beat"), json.dumps({"id": _LEASE_ID, "at": _utcnow().isoformat(timespec="seconds")}))
    except Exception:  # noqa: BLE001
        pass


# ---- saving: failures, a full disk, a superseded copy ----------------------

def _ops_free_space() -> bool:
    """The disk is full: old daily copies (all but the newest two) and left-over
    temporary files are deleted. True when something was freed."""
    freed = False
    try:
        for path in _backup_files()[:-2] + glob.glob(glob.escape(STATE_FILE) + "*.tmp"):
            try:
                os.unlink(path)
                freed = True
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass
    return freed


_write_state_plain = _write_state


def _write_state() -> bool:  # noqa: F811 -- wraps the function of the same name above
    """Caller holds _save_mutex. A superseded copy never writes. A failed
    save frees space once and tries again; the owner is told the first time
    it fails and when it works again."""
    if not lease_check():
        return False
    ok = _write_state_plain()
    if not ok and _ops_free_space():
        ok = _write_state_plain()
    try:
        if ok and _ops_mem["save_failed"] is not None:
            _ops_mem["save_failed"] = None
            alert_owner("save-ok", "Saving the bot's data works again.")
        elif not ok:
            if _ops_mem["save_failed"] is None:
                _ops_mem["save_failed"] = _utcnow()
            alert_owner("save-failed", "The bot cannot save its data (disk full or the volume has a problem). It keeps working from "
                        "memory, but everything since the last good save is lost if it restarts now. Do NOT redeploy; check the "
                        "volume in Railway first.")
    except Exception:  # noqa: BLE001
        pass
    return ok


def _state_writable() -> bool:
    """For /health: the last save worked and a small file can be written next to the state (checked at most once a minute)."""
    if _ops_mem["save_failed"] is not None:
        return False
    now = time.monotonic()
    cached = _ops_mem["probe"]
    if cached is not None and now - cached[0] < 60 and cached[2] == STATE_FILE:
        return cached[1]
    try:
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        path = _ops_file(".health-probe")
        with open(path, "w", encoding="utf-8") as f:
            f.write("ok")
        ok = True
    except Exception:  # noqa: BLE001
        ok = False
    _ops_mem["probe"] = (now, ok, STATE_FILE)
    return ok


# ---- is the state on a volume? daily copies --------------------------------

def _volume_problem() -> str:
    """'' when the data folder is on the host's volume (or this is not
    Railway); else one plain sentence saying what is wrong."""
    env = os.environ
    on_railway = any(env.get(k) for k in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_ENVIRONMENT_ID",
                                          "RAILWAY_SERVICE_ID", "RAILWAY_PROJECT_ID"))
    mount = (env.get("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    data = os.path.realpath(os.path.dirname(STATE_FILE) or ".")
    if on_railway and not mount:
        return "no volume is attached to this Railway service"
    if mount:
        root = os.path.realpath(mount)
        if not (data == root or data.startswith(root.rstrip("/") + "/")):
            return f"the data folder ({data}) is not inside the volume ({root}); set DATA_DIR to the volume's mount path"
    return ""


def _volume_check(log: bool = True) -> str:
    problem = _volume_problem()
    _ops_mem["volume"] = problem
    if problem and log:
        logger.warning("STATE IS NOT ON A VOLUME: %s. Everything volunteers saved will be lost at the next deploy or restart.", problem)
    if problem:
        alert_owner("no-volume", f"The bot's data is NOT on a volume: {problem}. It works now, but every sign-up, open form and swap "
                    "will be lost at the next deploy or restart. Attach a volume in Railway (mount path = DATA_DIR) before anything else.")
    return problem


def _marker_users(marker) -> int:
    n = marker.get("users") if isinstance(marker, dict) else 0
    return n if isinstance(n, int) and not isinstance(n, bool) else 0


def _marker_check(had_state: bool) -> None:
    """A small file written on the first start in this folder. No marker and
    no state = a disk the bot has never seen (ensure_webhook then asks
    Telegram whether the bot ran before). A marker that remembers volunteers
    next to a missing state file = the state was deleted."""
    path = _ops_file(".vs-bot-volume")
    try:
        with open(path, "r", encoding="utf-8") as f:
            marker = json.load(f)
    except Exception:  # noqa: BLE001
        marker = None
    _ops_mem["fresh_disk"] = not isinstance(marker, dict) and not had_state
    if isinstance(marker, dict) and not had_state and _marker_users(marker) > 0:
        logger.warning("The saved state is missing although this folder held %d volunteer(s) before", _marker_users(marker))
        alert_owner("state-empty", f"The bot started with NO saved data, but this data folder held {_marker_users(marker)} "
                    "volunteer(s) before: the state file is gone. Volunteers will be asked to sign up again. Restore the newest "
                    "daily copy (README_DEPLOY, 'Restore') before they do.")
    _marker_write(marker.get("first") if isinstance(marker, dict) else None)


def _marker_write(first=None) -> None:
    try:
        with _lock:
            n = sum(1 for u in users.values() if isinstance(u, dict) and has_profile(u))
        if first is None:
            try:
                with open(_ops_file(".vs-bot-volume"), "r", encoding="utf-8") as f:
                    first = json.load(f).get("first")
            except Exception:  # noqa: BLE001
                first = None
        _atomic_write(_ops_file(".vs-bot-volume"), json.dumps({"first": first or _utcnow().isoformat(timespec="seconds"), "users": n}))
    except Exception:  # noqa: BLE001
        pass


def _ops_note_webhook_before(info) -> None:
    """Called by ensure_webhook with what Telegram had BEFORE this start. The
    webhook already pointed here while the disk is one the bot has never
    written to: the bot ran before and its data did not come along."""
    fresh, _ops_mem["fresh_disk"] = _ops_mem["fresh_disk"], False
    if fresh and isinstance(info, dict) and info.get("url") and info.get("url") == _webhook_wanted():
        logger.warning("Started with no saved state although the webhook was already registered for this address")
        alert_owner("state-empty", "The bot started with NO saved data although it was already running at this address before. "
                    "The volume is probably not attached, or DATA_DIR changed. Volunteers will be asked to sign up again; "
                    "absences already sent are still on the schedule. Check the volume, then restore the newest daily copy "
                    "(README_DEPLOY, 'Restore').")


def _backup_files() -> list:
    """The daily copies, oldest first."""
    return sorted(p for p in glob.glob(glob.escape(STATE_FILE) + BACKUP_SUFFIX + "*")
                  if re.fullmatch(r"\d{8}", p.rsplit(BACKUP_SUFFIX, 1)[-1]))


def backup_state() -> "str | None":
    """users.json.bak-YYYYMMDD (New York date): one copy per day of the file
    AS IT IS ON DISK, written atomically on the same volume; the newest 7 are
    kept. A file that is empty, unreadable or holds no volunteer is never
    copied (it must not push a good copy out). Returns the new copy's path."""
    if not lease_check():
        return None
    path = STATE_FILE + BACKUP_SUFFIX + _coord_local(_utcnow()).strftime("%Y%m%d")
    made = None
    try:
        if not os.path.exists(path):
            try:
                with open(STATE_FILE, "rb") as f:
                    raw = f.read()
            except FileNotFoundError:
                raw = b""
            if raw and any(str(k).lstrip("-").isdigit() for k in _parse_state(raw)):
                tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
                try:
                    with open(tmp, "wb") as f:
                        f.write(raw)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, path)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                made = path
        for old in _backup_files()[:-BACKUP_KEEP]:
            try:
                os.unlink(old)
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("The daily copy of the state could not be written (%s)", type(exc).__name__)
        alert_owner("backup-failed", "Today's safety copy of the bot's data could not be written "
                    f"({type(exc).__name__}). Check the free space on the volume.")
    return made


def _send_document(chat, filename: str, raw: bytes, caption: str = "") -> bool:
    """sendDocument (multipart/form-data, the standard library only)."""
    boundary = "----vsbot" + secrets.token_hex(12)
    parts = []
    for name, value in (("chat_id", str(chat)), ("caption", caption)):
        if value:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                 "Content-Type: application/json\r\n\r\n".encode() + raw + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"{API}/sendDocument", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return bool(json.loads(resp.read().decode()).get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendDocument failed (%s)", type(exc).__name__)
        return False


# ---- what the owner is shown ------------------------------------------------

def _ago(delta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes // 60} h {minutes % 60} min"
    return f"{minutes // 1440} days"


def _ops_forms(now=None) -> dict:
    """Forms shown to a volunteer for which no result has come (the bot
    cannot know whether Submit was pressed). 'claimed': the volunteer said
    'Yes, I pressed Submit' (written by the form clock when that build is in;
    absent = 0)."""
    now = now or _utcnow()
    waiting, claimed = [], []
    with _req_lock:
        for u in list(users.values()):
            for r in (u.get("requests") or []) if isinstance(u, dict) else []:
                nf = (r.get("nf") or {}).get("s") if isinstance(r, dict) else None  # ("ask" / "wait": not sent yet)
                if not isinstance(r, dict) or r.get("status") not in ("opened", "claimed") and nf != "sent" or r.get("rid") or r.get("gone") or nf in ("ask", "wait"):
                    continue
                if not r.get("form_url"):
                    continue
                made = _created(r)
                fc = r.get("fc") if isinstance(r.get("fc"), dict) else {}  # the form clock's own notes (r5 vol)
                when_said = r.get("claimed_at") or fc.get("claimed")
                said = r.get("status") == "claimed" or bool(when_said) or any(r.get(k) for k in ("claimed", "submit_claimed"))
                at = _when(when_said) if isinstance(when_said, str) else None
                if made is None or not datetime.timedelta(0) <= now - made <= FLOW_SILENT_WINDOW:
                    continue
                waiting.append(made)
                if said and not nf:
                    claimed.append(at or made)
    return {"waiting": sorted(waiting), "claimed": sorted(claimed)}


def _ops_counts() -> dict:
    with _req_lock:
        people = [u for u in users.values() if isinstance(u, dict)]
        signed = sum(1 for u in people if has_profile(u))
        swaps = sum(1 for u in people for rec in (u.get("approvals") or {}).values()
                    if isinstance(rec, dict) and (rec.get("status") == "pending"
                                                  or any((rec.get(s) or {}).get("state") == "open" for s in ("todo", "undo") if isinstance(rec.get(s), dict))))
        queue = len(_group_pending) + len(_group_outbox)
    return {"users": signed, "swaps": swaps, "queue": queue}


def _ops_note_result(n: int = 1) -> None:
    """A flow result reached the bot (whether or not it matched somebody)."""
    try:
        now = _utcnow()
        day = _coord_local(now).date().isoformat()
        with _ops_lock:
            _ops["last_result"] = now.isoformat(timespec="seconds")
            _ops["results"][day] = int(_ops["results"].get(day) or 0) + max(int(n), 1)
            for old in sorted(_ops["results"])[:-10]:
                del _ops["results"][old]
        _ops_save()
    except Exception:  # noqa: BLE001
        pass


_apply_results_plain = apply_results


def apply_results(items) -> int:  # noqa: F811 -- wraps the function of the same name above
    with _busy():
        _ops_note_result(1 if isinstance(items, dict) else len(items or []) or 1)
        return _apply_results_plain(items)


def _ops_problems(now=None) -> list:
    """Short phrases for the heartbeat and /status: what is wrong right now."""
    now = now or _utcnow()
    out = []
    if _ops_mem["volume"]:
        out.append("data is NOT on a volume")
    if _ops_mem["save_failed"] is not None:
        out.append("saving fails since " + _coord_local(_ops_mem["save_failed"]).strftime("%H:%M"))
    if _ops_mem["recovery"]:
        out.append(_ops_mem["recovery"])
    if _telegram_down(now):
        out.append("Telegram unreachable")
    if _ops_mem["webhook"] and _ops_mem["webhook"] != "ok":
        out.append("webhook: " + _ops_mem["webhook"])
    if FLOW_RESULT_RSS and not FLOW_RESULT_SECRET:
        out.append("result address has no secret")
    return out


def heartbeat_line(now=None) -> str:
    now = now or _utcnow()
    yesterday = (_coord_local(now).date() - datetime.timedelta(days=1)).isoformat()
    with _ops_lock:
        results = int(_ops["results"].get(yesterday) or 0)
    forms, counts, problems = _ops_forms(now), _ops_counts(), _ops_problems(now)
    head = "✅ Bot OK" if not problems else "⚠️ Bot is running, but: " + "; ".join(problems)
    return (f"{head} · {results} result{'s' if results != 1 else ''} yesterday · {len(forms['waiting'])} waiting · "
            f"queue {counts['queue']} · {counts['users']} volunteers · build {BUILD_ID}")


def status_text() -> str:
    now = _utcnow()
    forms, counts, problems = _ops_forms(now), _ops_counts(), _ops_problems(now)
    started = _ops_mem["started"] or now
    with _ops_lock:
        last = _when(_ops["last_result"])
        owner_q = len(_ops["queue"])
    err = _ops_mem["last_error"]
    info = call("getWebhookInfo", {}) if BOT_TOKEN else {}
    hook = info.get("result") if isinstance(info, dict) and isinstance(info.get("result"), dict) else None
    if hook is None:
        hook_line = "could not ask Telegram"
    else:
        bits = ["address OK" if hook.get("url") == _webhook_wanted() else "ADDRESS IS NOT THIS BOT",
                f"{int(hook.get('pending_update_count') or 0)} waiting"]
        if hook.get("last_error_message"):
            when = datetime.datetime.fromtimestamp(int(hook.get("last_error_date") or 0), datetime.timezone.utc)
            bits.append(f"last error {_ago(now - when)} ago: {_owner_clean(hook['last_error_message'])[:100]}")
        else:
            bits.append("no errors")
        hook_line = ", ".join(bits)
    copies = _backup_files()
    lines = [
        "Bot status" + (" — " + "; ".join(problems) if problems else " — OK"),
        f"Up {_ago(now - started)} · build {BUILD_ID} · Python {sys.version.split()[0]}",
        f"Volunteers signed up: {counts['users']}",
        f"Forms waiting for a result (last 6 h): {len(forms['waiting'])}"
        + (f", oldest {_ago(now - forms['waiting'][0])}" if forms["waiting"] else "")
        + (f"; {len(forms['claimed'])} say they pressed Submit" if forms["claimed"] else ""),
        f"Open swaps: {counts['swaps']}",
        f"Messages waiting to be sent: {counts['queue']}" + (f" (+{owner_q} for you)" if owner_q else ""),
        "Last form result: " + (f"{_ago(now - last)} ago ({_coord_local(last).strftime('%b %d %H:%M')} New York)" if last else "none recorded yet"),
        "Last error: " + (f"{_ago(now - err[1])} ago: {err[0][:200]}" if err else "none since this start"),
        "Webhook: " + hook_line,
        "Data: " + ("NOT SAVING" if _ops_mem["save_failed"] is not None else "saved OK") + " · "
        + ("NOT on a volume" if _ops_mem["volume"] else "volume OK") + " · "
        + (f"newest daily copy {copies[-1].rsplit(BACKUP_SUFFIX, 1)[-1]}" if copies else "no daily copy yet"),
    ]
    return _scrub_log("\n".join(lines))


def health_report() -> "tuple[int, bytes]":
    """GET /health: no secrets, nothing personal. 503 when the state cannot
    be written, when Telegram has been unreachable for more than 5 minutes,
    or when this copy has been superseded / is shutting down."""
    now = _utcnow()
    writable = _state_writable()
    down = _telegram_down(now)
    with _ops_lock:
        last = _when(_ops["last_result"])
        owner_q = len(_ops["queue"])
    ok = writable and not down and not _ops_passive()
    body = {
        "ok": ok,
        "build": BUILD_ID,
        "uptime_s": int((now - (_ops_mem["started"] or now)).total_seconds()),
        "telegram_ok_age_s": int((now - _ops_mem["tg_ok"]).total_seconds()) if _ops_mem["tg_ok"] else None,
        "telegram_unreachable": down,
        "queue": _ops_counts()["queue"] + owner_q,
        "state_writable": writable,
        "volume_ok": not _ops_mem["volume"],
        "last_result_age_s": int((now - last).total_seconds()) if last else None,
        "forms_waiting": len(_ops_forms(now)["waiting"]),
        "passive": _ops_passive(),
    }
    return (200 if ok else 503), (json.dumps(body) + "\n").encode()


# ---- watchdogs ---------------------------------------------------------------

def _watch_flow(now) -> bool:
    """The only sign the bot can have that Power Automate stopped: forms wait
    and NO result at all arrives."""
    forms = _ops_forms(now)
    with _ops_lock:
        last = _when(_ops["last_result"])
    old = [t for t in forms["waiting"] if now - t > FLOW_SILENT_AFTER and (last is None or last < t)]
    said = [t for t in forms["claimed"] if last is None or last < t]
    if not old and len(said) < 2:
        return False
    since = _coord_local(last).strftime("%b %d %H:%M") + " New York" if last else "this build started counting"
    n = max(len(old), len(said))
    return alert_owner(
        "flow-silent",
        f"{n} form{'s have' if n != 1 else ' has'} been waiting for a result"
        + (f" for more than {int(FLOW_SILENT_AFTER.total_seconds() // 60)} minutes" if old else "")
        + (f" ({len(said)} volunteer{'s say they' if len(said) != 1 else ' says they'} pressed Submit)" if said else "")
        + f", and no form result at all has reached the bot since {since}. If the form was really submitted, the Power Automate "
        "flow is stopped or cannot reach the bot: open the flow's run history now. (If nobody pressed Submit, nothing is wrong.)")


def _watch_queue(now) -> list:
    """Messages that have waited more than 15 minutes; a group that refuses posts."""
    stuck, group_bad, raised = [], False, []
    quiet = _quiet_hours(now)
    with _req_lock:
        items = list(_group_pending)
    for item in items:
        made = _when(item.get("at"))
        chat = item.get("chat")
        if made is None:
            continue
        is_group = _is_chat_id(chat) and chat < 0
        if is_group and (item.get("blocked") or (int(item.get("tries") or 0) >= 3 and now - made > datetime.timedelta(minutes=5))):
            group_bad = True
        if item.get("blocked") or (item.get("quiet") and quiet):
            continue  # a volunteer who blocked the bot; a reminder that waits for the morning
        if now - made > QUEUE_STUCK_AFTER:
            stuck.append(made)
    if group_bad and alert_owner("group-unreachable", "The bot cannot post in the coordinators' group: Telegram refuses its messages. "
                                 "Check that the bot is still a member (and an admin) of the group and that the group was not "
                                 "replaced by a new one. Swaps are kept and posted when it works again."):
        raised.append("group-unreachable")
    if stuck and alert_owner("queue-stuck", f"{len(stuck)} message{'s have' if len(stuck) != 1 else ' has'} been waiting to be sent for "
                             f"more than 15 minutes (the oldest for {_ago(now - min(stuck))}). Telegram is refusing them or cannot be "
                             "reached. They are kept and tried again."):
        raised.append("queue-stuck")
    return raised


def _watch_groups() -> bool:
    """Hourly: can the bot still see each coordinators' group?"""
    bad = False
    for group in sorted({g for g in SWAP_APPROVAL_CHATS.values() if _is_chat_id(g)}):
        result = call("getChat", {"chat_id": group})
        if isinstance(result, dict) and result.get("ok") is False and result.get("error_code") in (400, 403):
            bad = True
    if bad:
        return alert_owner("group-unreachable", "The bot cannot see the coordinators' group any more (it was removed, or the group "
                           "was replaced by a new one with a new id). Swaps cannot be posted until this is fixed: add the bot "
                           "again, or put the new group id in SWAP_APPROVAL_CHAT.")
    return False


def webhook_check() -> list:
    """Hourly: what does Telegram say about delivering to this bot? A wrong
    address, a delivery error since this start, or more than 20 updates
    waiting: the owner is told and the webhook is registered again (pending
    updates are kept)."""
    wanted = _webhook_wanted()
    if not wanted:
        return []
    answer = call("getWebhookInfo", {})
    info = answer.get("result") if isinstance(answer, dict) else None
    if not isinstance(info, dict):
        return ["no-answer"]
    now, problems = _utcnow(), []
    pending = info.get("pending_update_count") if isinstance(info.get("pending_update_count"), int) else 0
    if info.get("url") != wanted:
        problems.append("moved")
        alert_owner("webhook-moved", "Telegram was sending this bot's messages to a different address"
                    + (" (no address at all)" if not info.get("url") else "")
                    + ": another copy of the bot was probably started with the same token (a test run, a second Railway service, "
                    "a pull-request environment). I have pointed Telegram back here. If this repeats, find and stop the other copy.")
    err_at = info.get("last_error_date")
    started = _ops_mem["started"]
    if isinstance(err_at, int) and info.get("last_error_message"):
        when = datetime.datetime.fromtimestamp(err_at, datetime.timezone.utc)
        if now - when < datetime.timedelta(hours=1) and (started is None or when > started + datetime.timedelta(seconds=60)):
            problems.append("error")
            alert_owner("webhook-error", f"Telegram could not deliver messages to the bot {_ago(now - when)} ago "
                        f"(\"{_owner_clean(info['last_error_message'])[:120]}\"). {pending} waiting. Volunteers' taps may have been "
                        "answered late. If this keeps coming, look at the Railway deployment.")
    if pending > WEBHOOK_PENDING_MAX:
        problems.append("backlog")
        alert_owner("webhook-backlog", f"{pending} messages from volunteers are waiting at Telegram and not reaching the bot. "
                    "The bot may be overloaded, asleep or restarting. Look at the Railway deployment.")
    allowed = info.get("allowed_updates")
    if not problems and (sorted(allowed or []) != sorted(WEBHOOK_UPDATES)
                         or info.get("max_connections") not in (None, WEBHOOK_MAX_CONNECTIONS)):
        problems.append("settings")
    if problems:
        set_webhook()
    _ops_mem["webhook"] = "ok" if not [p for p in problems if p != "settings"] else ", ".join(p for p in problems if p != "settings")
    return problems


def ops_tick() -> list:
    """Once a minute. Everything is decided from the bot's clock and the
    saved state, so it carries on after a restart. Returns what it did (for
    the log and the tests). Never raises."""
    did = []
    if not lease_check():
        return did
    now = _utcnow()
    local = _coord_local(now)
    today = local.date().isoformat()

    def step(name, fn):
        try:
            if fn():
                did.append(name)
        except Exception:  # noqa: BLE001 -- one check must not stop the others
            logger.exception("Ops check failed: %s", name)

    step("beat", lambda: _lease_beat())
    if BOT_TOKEN and (_ops_mem["tg_ok"] is None or now - _ops_mem["tg_ok"] > TELEGRAM_PING_AFTER):
        step("ping", lambda: bool(call("getMe", {})))  # keeps "Telegram reachable?" fresh when nobody writes
    if _telegram_down(now):
        # (cannot be delivered until Telegram answers again: it then says how long it was)
        step("telegram-down", lambda: alert_owner("telegram-down", "The bot could not reach Telegram for more than 5 minutes "
                                                  f"(since {_coord_local(_ops_mem['tg_fail']).strftime('%H:%M')} New York). "
                                                  "Messages were kept and are sent now that it works again."))
    step("flow-silent", lambda: _watch_flow(now))
    step("queue", lambda: _watch_queue(now))
    step("volume", lambda: bool(_volume_check(log=False)))  # (said again every 6 hours for as long as it is true)
    step("disk-low", lambda: shutil.disk_usage(os.path.dirname(STATE_FILE) or ".").free < DISK_FREE_MIN and alert_owner(
        "disk-low", "The volume with the bot's data is almost full (less than 10 MB free). Saving will start to fail. "
        "Make the volume bigger in Railway."))
    if _ops_mem["hourly"] is None:
        _ops_mem["hourly"] = now - datetime.timedelta(minutes=55)  # first look 5 minutes after the start
    if now - _ops_mem["hourly"] >= datetime.timedelta(hours=1):
        _ops_mem["hourly"] = now
        if BOT_TOKEN:
            step("webhook", lambda: bool(webhook_check()))
            step("groups", _watch_groups)
    with _ops_lock:
        new_day = _ops.get("day") != today
        _ops["day"] = today
    if new_day:
        step("backup", lambda: bool(backup_state()))
        _marker_write()
    if (local.hour, local.minute) >= HEARTBEAT_AT:
        with _ops_lock:
            due = _ops.get("hb_day") != today
            _ops["hb_day"] = today
        if due:
            if FLOW_RESULT_RSS and not FLOW_RESULT_SECRET and ENV_LABEL.strip().upper() != "UAT":
                step("no-secret", lambda: alert_owner(
                    f"no-result-secret:{today}", "FLOW_RESULT_SECRET is not set: anyone who knows the bot's address can tell a "
                    "volunteer \"you're marked off\" when the schedule says otherwise. Set FLOW_RESULT_SECRET in Railway and add "
                    "&k=<the secret> to the address in the flow (README_DEPLOY, step 'Result secret')."))
            if OWNER_ALERT_CHATS:
                step("heartbeat", lambda: _owner_enqueue(f"heartbeat:{today}", heartbeat_line(now)))
            _ops_save()
    step("owner-flush", lambda: owner_flush() > 0)
    return did


def ops_loop() -> None:
    last = time.monotonic() - OPS_TICK_SECONDS + 20  # the first minute check 20 s after the start
    while not _ops_stop.is_set():
        _owner_wake.wait(OPS_FAST_SECONDS)
        _owner_wake.clear()
        if _ops_stop.is_set():
            return
        try:
            if not lease_check():
                continue
            owner_flush()
            if time.monotonic() - last >= OPS_TICK_SECONDS:
                last = time.monotonic()
                ops_tick()
        except Exception:  # noqa: BLE001 -- the safety net must not fall down itself
            logger.exception("The ops check loop failed")


# ---- timers of a superseded copy stop ---------------------------------------

_coord_tick_plain = coord_tick


def coord_tick() -> bool:  # noqa: F811 -- wraps the function of the same name above
    if not lease_check() or _ops_stop.is_set():
        return False
    _hold_tick()
    changed = _coord_tick_plain()
    _sweep_all_forms()
    return changed


_outbox_due_plain = _outbox_due


def _outbox_due(now=None) -> bool:  # noqa: F811 -- wraps the function of the same name above
    return _outbox_due_plain(now) if lease_check() and not _ops_stop.is_set() else False


# ---- owner commands (only in OWNER_ALERT_CHAT) ---------------------------------

def _owner_reply(chat, text: str) -> None:
    _owner_tls.sending = True
    try:
        call("sendMessage", {"chat_id": chat, "text": (f"[{ENV_LABEL}] " if ENV_LABEL else "") + text, "disable_web_page_preview": True})
    finally:
        _owner_tls.sending = False


def _owner_command(update) -> bool:
    """/status, /backup and /chatid typed in the owner's alert chat -- and
    nowhere else (in any other chat they are handled as before: nothing new
    is ever said to a volunteer). True = handled here."""
    msg = update.get("message") if isinstance(update, dict) else None
    chat = msg.get("chat") if isinstance(msg, dict) else None
    text = msg.get("text") if isinstance(msg, dict) else None
    if not isinstance(chat, dict) or not _is_chat_id(chat.get("id")) or not isinstance(text, str) or not text.startswith("/"):
        return False
    chat_id = chat["id"]
    cmd = text.split()[0].split("@")[0].lower()
    if cmd not in ("/status", "/backup", "/chatid") or chat_id not in OWNER_ALERT_CHATS:
        return False
    if _update_repeat(update):
        return True
    if cmd == "/chatid":
        _owner_reply(chat_id, f"This chat's id: {chat_id} (the bot's alerts come here)")
    elif cmd == "/status":
        _owner_reply(chat_id, status_text())
    elif not OWNER_BACKUP_TO_CHAT:
        _owner_reply(chat_id, "Sending the data file into a chat is switched off, because the file holds every volunteer's phone "
                     "number. Daily copies are kept on the volume (7 days). To allow /backup here, set OWNER_BACKUP_TO_CHAT=1.")
    else:
        flush_state()
        try:
            with open(STATE_FILE, "rb") as f:
                raw = f.read()
        except OSError:
            raw = b""
        name = f"users-{_coord_local(_utcnow()).strftime('%Y%m%d-%H%M')}.json"
        if not raw or not _send_document(chat_id, name, raw, "Bot data. Contains phone numbers: keep it private, delete it from this chat when stored."):
            _owner_reply(chat_id, "The data file could not be sent (see the log). The daily copies on the volume are not affected.")
    return True


_process_update_plain = process_update


def process_update(update: dict):  # noqa: F811 -- wraps the function of the same name above
    try:
        if _owner_command(update):
            return None
    except Exception:  # noqa: BLE001
        logger.exception("An owner command failed")
    return _process_update_plain(update)


# ---- shutdown: finish what is in flight, then save ----------------------------

class _busy:
    """Counts work that must not be cut off by a redeploy (an update being
    handled, a flow result being applied)."""

    def __enter__(self):
        with _inflight_lock:
            _inflight[0] += 1

    def __exit__(self, *exc):
        with _inflight_lock:
            _inflight[0] -= 1
        return False


_run_update_plain = _run_update


def _run_update(update) -> None:  # noqa: F811 -- wraps the function of the same name above
    with _busy():
        _run_update_plain(update)


def _ops_force_exit() -> None:
    try:
        save_users(sync=False)
    finally:
        os._exit(0)


def _ops_begin_stop() -> bool:
    """SIGTERM. With the HTTP server running: stop accepting (Telegram and
    the flow try again and reach the next deployment), and let main() finish
    the work in flight and save -- all within 10 seconds. False when there is
    no server yet (the caller saves and exits as before)."""
    server = _http_server
    if server is None:
        return False
    if not _ops_stop.is_set():
        _ops_stop.set()
        _owner_wake.set()
        threading.Thread(target=server.shutdown, daemon=True, name="http-stop").start()
        timer = threading.Timer(SHUTDOWN_HARD_SECONDS, _ops_force_exit)
        timer.daemon = True
        timer.start()
    return True


def ops_shutdown() -> None:
    """After serve_forever returned: wait (at most SHUTDOWN_WAIT_SECONDS)
    for running handlers, then write everything to disk."""
    deadline = time.monotonic() + SHUTDOWN_WAIT_SECONDS
    while time.monotonic() < deadline:
        with _inflight_lock:
            if _inflight[0] <= 0:
                break
        time.sleep(0.05)
    with _inflight_lock:
        left = _inflight[0]
    flush_state()
    logger.info("Stopped: state saved%s", f"; {left} update(s) were still being handled" if left > 0 else "")


def _on_sigterm(signum, frame) -> None:  # noqa: F811 -- replaces the function of the same name above
    if _ops_begin_stop():
        return
    flush_state()
    raise SystemExit(0)


# ---- start-up -------------------------------------------------------------------

_load_users_plain = load_users


def load_users() -> None:  # noqa: F811 -- wraps the function of the same name above
    """As before; afterwards the owner is told when the saved state could
    not be read as it was (a damaged file, or the recovery file was used)."""
    def trouble():
        return set(glob.glob(glob.escape(STATE_FILE) + ".bad-*")) | set(glob.glob(glob.escape(STATE_FILE) + RECOVERY_SUFFIX + ".used-*"))
    try:
        before = trouble()
    except Exception:  # noqa: BLE001
        before = set()
    _load_users_plain()
    try:
        new = trouble() - before
        if _state_frozen or new:
            _ops_mem["recovery"] = "the saved state was damaged at the last start"
            alert_owner("state-recovery", "The bot's saved data could not be read as it was when the bot started"
                        + (" and the file could not be set aside, so saves go to a recovery file" if _state_frozen else "")
                        + f". It is running with what could be recovered ({len(users)} volunteer record(s)). Compare with the newest "
                        "daily copy before more is lost (README_DEPLOY, 'Restore').")
    except Exception:  # noqa: BLE001
        pass


def ops_start() -> None:
    """Called once by main() after the state is loaded."""
    had_state = os.path.exists(STATE_FILE)
    _ops_mem["started"] = _utcnow()
    _ops_load()
    lease_take()
    if not OWNER_ALERT_CHATS:
        logger.warning("OWNER_ALERT_CHAT is not set: NOBODY will be told when the bot, the flow, the group or the storage stops working")
    _volume_check()
    _marker_check(had_state)
    backup_state()  # the file as the previous run left it, before this build writes anything
    now = _utcnow()
    with _ops_lock:
        _ops["starts"] = [s for s in _ops["starts"] if (_when(s) or now) > now - datetime.timedelta(minutes=10)] + [now.isoformat(timespec="seconds")]
        starts = len(_ops["starts"])
    if starts >= 3:
        alert_owner("restart-loop", f"The bot has started {starts} times in the last 10 minutes: it is probably crashing and being "
                    "restarted. Look at the Railway deployment log.")
    with _lock:
        n = sum(1 for u in users.values() if isinstance(u, dict) and has_profile(u))
    with _ops_lock:  # forms opened before the first start of a build with the form clock: nobody is messaged about those
        _ops["fc_since"] = _ops.get("fc_since") or now.isoformat(timespec="seconds")
    _ops_save()
    logger.info("Build %s, Python %s, %d volunteer(s), data folder %s", BUILD_ID, sys.version.split()[0], n, os.path.dirname(STATE_FILE))
    threading.Thread(target=ops_loop, daemon=True, name="ops").start()


# --------------------------------------------------------------------------
# HTTP plumbing (same shape as v1 -- webhook, not polling; see that file's
# docstring for why: Railway's free tier needs a serverless HTTP service)
# --------------------------------------------------------------------------


MAX_BODY_BYTES = 1_000_000


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "vs-absence-bot-v2"
    timeout = 15  # seconds a connection may sit idle (slow or silent clients are dropped)

    def log_message(self, fmt, *args):
        try:
            line = fmt % args
        except Exception:  # noqa: BLE001
            line = str(fmt)
        if "?" in line:
            # Query strings carry the form's answers (phone digits, email): nothing
            # after the first "?" is logged, whatever the request line looks like.
            line = line.split("?", 1)[0] + "?[…]"
        logger.info("%s - %s", self.address_string(), _scrub_log(line))

    def _send(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _refuse(self, code, body=b""):
        """Answer without having read the request body: the connection can't be reused."""
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self._discard_body()

    def _discard_body(self) -> None:
        """Throw away (never keep) what the client is still sending, for a
        short while, so it gets the answer instead of a reset connection."""
        try:
            left = min(int(self.headers.get("Content-Length") or 0), 64_000_000)
            deadline = time.monotonic() + 10
            self.wfile.flush()
            self.connection.settimeout(2)
            while left > 0 and time.monotonic() < deadline:
                chunk = self.rfile.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
        except Exception:  # noqa: BLE001
            pass

    def handle(self):
        try:
            super().handle()
        except OSError:  # the client went away or stopped sending: nothing to report
            self.close_connection = True
        except Exception:  # noqa: BLE001
            logger.exception("HTTP request failed")

    def _client_ip(self) -> str:
        # Behind the host's proxy the caller is the last address the proxy added.
        forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        return forwarded[:60] or self.client_address[0]

    def _send_feed(self, code, body, head: bool, extra=()):
        ctype = "application/rss+xml; charset=utf-8" if code != 403 else "text/plain"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _rss(self, head: bool) -> bool:
        """Serve RSS_PATH when FLOW_RESULT_RSS=1. Checked before any other
        routing, so the strict webhook path match never sees it."""
        path, _, query = self.path.partition("?")
        if not (FLOW_RESULT_RSS and path == RSS_PATH):
            return False
        try:
            asked = urllib.parse.parse_qs(query, keep_blank_values=True)
            k = (asked.get("k") or [""])[0].strip()
            who = _digits((asked.get("phone4") or asked.get("phone") or [""])[0])[-4:]
        except Exception:  # noqa: BLE001
            k = who = ""
        if not _secret_ok(k) and not _rate_ok(self._client_ip(), who):
            _rate_refused()
            self._send_feed(429, rss_body(None), head, (("Retry-After", str(int(RESULT_RATE_WINDOW))),))
            return True
        try:
            code, body = handle_flow_result_rss(query, apply=not head)
        except Exception:  # noqa: BLE001 -- the connector must always get a feed
            logger.exception("RSS flow result failed")
            code, body = 200, rss_body(None)
        self._send_feed(code, body, head)
        return True

    def send_error(self, code, message=None, explain=None):
        """A result URL longer than the server reads (64 kB) still gets a
        valid, empty feed: the connector must never see an error page."""
        line = getattr(self, "raw_requestline", b"") or b""
        if code == 414 and FLOW_RESULT_RSS and line.split(b"?", 1)[0] in (b"GET " + RSS_PATH.encode(), b"HEAD " + RSS_PATH.encode()):
            head = line.startswith(b"HEAD")
            try:
                # Read the rest of the request (bounded), so closing does not reset the connection.
                left = 2_000_000
                while left > 0 and not line.endswith(b"\n"):
                    line = self.rfile.readline(65536)
                    left -= len(line) or left
                while left > 0:
                    line = self.rfile.readline(65536)
                    left -= len(line) or left
                    if line in (b"\r\n", b"\n", b""):
                        break
            except Exception:  # noqa: BLE001
                pass
            self.request_version = "HTTP/1.1"
            self.requestline, self.command, self.path = "(over-long request line)", "GET", RSS_PATH
            self.close_connection = True
            body = rss_body(None)
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        super().send_error(code, message, explain)

    def _health(self, head: bool) -> bool:
        """GET or HEAD /health (r5 ops). Also: a copy that was superseded or
        is shutting down answers 503 to everything, so the caller tries again
        and reaches the copy that is in charge."""
        path = self.path.split("?", 1)[0]
        if path != HEALTH_PATH and not _ops_passive():
            return False
        code, body = health_report() if path == HEALTH_PATH else (503, b"restarting, try again\n")
        self.send_response(code)
        self.send_header("Content-Type", "application/json" if path == HEALTH_PATH else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if code == 503 and path != HEALTH_PATH:
            self.send_header("Retry-After", "5")
        self.end_headers()
        if not head:
            self.wfile.write(body)
        return True

    def do_GET(self):
        if self._health(head=False):
            return
        if self._rss(head=False):
            return
        self._send(200, b"vs-absence-bot-v2 is awake\n")

    def do_HEAD(self):
        if self._health(head=True):
            return
        if self._rss(head=True):
            return
        # Any other HEAD: same as before this method existed.
        self.send_error(501, "Unsupported method (%r)" % self.command)

    def _read_body(self) -> "bytes | None":
        """The request body, or None after an error answer was sent: no
        length (411), a bad one (400), over MAX_BODY_BYTES (413), or a client
        that stopped sending (408)."""
        raw = self.headers.get("Content-Length")
        if raw is None:
            self._refuse(411, b"length required\n")
            return None
        try:
            length = int(raw.strip())
            if length < 0 or not raw.strip().isdigit():
                raise ValueError
        except ValueError:
            self._refuse(400, b"bad length\n")
            return None
        if length > MAX_BODY_BYTES:
            self._refuse(413, b"too large\n")
            return None
        try:
            body = self.rfile.read(length) if length else b""
        except Exception:  # noqa: BLE001 -- timed out or the client went away
            self.close_connection = True
            return None
        if len(body) != length:
            self._refuse(408, b"incomplete\n")
            return None
        return body

    def do_POST(self):
        if _ops_passive():  # r5 ops: superseded or shutting down -- Telegram / the flow try again
            self._refuse(503, b"restarting, try again\n")
            return
        # Path and secrets first; a body is only read for a caller that may send one.
        if FLOW_RESULT_SECRET and self.path.split("?", 1)[0] == RESULT_PATH:
            secret = self.headers.get("X-VS-Secret")
            if not _secret_ok(secret):
                self._refuse(403 if _rate_ok(self._client_ip()) else 429, b'{"ok":false}')
                return
            raw = self._read_body()
            if raw is None:
                return
            code, body = handle_flow_result(raw, secret)
            self._send(code, body, "application/json")
            return
        if self.path != URL_PATH:
            self._refuse(404, b"not found\n")
            return
        given = self.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
        if SECRET_TOKEN and not hmac.compare_digest(given.encode("utf-8", errors="replace"), SECRET_TOKEN.encode()):
            self._refuse(403, b"forbidden\n")
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            update = json.loads(raw or b"{}")
        except Exception as exc:  # noqa: BLE001 -- includes RecursionError on absurd nesting
            logger.error("Bad update JSON: %s", type(exc).__name__)
            self._send(200)
            return

        # Answer Telegram immediately, do the work in a thread -- keeps
        # webhook round-trips fast and avoids Telegram retry storms.
        self._send(200)
        if isinstance(update, dict):
            threading.Thread(target=_run_update, args=(update,), daemon=True).start()


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is not set.")
    load_users()
    startup_warnings()
    ops_start()  # r5 ops: lease, volume check, daily copy, the owner's alerts and the minute check
    atexit.register(flush_state)
    try:
        signal.signal(signal.SIGTERM, _on_sigterm)  # the host stops the container with SIGTERM
    except ValueError:  # not the main thread
        pass
    threading.Thread(target=_resume_loop, daemon=True).start()
    threading.Thread(target=ensure_webhook, daemon=True).start()
    if RESULT_FEED_URL:
        threading.Thread(target=feed_loop, daemon=True).start()
    if SWAP_ENABLED:
        threading.Thread(target=coord_loop, daemon=True).start()  # reminders for the coordinators' group
    threading.Thread(target=outbox_loop, daemon=True).start()  # retries of messages Telegram refused
    threading.Thread(target=form_loop, daemon=True).start()  # r5 vol: the form clock (also with swaps switched off)
    threading.Thread(target=ensure_commands, daemon=True).start()  # r5 vol: the "/" menu shows what the bot handles
    global _http_server
    server = _http_server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    logger.info("VS Absence bot v2 listening on port %s (webhook path %s)", PORT, URL_PATH)
    server.serve_forever()
    ops_shutdown()  # r5 ops: SIGTERM stopped the server -- finish what is in flight, save, leave


if __name__ == "__main__":
    main()
