"""Headlines from RSS/Atom feeds, for "read my news".

Read on demand with a short cache, so asking twice in a row doesn't refetch.
Only titles, a trimmed summary, the section and the time are kept: the full
article text some feeds carry (Fox's content:encoded) is dropped before
anything reaches the model.
"""

import html
import re
import time
import xml.etree.ElementTree as ET  # expat in Python 3.12+ refuses entity-expansion bombs
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

CACHE_SECONDS = 600
SUMMARY_CHARS = 220
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ATOM = "{http://www.w3.org/2005/Atom}"

# url -> (fetched_at, parsed feed)
_cache: dict[str, tuple[float, dict]] = {}


def _clean(text: str | None, limit: int) -> str:
	"""HTML -> plain text, whitespace collapsed, cut at a word boundary."""
	text = _WS_RE.sub(" ", _TAG_RE.sub(" ", html.unescape(text or ""))).strip()
	if len(text) > limit:
		text = text[:limit].rsplit(" ", 1)[0] + "…"
	return text


def _iso(date_text: str | None) -> str | None:
	if not date_text:
		return None
	try:
		return parsedate_to_datetime(date_text).isoformat()
	except (TypeError, ValueError):
		return date_text  # Atom dates are already ISO 8601


def parse_feed(xml_text: str, limit: int) -> dict[str, Any]:
	"""RSS 2.0 or Atom -> {source, items: [{title, summary, section, published}]}."""
	root = ET.fromstring(xml_text)
	items: list[dict] = []
	channel = root.find("channel")
	if channel is not None:  # RSS 2.0
		source = (channel.findtext("title") or "").strip()
		for it in channel.findall("item")[:limit]:
			items.append(
				{
					"title": _clean(it.findtext("title"), 200),
					"summary": _clean(it.findtext("description"), SUMMARY_CHARS),
					"section": _clean(it.findtext("category"), 40) or None,
					"published": _iso(it.findtext("pubDate")),
				}
			)
	else:  # Atom
		source = (root.findtext(f"{_ATOM}title") or "").strip()
		for it in root.findall(f"{_ATOM}entry")[:limit]:
			items.append(
				{
					"title": _clean(it.findtext(f"{_ATOM}title"), 200),
					"summary": _clean(it.findtext(f"{_ATOM}summary"), SUMMARY_CHARS),
					"section": None,
					"published": _iso(it.findtext(f"{_ATOM}updated")),
				}
			)
	return {"source": source, "items": [i for i in items if i["title"]]}


async def headlines(url: str, limit: int) -> dict[str, Any]:
	"""Fetch (or reuse a fresh copy of) one feed and return its newest items."""
	hit = _cache.get(url)
	if hit and time.time() - hit[0] < CACHE_SECONDS:
		feed = hit[1]
	else:
		async with httpx.AsyncClient(timeout=10, follow_redirects=True) as http:
			r = await http.get(url, headers={"User-Agent": "cybercommand/1.0 (homelab HUD)"})
			r.raise_for_status()
		# Parse up to the cap so a later, larger request can reuse the cache.
		feed = parse_feed(r.text, 25)
		_cache[url] = (time.time(), feed)
	return {"source": feed["source"], "items": feed["items"][:limit]}


_ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"


def parse_episode(xml_text: str) -> dict[str, Any] | None:
	"""Newest episode of a podcast feed: {show, title, url, seconds, published}.

	Only an https audio enclosure is accepted, so the HUD never plays anything else."""
	channel = ET.fromstring(xml_text).find("channel")
	if channel is None:
		return None
	for it in channel.findall("item"):
		enc = it.find("enclosure")
		if enc is None:
			continue
		url, kind = enc.get("url") or "", enc.get("type") or ""
		if not url.startswith("https://") or not kind.startswith("audio/"):
			continue
		dur = (it.findtext(f"{_ITUNES}duration") or "").strip()
		seconds = None
		if dur:
			parts = [int(p) for p in dur.split(":") if p.isdigit()]
			seconds = sum(v * 60**i for i, v in enumerate(reversed(parts))) or None
		return {
			"show": _clean(channel.findtext("title"), 80),
			"title": _clean(it.findtext("title"), 120),
			"url": url,
			"seconds": seconds,
			"published": _iso(it.findtext("pubDate")),
		}
	return None


async def latest_episode(feed_url: str) -> dict[str, Any] | None:
	"""Always fetched fresh: an hourly newscast is stale within the hour."""
	async with httpx.AsyncClient(timeout=10, follow_redirects=True) as http:
		r = await http.get(feed_url, headers={"User-Agent": "cybercommand/1.0 (homelab HUD)"})
		r.raise_for_status()
	return parse_episode(r.text)
