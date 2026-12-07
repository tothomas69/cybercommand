"""Weather for the HUD header, from Open-Meteo (free, no account or key)."""

import re
from datetime import date
from typing import Any

import httpx

from .base import Collector, http_client

FORECAST_URL = "https://api.open-meteo.com"
GEOCODE_URL = "https://geocoding-api.open-meteo.com"

# WMO weather interpretation codes -> (short text, icon). Icons are plain text
# symbols with the text presentation selector so they take the HUD's colour.
WMO: dict[int, tuple[str, str]] = {
	0: ("Clear", "☀︎"),
	1: ("Mostly clear", "☀︎"),
	2: ("Partly cloudy", "⛅︎"),
	3: ("Overcast", "☁︎"),
	45: ("Fog", "≋"),
	48: ("Freezing fog", "≋"),
	51: ("Light drizzle", "☂︎"),
	53: ("Drizzle", "☂︎"),
	55: ("Heavy drizzle", "☂︎"),
	56: ("Freezing drizzle", "☂︎"),
	57: ("Freezing drizzle", "☂︎"),
	61: ("Light rain", "☂︎"),
	63: ("Rain", "☂︎"),
	65: ("Heavy rain", "☂︎"),
	66: ("Freezing rain", "☂︎"),
	67: ("Freezing rain", "☂︎"),
	71: ("Light snow", "❄︎"),
	73: ("Snow", "❄︎"),
	75: ("Heavy snow", "❄︎"),
	77: ("Snow grains", "❄︎"),
	80: ("Showers", "☂︎"),
	81: ("Showers", "☂︎"),
	82: ("Heavy showers", "☂︎"),
	85: ("Snow showers", "❄︎"),
	86: ("Snow showers", "❄︎"),
	95: ("Thunderstorm", "⚡︎"),
	96: ("Thunderstorm, hail", "⚡︎"),
	99: ("Thunderstorm, hail", "⚡︎"),
}


def describe(code: int | None) -> tuple[str, str]:
	return WMO.get(int(code) if code is not None else -1, ("—", "·"))


def summarize(body: dict[str, Any], units: str) -> dict[str, Any]:
	cur, daily = body.get("current") or {}, body.get("daily") or {}
	text, icon = describe(cur.get("weather_code"))

	def first(key: str) -> Any:
		vals = daily.get(key) or []
		return vals[0] if vals else None

	def r(v: Any) -> int | None:
		return round(v) if isinstance(v, int | float) else None

	return {
		"temp": r(cur.get("temperature_2m")),
		"feels": r(cur.get("apparent_temperature")),
		"text": text,
		"icon": icon,
		"wind": r(cur.get("wind_speed_10m")),
		"high": r(first("temperature_2m_max")),
		"low": r(first("temperature_2m_min")),
		"rain_chance": r(first("precipitation_probability_max")),
		"unit": "°F" if units == "fahrenheit" else "°C",
		"wind_unit": "mph" if units == "fahrenheit" else "km/h",
		"rain_unit": "in" if units == "fahrenheit" else "mm",
		"forecast": forecast(daily),
	}


def forecast(daily: dict[str, Any]) -> list[dict[str, Any]]:
	"""One entry per day, today first, so the assistant can answer "tomorrow" or "Saturday"."""

	def at(key: str, i: int, digits: int | None = None) -> Any:
		vals = daily.get(key) or []
		v = vals[i] if i < len(vals) else None
		return round(v, digits) if isinstance(v, int | float) else v

	days = []
	for i, day in enumerate(daily.get("time") or []):
		try:
			weekday = date.fromisoformat(day).strftime("%A")
		except (TypeError, ValueError):
			weekday = ""
		days.append(
			{
				"date": day,
				"day": "Today" if i == 0 else "Tomorrow" if i == 1 else weekday,
				"weekday": weekday,
				"text": describe(at("weather_code", i))[0],
				"high": at("temperature_2m_max", i),
				"low": at("temperature_2m_min", i),
				"rain_chance": at("precipitation_probability_max", i),
				"rain": at("precipitation_sum", i, 2),  # inches or mm: keep the decimals
				"wind_max": at("wind_speed_10m_max", i),
			}
		)
	return days


class WeatherCollector(Collector):
	name = "weather"
	runs_in_demo = True

	@property
	def interval(self) -> int:
		return self.app.config.weather.interval_seconds

	@property
	def enabled(self) -> bool:
		cfg = self.app.config.weather
		return cfg.enabled and cfg.latitude is not None and cfg.longitude is not None

	async def collect(self) -> dict:
		cfg = self.app.config.weather
		if cfg.latitude is None or cfg.longitude is None:
			raise RuntimeError("no place set: choose one in the console (Data sources > Weather)")
		imperial = cfg.units == "fahrenheit"
		params = {
			"latitude": cfg.latitude,
			"longitude": cfg.longitude,
			"current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
			"daily": "weather_code,temperature_2m_max,temperature_2m_min,"
			"precipitation_probability_max,precipitation_sum,wind_speed_10m_max",
			"timezone": self.app.config.general.timezone,
			"forecast_days": 7,
			"temperature_unit": "fahrenheit" if imperial else "celsius",
			"precipitation_unit": "inch" if imperial else "mm",
			"wind_speed_unit": "mph" if imperial else "kmh",
		}
		client = http_client(FORECAST_URL, timeout_seconds=10)
		try:
			r = await client.get("/v1/forecast", params=params)
			r.raise_for_status()
			body = r.json()
		finally:
			await client.aclose()
		return {"place": cfg.place, **summarize(body, cfg.units)}


ZIP_RE = re.compile(r"^(\d{5})(?:-\d{4})?$")
ZIP_URL = "https://api.zippopotam.us"


async def lookup_zip(zip5: str) -> list[dict[str, Any]]:
	"""US ZIP -> place. Open-Meteo's place list misses many ZIPs; zippopotam.us has them all."""
	async with httpx.AsyncClient(base_url=ZIP_URL, timeout=10) as http:
		r = await http.get(f"/us/{zip5}")
		if r.status_code == 404:
			return []
		r.raise_for_status()
		body = r.json()
	return [
		{
			"label": f"{p['place name']}, {p['state']}, US ({zip5})",
			"latitude": float(p["latitude"]),
			"longitude": float(p["longitude"]),
			"timezone": None,
		}
		for p in body.get("places", [])
	]


async def geocode(query: str, count: int = 6) -> list[dict[str, Any]]:
	"""Town or ZIP -> candidate places for the console's picker."""
	m = ZIP_RE.match(query.strip())
	if m:
		try:
			found = await lookup_zip(m.group(1))
		except httpx.HTTPError:
			found = []
		if found:
			return found
	async with httpx.AsyncClient(base_url=GEOCODE_URL, timeout=10) as http:
		r = await http.get(
			"/v1/search", params={"name": query, "count": count, "language": "en", "format": "json"}
		)
		r.raise_for_status()
		results = r.json().get("results") or []
	out = []
	for p in results:
		label = ", ".join(x for x in (p.get("name"), p.get("admin1"), p.get("country_code")) if x)
		out.append(
			{
				"label": label,
				"latitude": p.get("latitude"),
				"longitude": p.get("longitude"),
				"timezone": p.get("timezone"),
			}
		)
	return out
