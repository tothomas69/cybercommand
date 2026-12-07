"""Daily-report sections built from our own data, never from the agent's text.

Sections added to Scribe's daily email, next to Overnight activity:

Scribe's summary always leads the email; everything below goes after it, in order:

- Weather: one bullet, no heading, directly beneath the summary.
- Appointments (every family calendar), then Maintenance coming up.
- Action needed: every pending request, each with a link to decide it in
  the console and a direct link to any watched Gitea PR it names.
- Headlines and My teams (after Action needed, each behind its own toggle): the first news
  feed's top titles, and each team's last result and next game from ESPN. Plain
  text only: feed and ESPN links are never put in the email.
- Kill switch and budget (very end): kill switch state, then yesterday's FULL day
  of Claude spend (the report runs at 07:05, so "today" is only a few hours old),
  what drove it, today so far, and month to date.

Same rule as mailfmt/links: every href comes from config plus values we validate here
(request ids, PR numbers on repos we watch), so an agent or a PR title can't put a
link of its choosing into the email.
"""

import asyncio
import html
import logging
import re
from collections import defaultdict
from datetime import datetime

from . import spend
from .core import App
from .integrations.links import request_links

# Same look as the Overnight activity section (overnight/report.py).
H2 = 'style="font-size:17px;margin:22px 0 6px"'
TABLE = 'style="border-collapse:collapse;font-size:13px;margin:4px 0 8px"'
TD = 'style="padding:2px 10px 2px 0;vertical-align:top"'
LINK = 'style="color:#0b5cad;text-decoration:none;font-weight:600"'
MUTED = 'style="color:#667085;font-size:12px"'

# A heading Scribe puts over its opening summary ("## Summary", "## Overview", ...).
SUMMARY_HEADING_RE = re.compile(r">\s*(summary|overview|tl;?dr|at a glance)\s*$", re.I)

# owner/repo#123 — repo part is required here; a bare "#32" can't be linked safely.
FULL_PR_RE = re.compile(r"\b([\w.-]+/[\w.-]+)#(\d+)\b")


def _a(url: str, label: str) -> str:
	return f'<a href="{html.escape(url, quote=True)}" {LINK}>{html.escape(label)}</a>'


# ---------------------------------------------------------------- action needed


def _request_text(req: dict) -> str:
	"""Everything a request says, so we can find the PR refs it mentions."""
	parts = [req.get("title") or ""]
	detail = req.get("detail")
	if isinstance(detail, dict):
		parts.append(str(detail.get("text") or ""))
	elif detail:
		parts.append(str(detail))
	return " ".join(parts)


def pr_links(app: App, req: dict) -> list[tuple[str, str]]:
	"""(label, url) for each watched-repo PR a request names, in order, no duplicates."""
	cfg = app.config.gitea
	base = (cfg.url or "").rstrip("/")
	if not base:
		return []
	found: dict[str, str] = {}
	# The merge action carries the exact PR, so it wins over text matches.
	action = req.get("action")
	params = (action.get("params") or {}) if isinstance(action, dict) else {}
	if params.get("repo") and params.get("number") is not None:
		repo, num = str(params["repo"]), str(params["number"])
		if repo in cfg.repos and num.isdigit():
			found[f"{repo}#{num}"] = f"{base}/{repo}/pulls/{num}"
	for repo, num in FULL_PR_RE.findall(_request_text(req)):
		if repo in cfg.repos:  # only repos we watch, never arbitrary hosts/paths
			found.setdefault(f"{repo}#{num}", f"{base}/{repo}/pulls/{num}")
	return [(f"PR {ref}", url) for ref, url in found.items()]


def requests_url(app: App) -> str:
	base = app.config.general.console_url.rstrip("/")
	return f"{base}/config#requests" if base else ""


