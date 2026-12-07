"""Daily-report sections built from the store: Needs your action, Today, Claude spend."""

from cybernet import reportsections, spend
from cybernet.gateway.gateway import Gateway

from .conftest import set_cfg
from .test_email_report import FakeMailer, report


def add(app, day, usd, agent="chief", model="claude-sonnet-4-5", ts=None, inp=1000):
	app.store.add_spend(
		day=day,
		agent=agent,
		model=model,
		input_tokens=inp,
		output_tokens=100,
		cache_read=0,
		cache_write=0,
		usd=usd,
	)
	if ts is not None:  # pin the time so the busiest-hour line is predictable
		app.store.execute("UPDATE spend SET ts = ? WHERE id = (SELECT MAX(id) FROM spend)", (ts,))


# ---------------------------------------------------------------- action needed


def test_no_pending_requests_says_so_but_incidents_skip_it(app):
	assert "Nothing is waiting for you" in reportsections.action_needed(app)
	assert reportsections.action_needed(app, always=False) == ""


def test_renovate_request_links_console_and_the_pr(app):
	app.store.add_request(
		"agent",
		"Decide on Renovate PR homelab/stacks#32 (digest bump)",
		{"text": "digest bump"},
		{
			"action": "merge_renovate_pr",
			"params": {"repo": "homelab/stacks", "number": 32},
		},
	)
	out = reportsections.action_needed(app)
	assert "Needs your action (1)" in out
	assert 'href="http://localhost:8800/config#requests"' in out
	assert 'href="http://gitea:3000/homelab/stacks/pulls/32"' in out
	assert out.count("pulls/32") == 1  # action + title name the same PR: one link


def test_unwatched_repo_or_bare_ref_gets_no_pr_link(app):
	# Only repos in gitea.repos are linked, so a request can't steer the email elsewhere.
	app.store.add_request("agent", "Look at evil/repo#9 and #12", {"text": "x"})
	out = reportsections.action_needed(app)
	assert "pulls/" not in out
	assert "config#requests" in out


def test_request_title_is_escaped(app):
	app.store.add_request("agent", '<a href="http://bad">click</a>')
	out = reportsections.action_needed(app)
	assert "http://bad" not in out.replace("&quot;http://bad&quot;", "")
	assert "&lt;a" in out


# ---------------------------------------------------------------- claude spend


def test_spend_shows_yesterday_in_full_not_just_this_morning(app):
	add(app, spend.yesterday(app), 4.20, agent="researcher")
	add(app, spend.yesterday(app), 0.80, agent="chief")
	add(app, spend.today(app), 0.001)
	out = reportsections.spend_section(app)
	assert f'Yesterday ({spend.yesterday(app)}): <b style="color:#cf222e">$5.00</b>' in out
	assert "daily cap reached" in out
	assert "$0.001</span> (the cap resets" in out
	# Researcher drove it and is listed first with its share.
	assert out.index("researcher") < out.index("chief")
	assert "84%" in out


def test_month_to_date_counts_only_this_month(app):
	add(app, spend.month_start(app), 1.0)
	add(app, spend.today(app), 0.5)
	add(app, "1999-12-31", 99.0)  # an old month never leaks in
	assert abs(spend.spent_month(app) - 1.5) < 1e-9
	assert "Month to date: <b>$1.50</b>" in reportsections.spend_section(app)


def test_busiest_hour_points_at_a_burst(app):
	from datetime import datetime

	y = spend.yesterday(app)

	def at(h: int) -> float:
		"""Epoch for h:15 local time yesterday."""
		local = datetime.strptime(f"{y} {h}:15", "%Y-%m-%d %H:%M")
		return local.replace(tzinfo=spend.tz(app)).timestamp()

	add(app, y, 0.10, ts=at(9))
	add(app, y, 3.00, ts=at(14))
	add(app, y, 1.00, ts=at(14))
	out = reportsections.spend_section(app)
	assert "Busiest hour: 2 PM–3 PM, $4.00 (98% of the day)" in out


def test_quiet_yesterday_has_no_tables(app):
	out = reportsections.spend_section(app)
	assert "Yesterday (" in out and "<table" not in out


# ---------------------------------------------------------------- wired into the email


