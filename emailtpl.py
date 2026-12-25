"""Confirmation email renderer for the VS Absence bot. Standard library only.

    render_confirmation(first_name=..., kind=..., status=..., summary=...)
        -> {"subject": str, "text": str, "html": str}

lang="gu" gives the same three parts in Gujarati. The caller passes `summary`
and `swap` already worded in Gujarati; they are inserted as they are. Any
other `lang` gives English.
"""
import re
import textwrap
from html import escape

__all__ = ["render_confirmation", "SUBJECT_MAX", "SUBJECT_MAX_GU", "LANGS"]

SUBJECT_MAX = 78
KINDS = ("absence", "back_in")
STATUSES = ("Applied", "NeedsReview", "Pending")

_STATUS_LABEL = {"Applied": "Done", "NeedsReview": "Being checked", "Pending": "Saved for later"}
_KIND_LABEL = {"absence": "Absence", "back_in": "Coming in"}

FOOT_CHANGE = ("Plans changed? Open the VS Absence bot in Telegram and tap the "
               "button under your last message.")
FOOT_AUTO = "This is an automatic message. Please don't reply to this email."
FOOT_ORG = "Akshardham Visitor Services"

# Colours: off-white / near-black rather than pure white / black, and every
# cell sets both background and text colour, so a client that inverts colours
# (Gmail app, Outlook dark mode) inverts them together and keeps contrast.
C_PAGE = "#F4EFE8"
C_CARD = "#FFFDF9"
C_TEXT = "#22201D"
C_MUTED = "#55504A"
C_ACCENT = "#D9661F"
C_BOX = "#FBF1E6"
C_BOX_BORDER = "#E9C9A8"
FONT = "Arial, Helvetica, sans-serif"

# ---------------------------------------------------------------- Gujarati
# Terms follow qa/gu/glossary.md (રજા, કો-ઓર્ડિનેટર, શિફ્ટ, શેડ્યૂલ, હજી ...).
# A date, shift or name is never followed by a case ending: the sentence is
# finished first and the value comes after a colon.
LANGS = ("en", "gu")
SUBJECT_MAX_GU = 60
# Shruti = Windows XP-7 and Outlook, Nirmala UI = Windows 8+, Noto Sans
# Gujarati = Android, Gujarati Sangam MN = iOS / macOS.
FONT_GU = "'Noto Sans Gujarati','Shruti','Nirmala UI','Gujarati Sangam MN',sans-serif"

_STATUS_LABEL_GU = {"Applied": "થઈ ગયું",
                    "NeedsReview": "કો-ઓર્ડિનેટર જોઈ રહ્યા છે",
                    "Pending": "શેડ્યૂલ બને ત્યાં સુધી સાચવ્યું છે"}
_KIND_LABEL_GU = {"absence": "રજા", "back_in": "આવવાની જાણ"}
NOTHING_TO_DO_GU = "તમારે હવે કશું કરવાનું નથી."
FOOT_CHANGE_GU = ("આમાં ફેરફાર કરવો છે? Telegram માં જ્યાં રજાની જાણ કરી હતી ત્યાં જાઓ "
                  "અને છેલ્લા મેસેજ નીચેનું બટન દબાવો.")
FOOT_AUTO_GU = "આ મેસેજ આપોઆપ મોકલાયો છે. એનો જવાબ આપશો નહીં."
FOOT_ORG_GU = "અક્ષરધામ વિઝિટર સર્વિસીસ"

