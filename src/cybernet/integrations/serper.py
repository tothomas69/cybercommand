"""Google results through Serper (serper.dev). Read-only; used only by the Researcher.

POST https://google.serper.dev/search (or /news) with the key in X-API-KEY.
Only the fields worth reading aloud are kept, so a results page can't bury the
model in markup or tracking parameters.
"""

from typing import Any

import httpx

BASE = "https://google.serper.dev"


def _trim(items: list[dict] | None, keys: tuple[str, ...], n: int) -> list[dict]:
	return [{k: i[k] for k in keys if i.get(k)} for i in (items or [])[:n]]


def shape(raw: dict, n: int) -> dict[str, Any]:
	out: dict[str, Any] = {}
	if raw.get("answerBox"):
		out["answer_box"] = {
			k: raw["answerBox"][k]
			for k in ("title", "answer", "snippet", "link")
			if raw["answerBox"].get(k)
		}
	if raw.get("knowledgeGraph"):
		kg = raw["knowledgeGraph"]
		out["knowledge_panel"] = {
			k: kg[k] for k in ("title", "type", "description", "attributes") if kg.get(k)
		}
	if raw.get("organic"):
		out["results"] = _trim(raw["organic"], ("title", "link", "snippet", "date"), n)
	if raw.get("news"):  # /news endpoint
		out["results"] = _trim(raw["news"], ("title", "link", "snippet", "date", "source"), n)
	if raw.get("topStories"):
		out["top_stories"] = _trim(raw["topStories"], ("title", "link", "source", "date"), 5)
	return out


async def search(key: str, query: str, *, kind: str = "web", num: int = 6) -> dict[str, Any]:
	path = "/news" if kind == "news" else "/search"
	async with httpx.AsyncClient(base_url=BASE, timeout=15) as http:
		r = await http.post(
			path,
			headers={"X-API-KEY": key, "Content-Type": "application/json"},
			json={"q": query[:300], "num": num, "gl": "us", "hl": "en"},
		)
		r.raise_for_status()
	return shape(r.json(), num)
