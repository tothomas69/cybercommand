"""Daily Claude API budget, in the household's own timezone."""

import time as clock
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .core import App

# Anthropic server-side web search: $10 per 1,000 searches, plus tokens.
WEB_SEARCH_USD = 0.01


def tz(app: App) -> ZoneInfo:
	try:
		return ZoneInfo(app.config.general.timezone)
	except Exception:  # noqa: BLE001 - a bad timezone string should not stop the system
		return ZoneInfo("UTC")


def today(app: App) -> str:
	return datetime.now(tz(app)).strftime("%Y-%m-%d")


def days_ago(app: App, n: int) -> str:
	"""Local date n days back (YYYY-MM-DD)."""
	return (datetime.now(tz(app)) - timedelta(days=n)).strftime("%Y-%m-%d")


def yesterday(app: App) -> str:
	"""Yesterday's local date; the 07:05 report covers this full day, not today's few hours."""
	return days_ago(app, 1)


def month_start(app: App) -> str:
	"""First day of the current local month (YYYY-MM-01)."""
	return datetime.now(tz(app)).strftime("%Y-%m-01")


def spent_month(app: App) -> float:
	"""Month-to-date total. The cap is daily; this is only for watching the trend."""
	return app.store.spend_between(month_start(app), today(app))


def start_of_day_ts(app: App) -> float:
	now = datetime.now(tz(app))
	return datetime.combine(now.date(), time.min, tzinfo=now.tzinfo).timestamp()


def spent_today(app: App) -> float:
	return app.store.spend_for_day(today(app))


# ---- refills: extra budget added for one day, on top of daily_budget_usd ----

REFILLS_KEY = "budget_refills"  # {day: [{ts, usd, by}]}, last ~40 days kept


def refills(app: App, day: str | None = None) -> list[dict]:
	return list((app.store.get(REFILLS_KEY) or {}).get(day or today(app), []))


def refilled_today(app: App) -> float:
	return sum(r["usd"] for r in refills(app))


def auto_refills_today(app: App) -> int:
	return sum(1 for r in refills(app) if r["by"] == "auto")


def add_refill(app: App, usd: float, by: str) -> float:
	"""Raise today's cap by usd. by = 'auto' or the approver. Returns the new cap."""
	all_days = app.store.get(REFILLS_KEY) or {}
	entry = {"ts": clock.time(), "usd": float(usd), "by": by}
	all_days.setdefault(today(app), []).append(entry)
	# Days are YYYY-MM-DD, so sorting keeps the newest; old refills never count again.
	app.store.put(REFILLS_KEY, {d: all_days[d] for d in sorted(all_days)[-40:]})
	return effective_budget(app)


def effective_budget(app: App, day: str | None = None) -> float:
	"""A day's real cap (today by default): the daily budget plus that day's refills."""
	return app.config.agents.daily_budget_usd + sum(r["usd"] for r in refills(app, day))


ALERT_KEY = "budget_alert"  # {"day", "ts", "text", "pending"} for the HUD; None when clear
ALERT_SECONDS = 3600  # an auto-refill notice stays on the HUD for an hour


def hud_reason(app: App) -> str | None:
	"""The HUD alert line from BudgetGuard, or None. A pending approval stays until the owner
	handles it; an auto-refill notice fades after ALERT_SECONDS (the email is the record)."""
	alert = app.store.get(ALERT_KEY)
	if not alert or alert.get("day") != today(app):
		return None  # a new day resets the cap, so yesterday's alert is moot
	if alert.get("pending") or clock.time() - alert.get("ts", 0) < ALERT_SECONDS:
		return alert.get("text")
	return None


def budget_exhausted(app: App) -> bool:
	return spent_today(app) >= effective_budget(app)


def cost_usd(
	app: App, model: str, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int
) -> float:
	prices = app.config.agents.pricing.get(model)
	if not prices:
		# Unknown model: price it as the most expensive configured one, so the cap stays safe.
		prices = max(
			app.config.agents.pricing.values(), key=lambda p: p[1], default=[5.0, 25.0, 0.5, 6.25]
		)
	p_in, p_out, p_read, p_write = (prices + [0, 0, 0, 0])[:4]
	return (
		input_tokens * p_in + output_tokens * p_out + cache_read * p_read + cache_write * p_write
	) / 1e6