def action_needed(app: App, always: bool = True) -> str:
	"""HTML for the pending requests, each with its links. With always=True (daily report)
	an empty section still shows, as a positive 'nothing waiting'; incidents pass False."""
	pending = app.store.requests("pending")
	if not pending:
		if not always:
			return ""
		return f"<h2 {H2}>Needs your action</h2><p>Nothing is waiting for you. ✅</p>"
	console = requests_url(app)
	rows = []
	for req in sorted(pending, key=lambda r: r["id"]):
		links = []
		if console:
			links.append(_a(console, "Decide in console"))
		links += [_a(url, label) for label, url in pr_links(app, req)]
		links += [_a(url, "Open " + label) for label, url in request_links(app, req)]
		rows.append(
			f"<li><b>Request #{int(req['id'])}</b>: {html.escape(req.get('title') or '')}"
			+ (f"<br />{' · '.join(links)}" if links else "")
			+ "</li>"
		)
	return f"<h2 {H2}>Needs your action ({len(pending)})</h2><ul>{''.join(rows)}</ul>"


# ---------------------------------------------------------------- today


def _clock(hhmm: str | None) -> str:
	"""'17:30' -> '5:30 PM'; anything unparsable passes through unchanged."""
	if not hhmm:
		return ""
	try:
		return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")
	except ValueError:
		return hhmm


def _weather_line(app: App) -> str:
	"""One line of today's weather from the weather collector's last good data."""
	row = app.store.source("weather")
	w = (row or {}).get("data")
	if not w:
		return "<li>Weather: not available (set a place in Data sources &gt; Weather)</li>"
	u = w.get("unit", "")
	bits = []
	if w.get("temp") is not None:
		bits.append(f"now {w['temp']}{u}")
	if w.get("high") is not None and w.get("low") is not None:
		bits.append(f"high {w['high']}{u} / low {w['low']}{u}")
	if w.get("rain_chance") is not None:
		bits.append(f"{w['rain_chance']}% chance of rain")
	if w.get("wind") is not None:
		bits.append(f"wind {w['wind']} {w.get('wind_unit', '')}".rstrip())
	place = f" in {html.escape(str(w['place']))}" if w.get("place") else ""
	text = html.escape(str(w.get("text") or ""))
	icon = html.escape(str(w.get("icon") or ""))
	return f"<li>Weather{place}: {icon} {text}, {html.escape(', '.join(bits))}</li>"


def _event_row(e: dict) -> str:
	"""One appointment: colour dot for its calendar, time, subject, place, leave-by."""
	color = e.get("color") or "#667085"
	if not re.fullmatch(r"#[0-9A-Fa-f]{3,8}", color):  # only a real hex colour goes in style
		color = "#667085"
	when = "All day" if e.get("all_day") else _clock(e.get("start"))
	if not e.get("all_day") and e.get("end"):
		when += f"–{_clock(e['end'])}"
	line = f'<span style="color:{color}">●</span> <b>{html.escape(when)}</b> {html.escape(e.get("subject") or "")}'
	if e.get("location"):
		line += f" · {html.escape(e['location'])}"
	if e.get("leave_by"):
		line += f" · <i>leave by {html.escape(_clock(e['leave_by']))}</i>"
	if e.get("calendar"):
		line += f" <span {MUTED}>({html.escape(e['calendar'])})</span>"
	return f"<li>{line}</li>"


def weather_section(app: App) -> str:
	"""Today's weather as a lone bullet, no heading: it sits right under Scribe's summary."""
	return f"<ul>{_weather_line(app)}</ul>"


def today_section(app: App) -> str:
	"""HTML for today's appointments (all family calendars from the cache) and chores
	coming up. Each gets the same <h2 {H2}> heading as Needs your action; the weather
	sits above it, under the summary (weather_section)."""
	from .collectors import calendar  # local import: calendar imports spend, keep it lazy

	day = calendar.local_today(app)
	c = calendar.cached(app)
	if c is None:
		# Heading even with no calendar, so the section never silently disappears.
		out = [f"<h2 {H2}>Appointments</h2>", f"<p {MUTED}>Calendar not set up.</p>"]
		return "".join(out) + _maintenance_ahead(app)
	events = [e for e in c["events"] if calendar.on_day(e, day)]
	if events:
		out = [f"<h2 {H2}>Appointments ({len(events)})</h2>"]
		out.append("<ul>" + "".join(_event_row(e) for e in events) + "</ul>")
	else:
		out = [f"<h2 {H2}>Appointments</h2>", "<p>No appointments today.</p>"]
	if not c["ok"]:  # say so if the list could be stale, rather than look complete
		out.append(f"<p {MUTED}>⚠️ Calendar refresh failing; list may be out of date.</p>")
	out.append(_maintenance_ahead(app))
	return "".join(out)