# Everything that differs between the two languages besides the sentences.
# Line heights for Gujarati are at least 1.6 x the font size so that matras
# above and below the line (ી ૂ ૃ ં) are not cut; no letter-spacing, which
# breaks conjuncts in some mail clients.
_LOOK = {
    "en": {"html_lang": "en", "font": FONT, "lh_p": 27, "lh_h1": 31, "lh_cell": 24, "lh_foot": 25,
           "lh_banner": 18, "ls_banner": "1px", "test": "TEST",
           "rows": ("What", "When", "Instead", "Status"),
           "foot": (FOOT_CHANGE, FOOT_AUTO, FOOT_ORG)},
    "gu": {"html_lang": "gu", "font": FONT_GU, "lh_p": 30, "lh_h1": 39, "lh_cell": 29, "lh_foot": 28,
           "lh_banner": 21, "ls_banner": "0", "test": "ટેસ્ટ",
           "rows": ("વિગત", "તારીખ", "એને બદલે", "સ્થિતિ"),
           "foot": (FOOT_CHANGE_GU, FOOT_AUTO_GU, FOOT_ORG_GU)},
}


def _clean(value):
    """Collapse whitespace (also blocks header injection via newlines)."""
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()


def _wording(kind, status, summary):
    if kind == "absence":
        if status == "Applied":
            return ("You're marked off",
                    f"You're marked off for {summary}. Thank you for letting us know.")
        if status == "NeedsReview":
            return ("We got your request",
                    f"We got your request for {summary}. A coordinator needs to check it. "
                    "You don't need to do anything.")
        return ("Saved",
                f"Your request for {summary} is saved. The schedule for those dates isn't "
                "loaded yet, so you'll be marked off automatically when it is.")
    if status == "Applied":
        return ("You're back on the schedule",
                f"You're back on the schedule for {summary}. See you then!")
    return ("We got your request",
            f"We got your request to come in on {summary}. A coordinator will confirm.")


def _subject(headline, summary, env_label):
    prefix = f"[{env_label}] " if env_label else ""
    head = f"{prefix}{headline}: "
    summ = re.sub(r"\s*·\s*", " - ", summary)
    room = SUBJECT_MAX - len(head)
    if len(summ) > room:
        summ = summ[:max(room - 1, 0)].rstrip(" -,") + "…"
    return (head + summ)[:SUBJECT_MAX]


def _wording_gu(kind, status, summary):
    if kind == "absence":
        if status == "Applied":
            return ("રજા નોંધાઈ ગઈ",
                    f"તમારી રજા નોંધાઈ ગઈ: {summary}. જાણ કરવા બદલ આભાર. {NOTHING_TO_DO_GU}")
        if status == "NeedsReview":
            return ("રજાની જાણ મળી ગઈ",
                    f"તમારી રજાની જાણ મળી ગઈ: {summary}. કો-ઓર્ડિનેટર તે જોઈ લેશે. "
                    f"{NOTHING_TO_DO_GU}")
        return ("રજાની જાણ સાચવી લીધી છે",
                f"તમારી રજાની જાણ સાચવી લીધી છે: {summary}. એ તારીખોનું શેડ્યૂલ હજી બન્યું નથી. "
                f"શેડ્યૂલ બનશે ત્યારે તમારી રજા આપોઆપ નોંધાઈ જશે. {NOTHING_TO_DO_GU}")
    if status == "Applied":
        return ("તમે ફરી શેડ્યૂલમાં છો",
                f"તમે ફરી શેડ્યૂલમાં છો: {summary}. ત્યારે મળીશું!")
    return ("આવવાની જાણ મળી ગઈ",
            f"જાણ મળી ગઈ કે તમે આવશો: {summary}. કો-ઓર્ડિનેટર તે જોઈને પાકું કરશે. "
            f"{NOTHING_TO_DO_GU}")


def _subject_gu(headline, summary, env_label):
    """Key fact first, at most SUBJECT_MAX_GU characters. A summary that does
    not fit is cut at a space, never inside a word or before a matra."""
    prefix = f"[{env_label}] " if env_label else ""
    head = f"{prefix}{headline}"
    summ = re.sub(r"\s*·\s*", " - ", summary)
    full = f"{head}: {summ}" if summ else head
    if len(full) <= SUBJECT_MAX_GU:
        return full
    room = SUBJECT_MAX_GU - len(head) - 3          # ": " and "…"
    cut = summ[:max(room, 0) + 1]
    cut = cut[:cut.rfind(" ")] if " " in cut else ""
    cut = cut.rstrip(" -,")
    if not cut:
        return head[:SUBJECT_MAX_GU]
    return f"{head}: {cut}…"


