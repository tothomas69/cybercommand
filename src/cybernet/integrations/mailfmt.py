"""Turn Scribe's plain Markdown into a small, safe HTML email.

Deliberately tiny instead of a Markdown library: reports only use headings,
bullets, numbered lists, bold, italics, inline code and code blocks. Everything
is HTML-escaped *first*, so text that arrived from logs, PR titles or other
untrusted sources can never add tags, links, images or scripts to the email.
"""

import html
import re

STYLE = (
	"font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:14px;"
	"line-height:1.45;color:#1b1f24;max-width:760px"
)
CODE_STYLE = (
	"background:#f3f4f6;border-radius:4px;padding:1px 4px;font-family:Menlo,Consolas,monospace"
)
PRE_STYLE = (
	"background:#f3f4f6;border-radius:6px;padding:10px;font-family:Menlo,Consolas,monospace;"
	"font-size:12px;white-space:pre-wrap"
)

BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
NUMBER_RE = re.compile(r"^\s*\d+[.)]\s+(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def _inline(text: str) -> str:
	"""Escape, then apply `code`, **bold** and *italic*. Code spans are protected from the rest."""
	spans: list[str] = []

	def keep(m: re.Match) -> str:
		spans.append(f'<code style="{CODE_STYLE}">{m.group(1)}</code>')
		return f"\x00{len(spans) - 1}\x00"

	out = html.escape(text, quote=True)
	out = re.sub(r"`([^`]+)`", keep, out)
	out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
	out = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])", r"<em>\1</em>", out)
	return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], out)


def render(markdown: str, title: str = "") -> str:
	lines = markdown.replace("\r\n", "\n").split("\n")
	out: list[str] = []
	para: list[str] = []
	list_tag: str | None = None  # "ul" or "ol" while inside a list
	i = 0

	def flush_para() -> None:
		if para:
			out.append("<p>" + "<br>".join(_inline(p) for p in para) + "</p>")
			para.clear()

	def close_list() -> None:
		nonlocal list_tag
		if list_tag:
			out.append(f"</{list_tag}>")
			list_tag = None

	while i < len(lines):
		line = lines[i]
		if line.strip().startswith("```"):  # fenced code block: copied verbatim, escaped
			flush_para()
			close_list()
			block = []
			i += 1
			while i < len(lines) and not lines[i].strip().startswith("```"):
				block.append(lines[i])
				i += 1
			out.append(f'<pre style="{PRE_STYLE}">{html.escape(chr(10).join(block))}</pre>')
			i += 1
			continue
		if not line.strip():
			flush_para()
			close_list()
		elif m := HEADING_RE.match(line):
			flush_para()
			close_list()
			level = min(len(m.group(1)) + 1, 6)  # the email title is the only <h1>
			out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
		elif (m := BULLET_RE.match(line)) or (m2 := NUMBER_RE.match(line)):
			flush_para()
			tag = "ul" if m else "ol"
			if list_tag != tag:
				close_list()
				out.append(f"<{tag}>")
				list_tag = tag
			out.append(f"<li>{_inline((m or m2).group(1))}</li>")
		else:
			close_list()
			para.append(line.strip())
		i += 1
	flush_para()
	close_list()
	head = f'<h1 style="font-size:20px">{html.escape(title)}</h1>' if title else ""
	return f'<div style="{STYLE}">{head}{"".join(out)}</div>'


LINK_STYLE = "color:#0b5cad;text-decoration:none;font-weight:600"


def links(pairs: list[tuple[str, str]]) -> str:
	"""A "Links" footer. Only code passes these, from configured URLs (see links.py),
	so the no-links rule for report text still holds."""
	pairs = [(label, url) for label, url in pairs if url.startswith(("http://", "https://"))]
	if not pairs:
		return ""
	items = " · ".join(
		f'<a href="{html.escape(url, quote=True)}" style="{LINK_STYLE}">{html.escape(label)}</a>'
		for label, url in pairs
	)
	return f'<p style="margin-top:18px;border-top:1px solid #e5e7eb;padding-top:10px">{items}</p>'