def _maintenance_ahead(app: App) -> str:
	"""Chores coming due soon (ones already due are requests, in Needs your action)."""
	cfg = app.config.maintenance
	if not cfg.enabled or not cfg.report_days_ahead:
		return ""
	from . import maintenance

	try:
		soon = maintenance.due_soon(app, cfg.report_days_ahead)
	except Exception:  # noqa: BLE001 - never break the report over a reminder
		return ""
	if not soon:
		return ""
	rows = "".join(
		f"<li>{html.escape(r['name'])} <span {MUTED}>({html.escape(r['area'])}, due "
		f"{html.escape(datetime.fromisoformat(r['due']).strftime('%a %b %-d'))})</span></li>"
		for r in soon
	)
	return f"<h2 {H2}>Maintenance coming up</h2><ul>{rows}</ul>"


def after_summary(body: str, section: str) -> str:
	"""Insert a section right after Scribe's opening summary.

	The summary always leads the email. Scribe writes it as the text before its
	first heading (mailfmt.render shifts ## down to <h3>, so any <h2>-<h6> after
	the <h1> title counts). With no heading, the whole body is summary and the
	section goes last.

	Scribe sometimes gives the summary its own heading ("## Summary"). Then the first
	heading IS the summary, so the cut moves to the heading after it; otherwise the
	sections landed above the summary (12-05 report).
	"""
	if not section:
		return body
	head, sep, rest = body.partition("</h1>")
	if not sep:  # no title: treat the whole body as the summary
		head, rest = "", body
	headings = list(re.finditer(r"<h[2-6][\s>][^<]*", rest))
	if headings and SUMMARY_HEADING_RE.search(headings[0].group(0)):
		headings = headings[1:]  # keep the summary's own heading and text on top
	cut = headings[0].start() if headings else -1
	if cut == -1:  # no Scribe sections: put it just inside the closing </div>
		cut = len(rest) - len("</div>") if rest.endswith("</div>") else len(rest)
	return head + sep + rest[:cut] + section + rest[cut:]


# ---------------------------------------------------------------- news and sports

log = logging.getLogger(__name__)
FETCH_TIMEOUT = 15  # seconds: a slow feed or ESPN must never hold up the report


async def news_section(app: App) -> str:
	"""Top headlines from the first news feed, when the toggle is on."""
	cfg = app.config.news
	if not (cfg.enabled and cfg.in_daily_report and cfg.feeds):
		return ""
	from .integrations import news

	head = f"<h2 {H2}>Headlines</h2>"
	try:
		data = await asyncio.wait_for(
			news.headlines(cfg.feeds[0], cfg.report_headlines), FETCH_TIMEOUT
		)
	except Exception as exc:  # noqa: BLE001 - the report goes out regardless
		log.warning("daily report headlines: %s", exc)
		return (
			head
			+ f"<p {MUTED}>Headlines unavailable this morning ({html.escape(type(exc).__name__)}).</p>"
		)
	items = data.get("items") or []
	if not items:
		return head + f"<p {MUTED}>The feed had no headlines.</p>"
	rows = "".join(
		f"<li><b>{html.escape(i['title'])}</b>"
		+ (f"<br /><span {MUTED}>{html.escape(i['summary'])}</span>" if i.get("summary") else "")
		+ "</li>"
		for i in items
	)
	source = f" <span {MUTED}>({html.escape(data['source'])})</span>" if data.get("source") else ""
	return head.replace("</h2>", source + "</h2>") + f"<ul>{rows}</ul>"


