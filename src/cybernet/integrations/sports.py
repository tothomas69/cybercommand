"""Team results and schedules from ESPN's public site API.

The API is unofficial (no key, no published docs), so every field read here is
optional: a changed shape gives a thinner answer, not a crash.

"How did my teams do" / "when do my teams play" use sports.my_teams; a single
team said out loud ("Chicago", "Bear", "CHI") is matched against each league's
team list.
"""

import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

BASE = "https://site.api.espn.com/apis/site/v2/sports"
LEAGUE_PATHS = {
	"nfl": "football/nfl",
	"college-football": "football/college-football",
	"nba": "basketball/nba",
	"mlb": "baseball/mlb",
	"nhl": "hockey/nhl",
}
TEAMS_TTL = 24 * 3600  # team lists barely change
SCHEDULE_TTL = 120  # short, so a live score stays fresh

_cache: dict[str, tuple[float, Any]] = {}
_WORD_RE = re.compile(r"[^a-z0-9 ]+")


def _norm(text: str | None) -> str:
	return _WORD_RE.sub("", (text or "").lower()).strip()


async def _get(http: httpx.AsyncClient, path: str, ttl: int, **params: Any) -> Any:
	key = path + repr(sorted(params.items()))
	hit = _cache.get(key)
	if hit and time.time() - hit[0] < ttl:
		return hit[1]
	r = await http.get(f"{BASE}/{path}", params=params or None)
	r.raise_for_status()
	data = r.json()
	_cache[key] = (time.time(), data)
	return data


async def teams(http: httpx.AsyncClient, league: str) -> list[dict]:
	data = await _get(http, f"{LEAGUE_PATHS[league]}/teams", TEAMS_TTL, limit=1000)
	out = []
	for sport in data.get("sports") or []:
		for lg in sport.get("leagues") or []:
			for t in lg.get("teams") or []:
				team = t.get("team") or {}
				if team.get("id"):
					out.append({**team, "league": league})
	return out


def _names(team: dict) -> list[str]:
	"""Every way the team might be said: Bears, Chicago, Chicago Bears, CHI."""
	return [
		_norm(team.get(k))
		for k in ("name", "nickname", "shortDisplayName", "location", "displayName", "abbreviation")
		if team.get(k)
	]


def match(query: str, candidates: list[dict]) -> list[dict]:
	"""Exact match on any name (plural or singular), else a whole-word match."""
	q = _norm(query)
	if not q:
		return []
	forms = {q, q + "s", q.removesuffix("s")}
	exact = [t for t in candidates if forms & set(_names(t))]
	if exact:
		return exact
	return [t for t in candidates if any(q in n.split() for n in _names(t))]


def _local(iso: str | None, tz: str) -> str | None:
	if not iso:
		return None
	try:
		when = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo(tz))
	except ValueError:
		return iso
	return when.strftime("%a %b %-d, %-I:%M %p")


def _score(c: dict) -> str | None:
	s = c.get("score")
	if isinstance(s, dict):  # schedule endpoint: {"value": 24.0, "displayValue": "24"}
		return s.get("displayValue")
	return s  # scoreboard endpoint: "24"


def summarize_game(event: dict, team_id: str, tz: str) -> dict:
	"""One event from the team's point of view."""
	comp = (event.get("competitions") or [{}])[0]
	status = (comp.get("status") or event.get("status") or {}).get("type") or {}
	sides = comp.get("competitors") or []
	us = next((c for c in sides if str((c.get("team") or {}).get("id")) == str(team_id)), {})
	them = next((c for c in sides if c is not us), {})
	game: dict[str, Any] = {
		"opponent": (them.get("team") or {}).get("displayName"),
		"home_or_away": us.get("homeAway"),
		"when": _local(event.get("date"), tz),
		"state": status.get("state"),  # pre | in | post
		"status": status.get("shortDetail") or status.get("detail"),
	}
	if status.get("state") in ("in", "post"):
		game["score"] = f"{_score(us)}-{_score(them)}"
	if status.get("completed"):
		game["result"] = (
			"won" if us.get("winner") else ("tied" if _score(us) == _score(them) else "lost")
		)
	tv = [
		(b.get("media") or {}).get("shortName")
		for b in comp.get("broadcasts") or []
		if (b.get("media") or {}).get("shortName")
	]
	if tv and status.get("state") != "post":
		game["tv"] = ", ".join(tv)
	return game


async def team_report(http: httpx.AsyncClient, team: dict, tz: str) -> dict:
	"""Last result, a live game if one is on, and the next game."""
	path = f"{LEAGUE_PATHS[team['league']]}/teams/{team['id']}/schedule"
	data = await _get(http, path, SCHEDULE_TTL)
	events = sorted(data.get("events") or [], key=lambda e: e.get("date") or "")
	if not any(_state(e) == "pre" for e in events):
		# Regular season over: the playoff schedule is a separate season type.
		post = await _get(http, path, SCHEDULE_TTL, seasontype=3)
		events += sorted(post.get("events") or [], key=lambda e: e.get("date") or "")
	games = [summarize_game(e, team["id"], tz) for e in events]
	done = [g for g in games if g["state"] == "post"]
	live = [g for g in games if g["state"] == "in"]
	upcoming = [g for g in games if g["state"] == "pre"]
	record = (data.get("team") or {}).get("recordSummary")
	return {
		"team": team.get("displayName"),
		"league": team["league"],
		"record": record,
		"last_game": done[-1] if done else None,
		"live_game": live[0] if live else None,
		"next_game": upcoming[0] if upcoming else None,
	}


def _state(event: dict) -> str | None:
	comp = (event.get("competitions") or [{}])[0]
	return ((comp.get("status") or event.get("status") or {}).get("type") or {}).get("state")


async def lookup(
	names: list[str], leagues: list[str], tz: str, *, preferred: list[str] | None = None
) -> dict:
	"""Resolve each spoken name to a team and report on it.

	When a name matches several teams (e.g. "Chicago" across leagues), a team that is
	also in `preferred` (the owner's teams) wins; otherwise the choices go back to the
	model so it can ask."""
	async with httpx.AsyncClient(
		timeout=10, headers={"User-Agent": "cybercommand/1.0 (homelab HUD)"}
	) as http:
		pool: list[dict] = []
		for lg in leagues:
			pool += await teams(http, lg)
		mine = {t["id"] + t["league"] for n in preferred or [] for t in match(n, pool)}
		reports, unresolved = [], []
		for name in names:
			found = match(name, pool)
			if len(found) > 1:
				found = [t for t in found if t["id"] + t["league"] in mine] or found
			if len(found) == 1:
				reports.append(await team_report(http, found[0], tz))
			else:
				unresolved.append(
					{
						"asked_for": name,
						"matches": [f"{t.get('displayName')} ({t['league']})" for t in found[:8]],
					}
				)
	return {"teams": reports, "unresolved": unresolved}
