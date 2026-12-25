"""Second language (Gujarati) for the VS absence bot. Standard library only.

gettext style: the ENGLISH text is the key.

    T("You give up: {shift}", shift=...)   # a literal key, named placeholders
    N("🏠 Menu")                            # marks a constant as a key; returns it unchanged
    T_dyn(MENU_SICK)                        # translates a key that was marked with N()

Which language T() answers in is decided per thread by use_lang():

    with use_lang(lang_for(chat_id)):       # the RECIPIENT's language
        send_message(chat_id, T("..."))

Outside any use_lang() the language is English, so background threads, log
lines and everything for the coordinators' group stay English unless a
volunteer's language is asked for explicitly.

    en -> the key itself
    gu -> lang_gu.GU[key] when it is filled in AND has exactly the key's
          placeholders; otherwise the key (and a WARNING for a bad value).

Typed input: to_latin() turns Gujarati digits and the Gujarati words listed
in lang_gu.py into the English words the bot's parsers already understand
("કાલે સવારે" -> "tomorrow morning"). It is applied where text is PARSED,
never to text that is stored or sent on (names, reasons).
"""

import contextlib
import functools
import logging
import re
import string
import threading
import unicodedata

import types

logger = logging.getLogger("vs-absence-bot-v2")

# The translation file is DATA: the bot must start and serve English without
# it. Missing, not valid Python, raising while it is imported, or GU not a
# table: logged, and every text stays English (see load_problem / selfcheck).
load_problem = ""
try:
    import lang_gu
except Exception as _exc:  # noqa: BLE001 -- a missing or broken lang_gu.py never stops the bot
    load_problem = f"lang_gu.py could not be loaded ({type(_exc).__name__}: {str(_exc)[:120]})"
    lang_gu = types.ModuleType("lang_gu")
    lang_gu.GU = {}
if not isinstance(getattr(lang_gu, "GU", None), dict):
    load_problem = load_problem or "lang_gu.py has no GU = {...} table"
    lang_gu.GU = {}
if load_problem:
    logger.warning("%s: every text stays English", load_problem)

LANGS = ("en", "gu")
LANG_NAMES = {"en": "English", "gu": "ગુજરાતી"}  # each in its own script, never translated
LANG_PROMPT = "Language / ભાષા"                  # /language: the same line for everybody
GU = lang_gu.GU

_tls = threading.local()
_user_lookup = None          # chat id -> the volunteer's record (set by bot.py)
_enabled = lambda: True      # noqa: E731 -- the bot's on/off switch (set by bot.py)
_registered: set = set()     # keys marked with N()
_fields_cache: dict = {}
_verdict: dict = {}          # (key, translation) -> usable?
_warned: set = set()


def bind(user_lookup, enabled=None) -> None:
    """bot.py tells this module how to find a volunteer's record and whether
    the second language is switched on."""
    global _user_lookup, _enabled
    _user_lookup = user_lookup
    if enabled is not None:
        _enabled = enabled


def current_lang() -> str:
    return getattr(_tls, "lang", "en")


@contextlib.contextmanager
def use_lang(code):
    """Everything rendered inside is in this language (unknown code = en)."""
    prev = current_lang()
    _tls.lang = code if code in LANGS else "en"
    try:
        yield
    finally:
        _tls.lang = prev


