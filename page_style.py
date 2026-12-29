"""The look of pages shown before anyone has signed in.

They stand alone: a visitor cannot load the console's files yet, and these pages allow no scripts,
so they carry the default theme of theme.css themselves.
"""
from html import escape

MARK = """<svg viewBox="0 0 512 512" width="40" height="40" aria-hidden="true"><rect width="512" height="512" rx="112" fill="#182C4A"/>
<path d="M291 72a98 98 0 1 0 90 136 84 84 0 1 1-90-136z" fill="#F2B24C"/><g fill="none" stroke-width="30">
<path d="M112 372c62 0 62-76 126-76s76 72 160 72" stroke="#6FD3F5"/><path d="M112 372c70 0 80 54 146 54s70-58 140-58" stroke="#9DB2CC"/></g>
<circle cx="114" cy="372" r="38" fill="#E6EEF8"/><circle cx="398" cy="368" r="38" fill="#F2B24C"/></svg>"""

ROLES = """:root{color-scheme:dark;--bg:#0B111C;--panel:#131C2C;--chip:#1A2539;--text:#F1F5FB;--muted:#B0BFD5;
--accent:#7CCBF0;--accent-ink:#07131F;--link:#7CCBF0;--good:#8FE3B0;--bad:#FF9E8A;--line:#2B313C;--line2:#494F59;
--sans:"IBM Plex Sans","Segoe UI",system-ui,sans-serif}"""

CARD = ROLES + """
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;color:var(--text);
background:radial-gradient(ellipse 80% 50% at 50% -10%,#1A2A45,transparent),var(--bg);font:15px/1.5 var(--sans)}
main{width:min(100%,400px);padding:30px;border:1px solid var(--line);border-radius:13px;background:var(--panel)}
.brand{display:flex;align-items:center;gap:12px;margin-bottom:24px;font-size:22px;font-weight:600;letter-spacing:-.04em}
h1{margin:0 0 18px;font-size:24px;line-height:1.2;letter-spacing:-.03em}label{display:block;margin:14px 0;color:var(--muted);font-weight:500;font-size:14px}
input,button{display:block;width:100%;margin-top:6px;padding:10px 12px;border:1px solid var(--line2);border-radius:7px;background:var(--bg);color:var(--text);font:16px var(--sans)}
button{margin-top:22px;background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:600;cursor:pointer}
a{color:var(--link)}p{margin:16px 0 0}[role=alert]{margin:0 0 16px;color:var(--bad)}code{overflow-wrap:anywhere}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}"""


def card(title, body):
    """A small page around ready-made markup; the title is plain text."""
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · Noctiflux</title>
<link rel="icon" type="image/png" href="/icons/icon-32.png"><link rel="apple-touch-icon" href="/icons/apple-180.png"><link rel="manifest" href="/noctiflux.webmanifest"><meta name="theme-color" content="#0B111C">
<style>{CARD}</style><main><div class="brand">{MARK}<span>Noctiflux</span></div><h1>{escape(title)}</h1>{body}</main></html>"""