def _game_line(label: str, g: dict) -> str:
	if g.get("result"):
		what = f"{g['result']} {g.get('score') or ''}".strip()
	elif g.get("state") == "in":
		what = f"live {g.get('score') or ''} ({g.get('status') or ''})".strip()
	else:
		what = g.get("when") or g.get("status") or ""
	vs = "vs" if g.get("home_or_away") == "home" else "at"
	tail = []
	if g.get("result") and g.get("when"):
		tail.append(g["when"])
	if g.get("tv"):
		tail.append(g["tv"])
	more = f" <span {MUTED}>({html.escape(' · '.join(tail))})</span>" if tail else ""
	return f"{label} {vs} {html.escape(g.get('opponent') or '?')}: {html.escape(what)}{more}"


async def sports_section(app: App) -> str:
	"""Each of my teams: last result, a live game if one's on, and the next game."""
	cfg = app.config.sports
	if not (cfg.enabled and cfg.in_daily_report and cfg.my_teams):
		return ""
	from .integrations import sports

	head = f"<h2 {H2}>My teams</h2>"
	try:
		data = await asyncio.wait_for(
			sports.lookup(
				cfg.my_teams, cfg.leagues, app.config.general.timezone, preferred=cfg.my_teams
			),
			FETCH_TIMEOUT,
		)
	except Exception as exc:  # noqa: BLE001
		log.warning("daily report sports: %s", exc)
		return (
			head
			+ f"<p {MUTED}>Scores unavailable this morning ({html.escape(type(exc).__name__)}).</p>"
		)
	rows = []
	for t in data.get("teams") or []:
		record = f" <span {MUTED}>({html.escape(t['record'])})</span>" if t.get("record") else ""
		games = [
			_game_line(label, g)
			for label, g in (
				("Last", t.get("last_game")),
				("Now", t.get("live_game")),
				("Next", t.get("next_game")),
			)
			if g
		]
		body = "<br />".join(games) or "No games scheduled."
		rows.append(f"<li><b>{html.escape(t.get('team') or '?')}</b>{record}<br />{body}</li>")
	for u in data.get("unresolved") or []:
		rows.append(
			f"<li {MUTED}>Couldn't pick a team for “{html.escape(u.get('asked_for') or '')}”.</li>"
		)
	return head + (f"<ul>{''.join(rows)}</ul>" if rows else f"<p {MUTED}>No teams found.</p>")


# ---------------------------------------------------------------- claude spend


KILL_KEY = "killswitch"  # same key as gateway.KILL_KEY


def _spend_color(usd: float, cap: float) -> str:
	"""Green under 80% of the day's cap, amber from 80%, red at or over it."""
	if cap > 0 and usd >= cap:
		return "#cf222e"
	if cap > 0 and usd >= 0.8 * cap:
		return "#bf8700"
	return "#1a7f37"


def _money(usd: float) -> str:
	# Sub-cent days are common; show enough digits that they don't read as $0.00.
	return f"${usd:.3f}" if usd < 1 else f"${usd:.2f}"


def _local_time(app: App, ts: float) -> str:
	return datetime.fromtimestamp(ts, spend.tz(app)).strftime("%-I:%M %p")


def _busiest_hour(app: App, day: str) -> tuple[int, float, float] | None:
	"""(hour 0-23, usd in that hour, day total) for the most expensive hour of a day."""
	by_hour: dict[int, float] = defaultdict(float)
	for row in app.store.spend_rows(day):
		by_hour[datetime.fromtimestamp(row["ts"], spend.tz(app)).hour] += row["usd"]
	if not by_hour:
		return None
	hour = max(by_hour, key=by_hour.get)
	return hour, by_hour[hour], sum(by_hour.values())


def _hour_label(h: int) -> str:
	start = datetime(2000, 1, 1, h).strftime("%-I %p")
	end = datetime(2000, 1, 1, (h + 1) % 24).strftime("%-I %p")
	return f"{start}–{end}"


