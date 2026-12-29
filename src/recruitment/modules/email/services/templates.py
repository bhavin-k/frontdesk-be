import re
from html import escape
from urllib.parse import urlsplit


def candidate_subject(subject: str) -> str:
    """Remove the old screening tag without changing unrelated bracketed job titles."""
    if "screening invitation for " in subject.casefold():
        return re.sub(r" +\[[0-9a-fA-F]{8}\] *\Z", "", subject)
    return subject


def frontdesk_email(subject: str, body: str) -> str:
    blocks = []
    for paragraph in body.strip().split("\n\n"):
        link = paragraph.strip()
        try:
            address = urlsplit(link) if link.startswith(("https://", "http://")) else None
            valid_link = bool(address and address.hostname and not any(c.isspace() for c in link))
        except ValueError:
            valid_link = False
        if valid_link:
            label = "Choose your screening time" if "/screening-booking/" in link else "Open link"
            blocks.append(
                f'<p style="margin:24px 0"><a href="{escape(link, quote=True)}" '
                'style="display:inline-block;background:#171717;color:#fff;text-decoration:none;'
                f'padding:13px 20px;border-radius:8px;font-weight:600">{label}</a></p>'
            )
        else:
            blocks.append(
                '<p style="margin:0 0 16px;line-height:1.65;color:#343434">'
                + escape(paragraph).replace("\n", "<br>")
                + "</p>"
            )
    return (
        '<!doctype html><html lang="en"><body style="margin:0;background:#f4f4f5;'
        'font-family:Arial,sans-serif;color:#171717">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        '<tr><td align="center" style="padding:32px 12px">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:600px;background:white;border:1px solid #e4e4e7;'
        'border-radius:16px"><tr><td style="padding:28px 32px;border-bottom:1px solid #eee">'
        '<span style="display:inline-block;background:#171717;color:#fff;border-radius:9px;'
        'padding:7px 11px;font-size:22px;font-weight:bold">F</span> '
        '<span style="font-size:20px;font-weight:700;margin-left:8px">Frontdesk</span>'
        '</td></tr><tr><td style="padding:32px">'
        f'<h1 style="font-size:23px;line-height:1.4;margin:0 0 22px">{escape(subject)}</h1>'
        + "".join(blocks)
        + '</td></tr><tr><td style="background:#fafafa;border-top:1px solid #eee;padding:20px 32px;'
        'font-size:12px;line-height:1.6;color:#71717a">'
        "Sent by the recruiting team using Frontdesk. You can reply to this email. "
        "</td></tr></table></td></tr></table></body></html>"
    )
