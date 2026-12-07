"""reportstyle: icons on headings, a status-colored bar per section, summary left plain."""

from cybernet import reportsections, reportstyle
from cybernet.gateway.gateway import Gateway
from cybernet.integrations import mailfmt

from .conftest import set_cfg
from .test_email_report import FakeMailer, report

H2 = reportsections.H2


def bar(color: str) -> str:
	return f"border-left:4px solid {color}"


def test_summary_stays_plain_and_sections_get_icon_and_bar():
	body = mailfmt.render("Quiet night.\n\n## Homelab health\n- All checks passed", "Daily")
	body = reportsections.after_summary(
		body, f"<h2 {H2}>Needs your action</h2><p>Nothing is waiting for you. ✅</p>"
	)
	out = reportstyle.decorate(body)
	# The summary comes before the first section table, untouched.
	assert out.index("Quiet night") < out.index("<table")
	assert "📋 Needs your action" in out and "🖥️ Homelab health" in out
	assert out.count(bar(reportstyle.GREEN)) == 2
	assert out.endswith("</div>")


def test_waiting_requests_are_amber_and_failing_health_is_red():
	body = mailfmt.render("s\n\n## Homelab health\n- sdb failing on the NAS", "Daily")
	body = reportsections.after_summary(
		body, f"<h2 {H2}>Needs your action (2)</h2><ul><li>x</li></ul>"
	)
	out = reportstyle.decorate(body)
	assert bar(reportstyle.AMBER) in out and bar(reportstyle.RED) in out


def test_budget_bar_is_green_when_not_tripped_red_with_a_warning():
	ok = f"<h2 {H2}>Kill switch and budget</h2><ul><li>Kill switch: not tripped</li></ul>"
	bad = ok.replace("not tripped", "⚠️ <b>tripped</b> by hud")
	assert reportstyle.status_color(f"<h2>{'Kill switch and budget'}</h2>", ok) == reportstyle.GREEN
	assert reportstyle.status_color("Kill switch and budget", bad) == reportstyle.RED


def test_icon_is_not_doubled_and_unknown_headings_get_none():
	assert reportstyle.icon_for("Appointments (2)") == "📅"
	assert reportstyle.icon_for("Something else") == ""
	body = "<div><h1>t</h1><p>s</p><h2>📅 Appointments</h2><p>x</p></div>"
	assert reportstyle.decorate(body).count("📅") == 1


def test_no_headings_changes_nothing():
	body = mailfmt.render("Just a summary.", "Daily")
	assert reportstyle.decorate(body) == body


def test_spend_colors_follow_the_cap():
	assert reportsections._spend_color(1.0, 5.0) == "#1a7f37"
	assert reportsections._spend_color(4.0, 5.0) == "#bf8700"
	assert reportsections._spend_color(5.0, 5.0) == "#cf222e"


async def test_daily_email_is_decorated_and_footer_stays_outside(app):
	set_cfg(app, "graph", enabled=True)
	m = FakeMailer()
	await Gateway(app, mailer=m).call("scribe", "email_report", {**report(), "links": ["console"]})
	html = m.sent[0][1]
	assert "📋 Needs your action" in html and "💰 Kill switch and budget" in html
	assert html.index("Quiet day") < html.index("<table")
	# Weather sits above the first section, so it has no bar of its own.
	assert html.index("Weather") < html.index("<table")


def test_styled_subheadings_stay_inside_their_section_and_scribe_headings_match_size():
	body = (
		"<div><h1>t</h1><p>s</p>"
		f"<h2 {H2}>Overnight activity</h2><p>a</p>"
		'<h3 style="font-size:14px">Camera &amp; NVR health check</h3><p>b</p>'
		"<h3>Downloads</h3><ul><li>no download problems</li></ul></div>"
	)
	out = reportstyle.decorate(body)
	assert out.count("<table") == 2  # Overnight (with its sub-heading) and Downloads
	assert "<h3>" not in out and '<h2 style="font-size:17px;margin:2px 0 6px">📥 Downloads' in out