async def test_daily_email_carries_both_sections(app):
	set_cfg(app, "graph", enabled=True)
	m = FakeMailer()
	gw = Gateway(app, mailer=m)
	app.store.add_request("agent", "Decide on homelab/stacks#32")
	add(app, spend.yesterday(app), 0.25)
	res = await gw.call("scribe", "email_report", report())
	assert res.status == "executed", res.message
	html = m.sent[-1][1]
	assert "Needs your action (1)" in html and "pulls/32" in html
	assert "Kill switch and budget" in html
	# Order: title, Scribe's summary (always first), weather bullet, appointments,
	# action, cameras, spend. No "Today" heading.
	assert "Today," not in html
	order = ["Daily report", "Quiet day", "Weather", "Appointments", "Needs your action"]
	order.append("Overnight activity")
	order.append("Kill switch and budget")
	idx = [html.index(k) for k in order]
	assert idx == sorted(idx), list(zip(order, idx, strict=True))


# ---------------------------------------------------------------- today


def test_today_shows_weather_and_only_todays_family_events(app):
	from cybernet.collectors import calendar

	app.store.source_ok(
		"weather",
		{
			"place": "Springfield, IL",
			"temp": 31,
			"high": 38,
			"low": 24,
			"text": "Overcast",
			"icon": "☁︎",
			"rain_chance": 20,
			"wind": 9,
			"unit": "°F",
			"wind_unit": "mph",
		},
	)
	today = calendar.local_today(app).isoformat()
	ev = {"date": today, "end_date": None, "all_day": False, "color": "#63DA38"}
	app.store.source_ok(
		calendar.NAME,
		{
			"events": [
				{
					**ev,
					"subject": "Diablo Raid",
					"calendar": "Home",
					"start": "19:00",
					"end": "21:00",
					"leave_by": None,
					"location": None,
				},
				{
					**ev,
					"subject": "Dentist",
					"calendar": "Kids",
					"start": "15:30",
					"end": "16:15",
					"leave_by": "15:05",
					"location": "Brighton",
				},
				{
					**ev,
					"subject": "Not today",
					"date": "1999-01-01",
					"calendar": "Home",
					"start": "09:00",
					"end": "",
				},
			],
			"days": 30,
		},
	)
	w = reportsections.weather_section(app)
	assert "Springfield, IL" in w and "high 38°F / low 24°F" in w and "20% chance of rain" in w
	assert w.startswith("<ul><li>Weather") and "<h2" not in w
	out = reportsections.today_section(app)
	assert "Today," not in out and "Weather" not in out
	assert f"<h2 {reportsections.H2}>Appointments (2)</h2>" in out and "Not today" not in out
	assert "7:00 PM–9:00 PM" in out and "leave by 3:05 PM" in out and "(Kids)" in out
	assert "color:#63DA38" in out


def test_today_without_sources_says_so(app):
	assert "Weather: not available" in reportsections.weather_section(app)
	assert "Calendar not set up" in reportsections.today_section(app)


def test_event_colour_and_text_cannot_inject(app):
	out = reportsections._event_row(
		{"color": "red;background:url(x)", "subject": "<script>", "all_day": True}
	)
	assert "url(x)" not in out and "<script>" not in out and "All day" in out


def test_kill_switch_state_leads_the_budget_section(app):
	from cybernet.gateway.gateway import KILL_KEY

	assert reportsections.KILL_KEY == KILL_KEY  # the copy must track the gateway's key
	assert "Kill switch: not tripped; agents are armed" in reportsections.spend_section(app)
	app.store.put(KILL_KEY, {"tripped": True, "by": "owner"})
	assert "<b>tripped</b> by owner" in reportsections.spend_section(app)


# ---------------------------------------------------------------- headlines and my teams


async def test_news_and_sports_are_off_by_default(app):
	assert await reportsections.news_section(app) == ""
	assert await reportsections.sports_section(app) == ""


async def test_headlines_section_is_plain_text(app, monkeypatch):
	from cybernet.integrations import news

	async def fake(url, limit):
		assert limit == 2
		return {
			"source": "Example News",
			"items": [
				{"title": "<b>Big</b> story", "summary": "Details"},
				{"title": "Second", "summary": ""},
			],
		}

	monkeypatch.setattr(news, "headlines", fake)
	set_cfg(app, "news", in_daily_report=True, report_headlines=2)
	out = await reportsections.news_section(app)
	assert "Headlines" in out and "Example News" in out and "Second" in out
	assert "&lt;b&gt;Big&lt;/b&gt;" in out  # feed text is escaped
	assert "href" not in out  # no links from a feed


async def test_feed_failure_never_breaks_the_report(app, monkeypatch):
	from cybernet.integrations import news

	async def boom(url, limit):
		raise ConnectionError("down")

	monkeypatch.setattr(news, "headlines", boom)
	set_cfg(app, "news", in_daily_report=True)
	assert "unavailable" in await reportsections.news_section(app)


