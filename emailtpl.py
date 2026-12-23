"""Confirmation email renderer for the VS Absence bot. Standard library only.

    render_confirmation(first_name=..., kind=..., status=..., summary=...)
        -> {"subject": str, "text": str, "html": str}
"""
import re
import textwrap
from html import escape

__all__ = ["render_confirmation", "SUBJECT_MAX"]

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


def _wrap(s):
    return textwrap.fill(s, width=72, break_long_words=False, break_on_hyphens=False)


def render_confirmation(*, first_name, kind, status, summary, swap=None,
                        approved_by=None, env_label=""):
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}, got {status!r}")
    first_name = _clean(first_name)
    summary = _clean(summary)
    env_label = _clean(env_label)
    swap = _clean(swap) if kind == "absence" else ""
    approved_by = _clean(approved_by) if swap else ""

    headline, body = _wording(kind, status, summary)
    greeting = f"Jai Swaminarayan {first_name}," if first_name else "Jai Swaminarayan,"
    extra = []
    if swap:
        extra.append(f"Shift you asked for instead: {swap}. A coordinator will add you to it.")
        if approved_by:
            extra.append(f"Approved by {approved_by}.")
    rows = [("What", _KIND_LABEL[kind]), ("When", summary)]
    if swap:
        rows.append(("Instead", swap))
    rows.append(("Status", _STATUS_LABEL[status]))

    # ---------- plain text ----------
    t = []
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
         f'line-height:27px;color:{C_TEXT};">')
    banner = ""
    if env_label:
        banner = (
            f'<tr><td align="center" bgcolor="{C_TEXT}" style="background-color:{C_TEXT};'
            f'padding:6px 12px;font-family:{FONT};font-size:13px;line-height:18px;'
            f'font-weight:bold;letter-spacing:1px;color:{C_CARD};">'
            f'TEST &middot; {e(env_label)}</td></tr>\n')
    extra_html = "".join(f"{p}{e(x)}</p>\n" for x in extra)
    box_rows = ""
    for i, (label, value) in enumerate(rows):
        top = "" if i == 0 else f"border-top:1px solid {C_BOX_BORDER};"
        box_rows += (
            f'<tr>'
            f'<td width="92" valign="top" style="{top}padding:12px 8px 12px 18px;'
            f'font-family:{FONT};font-size:17px;line-height:24px;color:{C_MUTED};">{e(label)}</td>'
            f'<td valign="top" style="{top}padding:12px 18px 12px 8px;font-family:{FONT};'
            f'font-size:18px;line-height:24px;font-weight:bold;color:{C_TEXT};">{e(value)}</td>'
            f'</tr>\n')
    foot = (f'font-family:{FONT};font-size:17px;line-height:25px;color:{C_MUTED};')

    html = f"""<!DOCTYPE html>
<html lang="en">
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
<h1 style="margin:0 0 16px 0;font-family:{FONT};font-size:24px;line-height:31px;font-weight:bold;color:{C_TEXT};">{e(headline)}</h1>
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
    return {"subject": _subject(headline, summary, env_label), "text": text, "html": html}
