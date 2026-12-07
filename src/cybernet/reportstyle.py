"""Icons and status colors for the report email, applied as one last pass.

Every section (one heading plus what follows it, up to the next heading) gets:

- an emoji icon in front of its heading, picked by the heading's text, and
- a colored bar down its left edge saying how it's doing:
  green = all clear, amber = something is waiting, red = something is wrong,
  blue = just information.

It runs on the finished HTML so it covers our own sections (<h2>) and Scribe's
(## headings, which mailfmt.render makes <h3>) alike, without each builder knowing
about it. The summary and the weather bullet sit above the first heading, so they
stay plain. Nothing here adds links or text from outside: icons and colors come
from the fixed tables below, and the HTML it splits was already escaped upstream.

Outlook desktop renders with Word, which ignores most CSS on <div>; a one-cell
table with border-left is the reliable way to draw the bar there. The colors are
mid-tone so they still read when Outlook's dark mode recolors the email.
"""

import re

GREEN = "#1a7f37"
AMBER = "#bf8700"
RED = "#cf222e"
BLUE = "#0b5cad"

# heading text (lowercase, without its count) starts with -> icon
ICONS: list[tuple[str, str]] = [
	("needs your action", "📋"),
	("appointments", "📅"),
	("maintenance", "🔧"),
	("headlines", "📰"),
	("my teams", "🏈"),
	("overnight", "🌙"),
	("kill switch", "💰"),
	("homelab health", "🖥️"),
	("downloads", "📥"),
	("incidents", "🚨"),
	("actions taken", "⚙️"),
	("merges", "🔀"),
]

# A section starts at one of our <h2 style=...> headings or at one of Scribe's ##
# headings (a bare <h3>, from mailfmt.render). Styled <h3> sub-headings inside a section
# (the overnight NVR health check) and Scribe's deeper ### levels stay inside it.
HEADING_RE = re.compile(r"<h(2)([^>]*)>(.*?)</h2>|<h(3)()>(.*?)</h3>", re.S)
# Same look as reportsections.H2, minus the top margin (the table spaces sections).
SECTION_H = ' style="font-size:17px;margin:2px 0 6px"'
TAG_RE = re.compile(r"<[^>]+>")
# Marks our own builders put on a problem line (spend, overnight checks, calendar).
MARKS = ("⚠️", "❌", "✗")
# Something visibly wrong in Scribe's free text: a mark or a failing word.
ALERT_RE = re.compile(r"⚠️|❌|✗|\b(fail(ed|ing)?|down|degraded|stopped|tripped)\b", re.I)


def _text(fragment: str) -> str:
	return TAG_RE.sub("", fragment).strip().lower()


def icon_for(heading: str) -> str:
	t = _text(heading)
	for prefix, icon in ICONS:
		if t.startswith(prefix):
			return icon
	return ""


def status_color(heading: str, block: str) -> str:
	"""Bar color for one section, from its heading and its rendered body."""
	h, body = _text(heading), _text(block)
	if h.startswith("needs your action"):
		return GREEN if "nothing is waiting" in body else AMBER
	if h.startswith("homelab health"):
		return GREEN if "all checks passed" in body else RED
	if h.startswith("downloads"):
		return GREEN if "no download problems" in body else AMBER
	if h.startswith("kill switch"):
		# Marks only: the healthy line itself says "not tripped".
		return RED if any(k in block for k in MARKS) else GREEN
	if h.startswith(("appointments", "overnight")):
		return AMBER if any(k in block for k in MARKS) or "not set up" in body else BLUE
	if h.startswith("maintenance"):
		return AMBER
	if h.startswith(("headlines", "my teams")):
		return BLUE
	# Scribe's other sections (incident write-ups and the like): flag visible trouble.
	return AMBER if ALERT_RE.search(block) else BLUE


def _wrap(heading_html: str, block: str, color: str) -> str:
	return (
		'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
		'style="border-collapse:collapse;margin:16px 0 0">'
		f'<tr><td style="border-left:4px solid {color};padding:0 0 2px 12px">'
		f"{heading_html}{block}</td></tr></table>"
	)


def decorate(body: str) -> str:
	"""Add icons and status bars to every section of a rendered report body.

	body is mailfmt.render's <div>…<h1>…</h1>…</div>, with our sections already in.
	"""
	head, sep, rest = body.partition("</h1>")
	if not sep:
		head, rest = "", body
	closing = "</div>" if rest.endswith("</div>") else ""
	rest = rest.removesuffix(closing)

	matches = list(HEADING_RE.finditer(rest))
	if not matches:
		return body
	out = [head + sep + rest[: matches[0].start()]]  # summary and weather: untouched
	for i, m in enumerate(matches):
		end = matches[i + 1].start() if i + 1 < len(matches) else len(rest)
		raw = m.group(3) if m.group(1) else m.group(6)
		block = rest[m.end() : end]
		icon = icon_for(raw)
		inner = f"{icon} {raw}" if icon and not raw.lstrip().startswith(icon) else raw
		# Every section heading, ours or Scribe's, gets the same size.
		heading_html = f"<h2{SECTION_H}>{inner}</h2>"
		out.append(_wrap(heading_html, block, status_color(raw, block)))
	return "".join(out) + closing