def _wrap(s):
    return textwrap.fill(s, width=72, break_long_words=False, break_on_hyphens=False)


def render_confirmation(*, first_name, kind, status, summary, swap=None,
                        approved_by=None, env_label="", lang="en"):
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}, got {status!r}")
    first_name = _clean(first_name)
    summary = _clean(summary)
    env_label = _clean(env_label)
    swap = _clean(swap) if kind == "absence" else ""
    approved_by = _clean(approved_by) if swap else ""
    gu = isinstance(lang, str) and lang.strip().lower() == "gu"
    look = _LOOK["gu" if gu else "en"]
    FONT = look["font"]  # noqa: N806 -- shadows the module constant on purpose
    r_what, r_when, r_instead, r_status = look["rows"]
    FOOT_CHANGE, FOOT_AUTO, FOOT_ORG = look["foot"]  # noqa: N806

    extra = []
    if gu:
        headline, body = _wording_gu(kind, status, summary)
        greeting = f"જય સ્વામિનારાયણ {first_name}," if first_name else "જય સ્વામિનારાયણ,"
        if swap:
            extra.append(f"એને બદલે તમે માગેલી શિફ્ટ: {swap}. "
                         "કો-ઓર્ડિનેટર તમારી નવી શિફ્ટ પાકી કરશે.")
            if approved_by:
                extra.append(f"{approved_by} તરફથી મંજૂરી મળી.")
        kind_label, status_label = _KIND_LABEL_GU[kind], _STATUS_LABEL_GU[status]
    else:
        headline, body = _wording(kind, status, summary)
        greeting = f"Jai Swaminarayan {first_name}," if first_name else "Jai Swaminarayan,"
        if swap:
            extra.append(f"Shift you asked for instead: {swap}. A coordinator will add you to it.")
            if approved_by:
                extra.append(f"Approved by {approved_by}.")
        kind_label, status_label = _KIND_LABEL[kind], _STATUS_LABEL[status]
    rows = [(r_what, kind_label), (r_when, summary)]
    if swap:
        rows.append((r_instead, swap))
    rows.append((r_status, status_label))

    # ---------- plain text ----------
    t = []
    if gu:
        # Not wrapped at 72 and not padded into columns: Gujarati letters with
        # matras are several code points wide, so both would look ragged.
        if env_label:
            t += [f"*** {look['test']} ({env_label}) ***", ""]
        t += [greeting, "", headline, "", body, ""]
        for line in extra:
            t += [line, ""]
        t.append("-" * 40)
        for label, value in rows:
            t.append(f"{label}: {value}")
        t.append("-" * 40)
        t += ["", FOOT_CHANGE, "", FOOT_AUTO, "", FOOT_ORG, ""]
    else:
        if env_label:
            t += [f"*** TEST ({env_label}) ***", ""]
        t += [greeting, "", headline.upper(), "", _wrap(body), ""]
        for line in extra:
            t += [_wrap(line), ""]
        t.append("-" * 40)
        for label, value in rows:
            t.append(textwrap.fill(value, width=72, initial_indent=f"{label + ':':<9}",
                                   subsequent_indent=" " * 9, break_long_words=False,
                                   break_on_hyphens=False))
        t.append("-" * 40)
        t += ["", _wrap(FOOT_CHANGE), "", _wrap(FOOT_AUTO), "", FOOT_ORG, ""]
    text = "\n".join(t)

    # ---------- html ----------
    e = escape  # escapes & < > " '
    p = (f'<p style="margin:0 0 18px 0;font-family:{FONT};font-size:18px;'
         f'line-height:{look["lh_p"]}px;color:{C_TEXT};">')
    banner = ""
    if env_label:
        banner = (
            f'<tr><td align="center" bgcolor="{C_TEXT}" style="background-color:{C_TEXT};'
            f'padding:6px 12px;font-family:{FONT};font-size:13px;line-height:{look["lh_banner"]}px;'
            f'font-weight:bold;letter-spacing:{look["ls_banner"]};color:{C_CARD};">'
            f'{e(look["test"])} &middot; {e(env_label)}</td></tr>\n')
    extra_html = "".join(f"{p}{e(x)}</p>\n" for x in extra)
    box_rows = ""
    for i, (label, value) in enumerate(rows):
        top = "" if i == 0 else f"border-top:1px solid {C_BOX_BORDER};"
        box_rows += (
            f'<tr>'
            f'<td width="92" valign="top" style="{top}padding:12px 8px 12px 18px;'
            f'font-family:{FONT};font-size:17px;line-height:{look["lh_cell"]}px;color:{C_MUTED};">{e(label)}</td>'
            f'<td valign="top" style="{top}padding:12px 18px 12px 8px;font-family:{FONT};'
            f'font-size:18px;line-height:{look["lh_cell"]}px;font-weight:bold;color:{C_TEXT};">{e(value)}</td>'
            f'</tr>\n')
    foot = (f'font-family:{FONT};font-size:17px;line-height:{look["lh_foot"]}px;color:{C_MUTED};')

    html = f"""<!DOCTYPE html>
<html lang="{look['html_lang']}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<meta name="x-apple-disable-message-reformatting">
<meta name="format-detection" content="telephone=no, date=no, address=no">
<title>{e(headline)}</title>
</head>
<body style="margin:0;padding:0;background-color:{C_PAGE};-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%;">
<div style="display:none;max-height:0;max-width:0;overflow:hidden;opacity:0;mso-hide:all;font-size:1px;line-height:1px;color:{C_PAGE};">{e(body)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{C_PAGE}" style="background-color:{C_PAGE};">
<tr><td align="center" style="padding:16px 8px;">
<!--[if mso]><table role="presentation" width="560" align="center" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{C_CARD}" style="width:100%;max-width:560px;background-color:{C_CARD};">
{banner}<tr><td height="6" bgcolor="{C_ACCENT}" style="height:6px;font-size:0;line-height:0;background-color:{C_ACCENT};">&nbsp;</td></tr>
<tr><td bgcolor="{C_CARD}" style="padding:26px 22px 8px 22px;background-color:{C_CARD};">
{p}{e(greeting)}</p>
<h1 style="margin:0 0 16px 0;font-family:{FONT};font-size:24px;line-height:{look['lh_h1']}px;font-weight:bold;color:{C_TEXT};">{e(headline)}</h1>
{p}{e(body)}</p>
{extra_html}</td></tr>
<tr><td bgcolor="{C_CARD}" style="padding:0 22px 24px 22px;background-color:{C_CARD};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{C_BOX}" style="background-color:{C_BOX};border:1px solid {C_BOX_BORDER};border-left:4px solid {C_ACCENT};">
{box_rows}</table>
</td></tr>
<tr><td bgcolor="{C_CARD}" style="padding:20px 22px 24px 22px;background-color:{C_CARD};border-top:1px solid {C_BOX_BORDER};">
<p style="margin:0 0 14px 0;{foot}">{e(FOOT_CHANGE)}</p>
<p style="margin:0 0 14px 0;{foot}">{e(FOOT_AUTO)}</p>
<p style="margin:0;{foot}font-weight:bold;">{e(FOOT_ORG)}</p>
</td></tr>
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr>
</table>
</body>
</html>
"""
    subject = (_subject_gu if gu else _subject)(headline, summary, env_label)
    return {"subject": subject, "text": text, "html": html}
