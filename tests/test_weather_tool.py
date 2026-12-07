from cybernet.agents.tools import ToolKit, tool_defs
from cybernet.gateway import Gateway


def test_chief_and_scribe_have_the_weather_tool():
	for role in ("chief", "scribe"):
		assert "get_weather" in {t["name"] for t in tool_defs(role)}


async def test_weather_tool_reports_the_reading(app):
	app.store.source_ok(
		"weather", {"place": "Hartland", "temp": 63, "text": "Overcast", "icon": "x"}
	)
	out = await ToolKit(app, Gateway(app), "chief")("get_weather", {})
	assert '"temp":63' in out and "Overcast" in out and "icon" not in out
	assert "reading_age_minutes" in out


async def test_weather_tool_without_data(app):
	app.store.execute("DELETE FROM sources WHERE name = 'weather'")
	out = await ToolKit(app, Gateway(app), "chief")("get_weather", {})
	assert out.startswith(("No weather reading yet", "Weather is turned off"))


def test_forecast_names_today_tomorrow_and_weekdays():
	from cybernet.collectors.weather import summarize

	body = {
		"current": {"temperature_2m": 62.4, "weather_code": 3},
		"daily": {
			"time": ["2026-11-04", "2026-11-05", "2026-11-06"],
			"weather_code": [3, 61, 0],
			"temperature_2m_max": [65.2, 54.6, 49.9],
			"temperature_2m_min": [57.1, 41.0, 33.4],
			"precipitation_probability_max": [49, 80, 5],
			"precipitation_sum": [0.1, 0.42, 0],
			"wind_speed_10m_max": [16.2, 21.8, 8.1],
		},
	}
	s = summarize(body, "fahrenheit")
	assert s["high"] == 65 and s["rain_chance"] == 49  # today, as before
	today, tomorrow, friday = s["forecast"]
	assert today["day"] == "Today"
	assert tomorrow == {
		"date": "2026-11-05",
		"day": "Tomorrow",
		"weekday": "Thursday",
		"text": "Light rain",
		"high": 55,
		"low": 41,
		"rain_chance": 80,
		"rain": 0.42,
		"wind_max": 22,
	}
	assert friday["day"] == "Friday" and friday["text"] == "Clear"