def spend_section(app: App) -> str:
	"""HTML for Claude spend: yesterday in full, its drivers, today so far, month to date."""
	yday = spend.yesterday(app)
	budget = spend.effective_budget(app, yday)  # yesterday's cap, its refills included
	y_refills = spend.refills(app, yday)
	y_total = app.store.spend_for_day(yday)
	t_total = spend.spent_today(app)
	month = spend.spent_month(app)

	# Kill switch first: it decides whether agents can act at all. Read straight from the
	# store (gateway.KILL_KEY) because gateway imports this module.
	kill = app.store.get(KILL_KEY) or {"tripped": False}
	if kill.get("tripped"):
		by = html.escape(str(kill.get("by") or "someone"))
		state = f"⚠️ <b>tripped</b> by {by}: agents are read-only until you re-arm"
	elif not app.config.agents.enabled:
		state = "not tripped, but agents are switched off in settings"
	else:
		state = "not tripped; agents are armed"
	out = [f"<h2 {H2}>Kill switch and budget</h2>", "<ul>", f"<li>Kill switch: {state}</li>"]
	cap = " ⚠️ <b>daily cap reached</b>, agents went read-only" if y_total >= budget else ""
	color = _spend_color(y_total, budget)
	out.append(
		f'<li>Yesterday ({yday}): <b style="color:{color}">{_money(y_total)}</b> '
		f"of {_money(budget)}{cap}</li>"
	)
	if y_refills:  # say how the cap grew, and who allowed it
		who = ", ".join(
			f"+{_money(r['usd'])} {'automatically' if r['by'] == 'auto' else 'approved by ' + html.escape(r['by'])}"
			for r in y_refills
		)
		out.append(f"<li>Refills yesterday: {who}</li>")
	t_color = _spend_color(t_total, spend.effective_budget(app, spend.today(app)))
	out.append(
		f'<li>Today so far: <span style="color:{t_color}">{_money(t_total)}</span> '
		"(the cap resets at local midnight)</li>"
	)
	out.append(f"<li>Month to date: <b>{_money(month)}</b></li>")
	out.append("</ul>")

	breakdown = app.store.spend_breakdown(yday)
	if breakdown:
		# Who spent it: one row per agent+model, priciest first.
		rows = "".join(
			f"<tr><td {TD}>{html.escape(b['agent'])}</td>"
			f"<td {TD}>{html.escape(b['model'].replace('claude-', ''))}</td>"
			f"<td {TD}>{int(b['calls'])} calls</td>"
			f"<td {TD}>{_money(b['usd'])}</td>"
			f"<td {TD}>{(b['usd'] / y_total * 100) if y_total else 0:.0f}%</td></tr>"
			for b in breakdown
		)
		out.append(
			f'<p style="margin:8px 0 2px"><b>Yesterday by agent</b></p><table {TABLE}>{rows}</table>'
		)

		# When it happened: a burst shows up as one hour holding most of the day.
		busy = _busiest_hour(app, yday)
		if busy and busy[2] > 0:
			h, usd, tot = busy
			out.append(
				f'<p style="margin:4px 0">Busiest hour: {_hour_label(h)}, '
				f"{_money(usd)} ({usd / tot * 100:.0f}% of the day)</p>"
			)

		# The single calls that cost the most; big input/cache numbers point at long contexts.
		calls = app.store.spend_calls(yday, 3)
		rows = "".join(
			f"<tr><td {TD}>{_local_time(app, c['ts'])}</td>"
			f"<td {TD}>{html.escape(c['agent'])}</td>"
			f"<td {TD}>{int(c['input_tokens']):,} in / {int(c['output_tokens']):,} out"
			f" / {int(c['cache_read']):,} cached</td>"
			f"<td {TD}>{_money(c['usd'])}</td></tr>"
			for c in calls
		)
		out.append(
			f'<p style="margin:8px 0 2px"><b>Priciest calls</b></p><table {TABLE}>{rows}</table>'
		)

	# Last 7 days, so a jump stands out against the normal level.
	days = app.store.spend_days(spend.days_ago(app, 7), yday)
	if days:
		trend = " · ".join(f"{d['day'][5:]} {_money(d['usd'])}" for d in days)
		out.append(f"<p {MUTED}>Last 7 days: {html.escape(trend)}</p>")
	return "".join(out)