async def test_my_teams_section(app, monkeypatch):
	from cybernet.integrations import sports

	async def fake(names, leagues, tz, preferred=None):
		return {
			"teams": [
				{
					"team": "Detroit Lions",
					"record": "10-2",
					"last_game": {
						"opponent": "Green Bay Packers",
						"home_or_away": "home",
						"result": "won",
						"score": "31-24",
						"when": "Thu Nov 26, 1:00 PM",
					},
					"live_game": None,
					"next_game": {
						"opponent": "Dallas Cowboys",
						"home_or_away": "away",
						"state": "pre",
						"when": "Sun Dec 6, 4:25 PM",
						"tv": "FOX",
					},
				}
			],
			"unresolved": [],
		}

	monkeypatch.setattr(sports, "lookup", fake)
	set_cfg(app, "sports", in_daily_report=True, my_teams=["Lions"])
	out = await reportsections.sports_section(app)
	assert "Detroit Lions" in out and "10-2" in out
	assert "Last vs Green Bay Packers: won 31-24" in out
	assert "Next at Dallas Cowboys: Sun Dec 6, 4:25 PM" in out and "FOX" in out


async def test_daily_email_carries_headlines_after_today(app, monkeypatch):
	from cybernet.integrations import news

	async def fake(url, limit):
		return {"source": "", "items": [{"title": "Morning headline", "summary": ""}]}

	monkeypatch.setattr(news, "headlines", fake)
	set_cfg(app, "graph", enabled=True)
	set_cfg(app, "news", in_daily_report=True)
	m = FakeMailer()
	res = await Gateway(app, mailer=m).call("scribe", "email_report", report())
	assert res.status == "executed", res.message
	html = m.sent[0][1]
	assert html.index("Quiet day") < html.index("Weather") < html.index("Morning headline")
	assert html.index("Needs your action") < html.index("Morning headline")


# ---------------------------------------------------------------- app links on requests


def test_media_request_links_the_apps_it_names(app):
	from cybernet.integrations.links import request_links

	set_cfg(app, "media", sonarr_url="http://sonarr.lan:8989")
	set_cfg(app, "prowlarr", url="http://prowlarr.lan:9696")
	app.store.add_request(
		"media", "Sonarr: needs you", {"text": "x", "links": ["sonarr", "prowlarr"]}
	)
	req = app.store.requests()[0]
	assert request_links(app, req) == [
		("Sonarr", "http://sonarr.lan:8989"),
		("Prowlarr", "http://prowlarr.lan:9696"),
	]
	out = reportsections.action_needed(app)
	assert 'href="http://sonarr.lan:8989"' in out and "Open Prowlarr" in out


def test_older_media_request_links_from_its_text(app):
	# Notices opened before links were stored still get a button, from the apps they name.
	from cybernet.integrations.links import request_links

	set_cfg(app, "prowlarr", url="http://prowlarr.lan:9696")
	app.store.add_request("media", "Sonarr: needs you", {"text": "NZBFinder (Prowlarr) failing"})
	names = [lbl for lbl, _ in request_links(app, app.store.requests()[0])]
	assert "Prowlarr" in names


def test_request_links_are_names_only(app):
	# A URL in detail["links"] is not a known name, so it's dropped: requests can't steer Alex.
	from cybernet.integrations.links import request_links

	app.store.add_request("agent", "x", {"text": "x", "links": ["http://evil.example", "console"]})
	assert request_links(app, app.store.requests()[0]) == []


# ---- Scribe's summary always leads the email ----

SECTION = "<h2 style=x>Needs your action</h2>"


def test_section_goes_after_the_summary_before_scribes_first_heading():
	from cybernet.integrations import mailfmt

	body = mailfmt.render("Quiet night, 2 merges.\n\n## Homelab health\n- all fine", "Daily")
	out = reportsections.after_summary(body, SECTION)
	assert out.index("Quiet night") < out.index("Needs your action") < out.index("Homelab health")


def test_summary_only_body_puts_the_section_last_inside_the_div():
	from cybernet.integrations import mailfmt

	out = reportsections.after_summary(mailfmt.render("Just a summary.", "Daily"), SECTION)
	assert out.index("Just a summary") < out.index("Needs your action")
	assert out.endswith("</div>")


def test_empty_section_changes_nothing():
	assert reportsections.after_summary("<div><h1>t</h1><p>s</p></div>", "") == (
		"<div><h1>t</h1><p>s</p></div>"
	)


async def test_daily_email_opens_with_the_summary(app):
	set_cfg(app, "graph", enabled=True)
	m = FakeMailer()
	gw = Gateway(app, mailer=m)
	await gw.call("scribe", "email_report", report(body="Summary line.\n\n## Downloads\n- ok"))
	html = m.sent[0][1]
	first_h2 = html.find("<h2")
	assert html.index("Summary line") < first_h2