def english(fn):
    """Decorator: this function always words things in English (coordinators'
    group, form values, texts kept in the saved state)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with use_lang("en"):
            return fn(*args, **kwargs)
    return wrapper


def lang_for(chat_id) -> str:
    """The language of whoever reads messages in this chat. Groups, unknown
    chats and volunteers who never chose: en."""
    if _user_lookup is None or not _enabled():
        return "en"
    try:
        u = _user_lookup(chat_id)
    except Exception:  # noqa: BLE001
        return "en"
    code = u.get("lang") if isinstance(u, dict) else None
    return code if code in LANGS else "en"


def selfcheck(keys=None) -> list:
    """Problems with the translation file, as sentences for the log (empty:
    fine). Called once at start-up; nothing here can raise."""
    out = [load_problem] if load_problem else []
    try:
        bad = [k for k, v in list(GU.items()) if v and isinstance(k, str) and _translation(k) is None]
        if bad:
            out.append(f"{len(bad)} Gujarati text(s) cannot be used (wrong type, or their {{placeholders}} differ from the "
                       f"English ones) and are shown in English, e.g. {bad[0][:60]!r}")
        if not load_problem and not any(isinstance(v, str) and v for v in GU.values()):
            out.append("lang_gu.py holds no translated text")
        _input_rules()
        if _input_cache.get("broken"):
            out.append("the typed-word lists of lang_gu.py could not be read: Gujarati typed answers are not understood "
                       f"({_input_cache['broken']})")
    except Exception as exc:  # noqa: BLE001
        out.append(f"lang_gu.py could not be checked ({type(exc).__name__})")
    return out


def usable() -> bool:
    """False when there is no translation at all to show (the language
    switch is then not offered: it would switch to nothing)."""
    return not load_problem and any(isinstance(v, str) and v for v in GU.values())


def fields(text: str) -> frozenset:
    """The {placeholder} names of a template."""
    hit = _fields_cache.get(text)
    if hit is None:
        hit = frozenset(name for _lit, name, _spec, _conv in string.Formatter().parse(text) if name is not None)
        if len(_fields_cache) < 5000:
            _fields_cache[text] = hit
    return hit


BUTTON = "[button] "   # prefix of the keys of texts worded differently on a button (Tb / Nb)
# Placeholders a translation may leave out (so the translator decides, e.g., whether a
# date on a button shows its weekday). Everywhere else a missing placeholder is an error.
OPTIONAL_FIELDS = {
    BUTTON + "{wd}, {mon} {day}": {"wd"},
    BUTTON + "{wd}, {mon} {day}, {year}": {"wd"},
    BUTTON + "{wd1}, {mon} {day1}–{wd2}, {mon} {day2}": {"wd1", "wd2"},
    BUTTON + "{wd1}, {mon} {day1}–{wd2}, {mon} {day2}, {year}": {"wd1", "wd2"},
}


def _translation(key: str):
    """The Gujarati text for a key, or None (not filled in, or not safe)."""
    tr = GU.get(key)
    if not tr or not isinstance(tr, str):
        return None
    ok = _verdict.get((key, tr))
    if ok is None:
        try:
            want, have = fields(key), fields(tr)
            ok = (have <= want and (want - have) <= OPTIONAL_FIELDS.get(key, frozenset())
                  and not any("." in f or "[" in f or not f for f in have))
        except ValueError:  # a stray { or }
            want, have, ok = fields(key), None, False
        if len(_verdict) < 5000:
            _verdict[(key, tr)] = ok
    if not ok and key not in _warned:
        _warned.add(key)
        logger.warning("Gujarati text not used (its {placeholders} differ from the English ones): %r", key[:80])
    return tr if ok else None


def _render(key: str, text: str, kw: dict) -> str:
    if current_lang() == "gu":
        tr = _translation(key)
        if tr is not None:
            if not kw:
                return tr
            try:
                return tr.format(**kw)
            except (KeyError, IndexError, ValueError):
                if key not in _warned:
                    _warned.add(key)
                    logger.warning("Gujarati text not used (it could not be filled in): %r", key[:80])
    return text.format(**kw) if kw else text


def T(text: str, **kw) -> str:
    """Translate a literal key into the current language and fill it in."""
    return _render(text, text, kw)


def Tb(text: str, **kw) -> str:
    """T() for a text as it is worded ON A BUTTON, when that may differ from
    the same English words in a sentence (a part of the day, a date). The
    English is the same; the Gujarati is looked up under "[button] " + text."""
    return _render(BUTTON + text, text, kw)


def N(text: str) -> str:
    """Mark a constant as a key (so the catalogue lists it); returns it
    unchanged. Use T_dyn(constant) where it is shown."""
    _registered.add(text)
    return text


def Nb(text: str) -> str:
    """N() for a button wording (see Tb); shown with Tb_dyn(constant)."""
    _registered.add(BUTTON + text)
    return text


def T_dyn(key: str, **kw) -> str:
    """T() for a key that is not a literal at the call site: a constant, or
    an entry of a fixed table, that was marked with N()."""
    if key not in _registered and key not in _warned:
        _warned.add(key)
        logger.warning("T_dyn called with a text that is not a registered key: %r", str(key)[:80])
    return _render(key, key, kw)


def T_stored(key: str, **kw) -> str:
    """T() for a key that was SAVED with its placeholders (a message waiting
    in the bot's queue) and is worded when it is sent. The key was a literal
    marked with N() when it was stored; after a restart it may not have been
    marked again yet, so nothing is checked here."""
    return _render(str(key), str(key), kw)


def Tb_dyn(text: str, **kw) -> str:
    """Tb() for a constant that was marked with Nb()."""
    if BUTTON + text not in _registered and BUTTON + text not in _warned:
        _warned.add(BUTTON + text)
        logger.warning("Tb_dyn called with a text that is not a registered key: %r", str(text)[:80])
    return _render(BUTTON + text, text, kw)


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------

_EN_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_EN_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_EN_MONTHS_FULL = ["January", "February", "March", "April", "May", "June",
                   "July", "August", "September", "October", "November", "December"]
_EN_CAL_HEADERS = ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"]


def _names(en: list, gu_name: str) -> list:
    if current_lang() == "gu":
        gu = getattr(lang_gu, gu_name, None)
        if isinstance(gu, (list, tuple)) and len(gu) == len(en) and all(isinstance(x, str) and x for x in gu):
            return list(gu)
    return en


def weekday_short(d) -> str:
    return _names(_EN_WEEKDAYS, "WEEKDAYS_SHORT")[d.weekday()]


def month_short(month: int) -> str:
    return _names(_EN_MONTHS, "MONTHS_SHORT")[month - 1]


def month_full(month: int) -> str:
    return _names(_EN_MONTHS_FULL, "MONTHS_FULL")[month - 1]


def cal_headers() -> list:
    """The calendar's seven column heads, Sunday first."""
    return _names(_EN_CAL_HEADERS, "CAL_HEADERS")


def fmt_day(d, year: bool = False, button: bool = False) -> str:
    """'Wed, Dec 30' / 'Sat, Jan 2, 2027' -- 'બુધ, 30 ડિસે' / 'શનિ, 2 જાન્યુ 2027'.
    Western digits in every language. button=True: the date as it stands on a
    button (its own pattern, which may leave the weekday out)."""
    wd, mon = weekday_short(d), month_short(d.month)
    if button:
        if year:
            return Tb("{wd}, {mon} {day}, {year}", wd=wd, mon=mon, day=d.day, year=d.year)
        return Tb("{wd}, {mon} {day}", wd=wd, mon=mon, day=d.day)
    if year:
        return T("{wd}, {mon} {day}, {year}", wd=wd, mon=mon, day=d.day, year=d.year)
    return T("{wd}, {mon} {day}", wd=wd, mon=mon, day=d.day)


def fmt_range_button(a, b, year_a: bool = False, year_b: bool = False) -> str:
    """Two days ON A BUTTON, an unspaced en dash between them: 'Mon, Jan 4–Sun,
    Jan 10, 2027'. Two days of one month have their own pattern, so that a
    language can name the month once ('4–10 જાન્યુ 2027')."""
    if (a.year, a.month) == (b.year, b.month) and not year_a:
        wd1, wd2, mon = weekday_short(a), weekday_short(b), month_short(a.month)
        if year_b:
            return Tb("{wd1}, {mon} {day1}–{wd2}, {mon} {day2}, {year}", wd1=wd1, wd2=wd2, mon=mon, day1=a.day, day2=b.day,
                      year=b.year)
        return Tb("{wd1}, {mon} {day1}–{wd2}, {mon} {day2}", wd1=wd1, wd2=wd2, mon=mon, day1=a.day, day2=b.day)
    return Tb("{from_day}–{to_day}", from_day=fmt_day(a, year=year_a, button=True), to_day=fmt_day(b, year=year_b, button=True))


def fmt_month_year(month: int, year: int) -> str:
    """The calendar's title: 'December 2026'. It shares its row with the two
    arrows (a third of the width, 8 letter boxes): a language whose full
    month names are longer than that sets CAL_TITLE_SHORT_MONTH = True in its
    file and gets the short name ('ડિસે 2026')."""
    short = current_lang() == "gu" and getattr(lang_gu, "CAL_TITLE_SHORT_MONTH", True)
    return T("{month} {year}", month=month_short(month) if short else month_full(month), year=year)


# --------------------------------------------------------------------------
# Typed input in Gujarati (script, or Gujarati written in English letters)
# --------------------------------------------------------------------------

_GU_RANGE = "\u0A80-\u0AFF"
_GU_CHAR_RE = re.compile(f"[{_GU_RANGE}]")
_GU_DIGITS = {ord("૦") + i: str(i) for i in range(10)}
# People do not type vowel length, the anusvara or ઑ / ળ reliably: compare loosely.
_FOLD = {0x200C: None, 0x200D: None, 0x0ABC: None, 0x0A82: None,
         ord("ઈ"): "ઇ", ord("ઊ"): "ઉ", ord("ી"): "િ", ord("ૂ"): "ુ",
         ord("ઑ"): "ઓ", ord("ઍ"): "એ", ord("ૉ"): "ો", ord("ૅ"): "ે", ord("ળ"): "લ"}
_FOLD.update(_GU_DIGITS)
_PUNCT_RE = re.compile(r"[.,!?'\u2019\u2018\"।🙏👍\uFE0F\U0001F3FB-\U0001F3FF]+")


def fold(text) -> str:
    """Typed text as it is compared with the word lists (NFC, loose spelling,
    western digits). Latin letters are untouched."""
    return unicodedata.normalize("NFC", str(text or "")).translate(_FOLD)


def _words(name) -> list:
    out = []
    got = getattr(lang_gu, name, None)
    for w in got if isinstance(got, (list, tuple, set, frozenset)) else []:
        w = " ".join(fold(w).split()) if isinstance(w, str) else ""
        if w:
            out.append(w)
    return out


def _is_gu(word: str) -> bool:
    return bool(_GU_CHAR_RE.search(word))


def _alt(words) -> str:
    return "|".join(r"\s+".join(re.escape(p) for p in w.split()) for w in sorted(set(words), key=len, reverse=True))


_input_cache: dict = {}
_yn_cache: dict = {}


def reload_input_words() -> None:
    """After lang_gu's word lists were changed at run time (tests)."""
    _input_cache.clear()
    _yn_cache.clear()


_NO_RULES = {"table": {}, "froms": set(), "untils": set(), "near": {}, "dated": None, "gu": None, "first": None,
             "latin": None, "ordinal": None, "num_from": None, "near_re": None}


def _input_rules() -> dict:
    if _input_cache:
        return _input_cache
    try:
        return _build_input_rules()
    except Exception as exc:  # noqa: BLE001 -- a damaged word list must not break every typed message
        _input_cache.clear()
        _input_cache.update(_NO_RULES, broken=f"{type(exc).__name__}: {str(exc)[:80]}")
        logger.warning("The typed-word lists of lang_gu.py could not be read (%s): typed Gujarati is not understood",
                       _input_cache["broken"])
        return _input_cache


def _build_input_rules() -> dict:
    date_words, plain = {}, {}   # folded Gujarati / Latin phrase -> the English the parsers understand

    def put(table, name, english_word):
        for w in _words(name):
            table.setdefault(w.lower(), english_word)

    put(date_words, "TODAY_WORDS", "today")
    put(date_words, "TOMORROW_WORDS", "tomorrow")
    put(date_words, "DAY_AFTER_TOMORROW_WORDS", "day after tomorrow")
    for table_name in ("WEEKDAY_WORDS", "MONTH_WORDS"):
        for english_word, words in (getattr(lang_gu, table_name, None) or {}).items():
            for w in words or []:
                w = " ".join(fold(w).split()).lower() if isinstance(w, str) else ""
                if w:
                    date_words.setdefault(w, english_word)
    for name, english_word in (
            ("YESTERDAY_WORDS", "yesterday"), ("MORNING_WORDS", "morning"), ("AFTERNOON_WORDS", "afternoon"),
            ("EVENING_WORDS", "evening"), ("WHOLE_DAY_WORDS", "whole day"), ("RANGE_FROM_WORDS", "to"),
            ("RANGE_UNTIL_WORDS", "until"), ("AND_WORDS", "and"), ("BHAIYO_WORDS", "bhaiyo"), ("BHENO_WORDS", "bheno"),
            ("SKIP_WORDS", "skip"), ("MENU_WORDS", "menu"), ("HELP_WORDS", "help"), ("CANCEL_WORDS", "cancel"),
            ("GREETING_WORDS", "jai swaminarayan"), ("THANKS_WORDS", "thanks"), ("SICK_WORDS", "sick"),
            ("FEVER_WORDS", "fever"), ("UNWELL_WORDS", "unwell"), ("HOSPITAL_WORDS", "hospital"),
            ("FEELING_BETTER_WORDS", "feeling better"), ("CANT_COME_WORDS", "can't come"), ("LEAVE_WORDS", "leave"),
            ("OUT_OF_TOWN_WORDS", "out of town"), ("INDIA_WORDS", "india"), ("TRIP_WORDS", "trip"),
            ("CAN_COME_WORDS", "can come"), ("CANCEL_LEAVE_WORDS", "cancel")):
        put(plain, name, english_word)
    table = dict(plain)
    table.update(date_words)
    gu_all = [w for w in table if _is_gu(w)]
    gu_dates = [w for w in date_words if _is_gu(w)]
    latin = [w for w in table if not _is_gu(w)]
    endings = [e for e in _words("DATE_WORD_ENDINGS") if _is_gu(e)]
    froms = [w for w in _words("RANGE_FROM_WORDS") if _is_gu(w)]
    untils = [w for w in _words("RANGE_UNTIL_WORDS") if _is_gu(w)]
    ordinals = _words("ORDINAL_ENDINGS")
    near = {fold(w): eng for eng, ws in (getattr(lang_gu, "MONTH_WORDS_NEXT_TO_A_NUMBER", None) or {}).items() for w in ws or []}
    not_gu, gu = f"(?<![{_GU_RANGE}])", f"(?![{_GU_RANGE}])"
    c = _input_cache
    c["table"], c["froms"], c["untils"], c["near"] = table, set(froms), set(untils), near
    # a day or month word, with an ending: સોમવારથી, ડિસેમ્બરના, કાલે, શનિવાર સુધી
    suffix = _alt(froms + untils + endings)
    c["dated"] = re.compile(f"{not_gu}(?P<w>{_alt(gu_dates)})(?P<s>{suffix})?{gu}") if gu_dates and suffix else None
    c["gu"] = re.compile(f"{not_gu}(?:{_alt(gu_all)}){gu}") if gu_all else None
    # phrases that contain a day word and mean something else go first ("ગઈ કાલે" is yesterday, not tomorrow)
    first = [w for w in plain if _is_gu(w) and any(d in w for d in gu_dates)]
    c["first"] = re.compile(f"{not_gu}(?:{_alt(first)}){gu}") if first else None
    c["latin"] = re.compile(f"(?<![A-Za-z])(?:{_alt(latin)})(?![A-Za-z])", re.IGNORECASE) if latin else None
    c["ordinal"] = re.compile(f"(?<=[0-9])\\s*(?:{_alt(ordinals)})(?![{_GU_RANGE}A-Za-z])", re.IGNORECASE) if ordinals else None
    # 30થી 31 = "30 to 31";  4થી (nothing numeric after it) = "the 4th"
    c["num_from"] = re.compile(f"(?<=[0-9])(?:{_alt(froms)})(?P<more>\\s*[0-9])?{gu}") if froms else None
    c["near_re"] = (re.compile(f"(?:(?<=[0-9])\\s*(?P<a>{_alt(near)}){gu}|{not_gu}(?P<b>{_alt(near)})(?=\\s*[0-9]))")
                    if near else None)
    return c


def gu_digits(text) -> str:
    """Gujarati digits ૦-૯ as 0-9 (everything else untouched)."""
    return str(text or "").translate(_GU_DIGITS)


def to_latin(text) -> str:
    """Typed text ready for the English parsers: Gujarati digits become 0-9
    and the words of lang_gu.py (Gujarati script, or Gujarati in English
    letters) become their English meaning. Used only where text is PARSED.
    Text with none of those comes back unchanged. Yes / No words are NOT
    turned into English here (see yes_no: whole message only)."""
    raw = str(text or "")
    rules = _input_rules()
    s = raw
    if _GU_CHAR_RE.search(raw):
        s = fold(raw)
        table = rules["table"]
        if rules["ordinal"] is not None:
            s = rules["ordinal"].sub(" ", s)                                         # 30મી -> 30
        if rules["num_from"] is not None:
            s = rules["num_from"].sub(lambda m: " to" + m.group("more") if m.group("more") else " ", s)
        if rules["near_re"] is not None:
            s = rules["near_re"].sub(lambda m: " " + rules["near"][m.group("a") or m.group("b")] + " ", s)   # 5 મે

        def dated(m):
            ending = " ".join((m.group("s") or "").split())
            tail = " to " if ending in rules["froms"] else " until " if ending in rules["untils"] else " "
            return " " + table[" ".join(m.group("w").split())] + tail
        if rules["first"] is not None:
            s = rules["first"].sub(lambda m: " " + table[" ".join(m.group(0).split())] + " ", s)
        if rules["dated"] is not None:
            s = rules["dated"].sub(dated, s)
        if rules["gu"] is not None:
            s = rules["gu"].sub(lambda m: " " + table[" ".join(m.group(0).split())] + " ", s)
    elif rules["ordinal"] is not None and any(ch.isdigit() for ch in raw):
        s = rules["ordinal"].sub(" ", s)                                             # 30 tarikhe
    if rules["latin"] is not None and rules["latin"].search(s):
        table = rules["table"]
        s = rules["latin"].sub(lambda m: " " + table[" ".join(m.group(0).lower().split())] + " ", s)
    return s


def yes_no(text) -> "str | None":
    """'yes' / 'no' when the WHOLE message is one of lang_gu's YES_WORDS /
    NO_WORDS (Gujarati script or English letters; punctuation, 🙏 and 👍
    aside), else None. A Yes-word inside a sentence is never a Yes."""
    if not _yn_cache:
        _yn_cache.update(yes={w.lower() for w in _words("YES_WORDS")}, no={w.lower() for w in _words("NO_WORDS")})
    s = " ".join(_PUNCT_RE.sub(" ", fold(text)).lower().split())
    if not s or len(s) > 40:
        return None
    sets = _yn_cache
    return "no" if s in sets["no"] else "yes" if s in sets["yes"] else None


def typed_lang(text) -> "str | None":
    """'en' / 'gu' when the whole message asks for that language ('English',
    'ગુજરાતી', '/gujarati', the 🌐 key of the sign-up keyboard ...), 'ask'
    for /language, else None."""
    t = " ".join(fold(text).replace("🌐", " ").split()).casefold()
    if not t or len(t) > 40:
        return None
    if t.startswith("/"):
        if len(t.split()) != 1:
            return None
        return {"/language": "ask", "/lang": "ask", "/gujarati": "gu", "/english": "en"}.get(t.split("@")[0])
    t = t.strip(" .!")
    if t in {w.casefold() for w in _words("LANGUAGE_GUJARATI_WORDS")} | {"gujarati", fold("ગુજરાતી")}:
        return "gu"
    if t in {w.casefold() for w in _words("LANGUAGE_ENGLISH_WORDS")} | {"english", fold("અંગ્રેજી")}:
        return "en"
    return None
