"""GNews (gnews.io): top headlines by category, or news search.

GET https://gnews.io/api/v4/top-headlines | /search with ?apikey=. The key rides in
the query string (GNews has no header auth), so errors are scrubbed of it by the
caller. Free plan: 100 requests a day, hence the 10-minute cache.
"""

import time
from typing import Any

import httpx

BASE = "https://gnews.io/api/v4"
CACHE_SECONDS = 600
_cache: dict[tuple, tuple[float, dict]] = {}


def shape(raw: dict, limit: int) -> dict[str, Any]:
	return {
		"articles": [
			{
				"title": a.get("title"),
				"description": (a.get("description") or "")[:220] or None,
				"source": (a.get("source") or {}).get("name"),
				"published": a.get("publishedAt"),
			}
			for a in (raw.get("articles") or [])[:limit]
			if a.get("title")
		]
	}


async def news(
	key: str,
	*,
	query: str = "",
	category: str = "general",
	country: str = "us",
	limit: int = 8,
	use_cache: bool = True,
) -> dict[str, Any]:
	limit = max(1, min(limit, 10))  # GNews caps max at 10 on the free plan
	cache_key = (query.strip().lower(), category, country, limit)
	hit = _cache.get(cache_key) if use_cache else None
	if hit and time.time() - hit[0] < CACHE_SECONDS:
		return hit[1]
	params: dict[str, Any] = {"lang": "en", "country": country, "max": limit, "apikey": key}
	if query.strip():
		path, params["q"] = "/search", query.strip()[:200]
	else:
		path, params["category"] = "/top-headlines", category
	async with httpx.AsyncClient(base_url=BASE, timeout=10) as http:
		r = await http.get(path, params=params)
		if r.status_code >= 400:
			# Don't let httpx put the request URL (with the key) into the message.
			raise RuntimeError(f"GNews answered HTTP {r.status_code}")
	data = shape(r.json(), limit)
	_cache[cache_key] = (time.time(), data)
	return data
