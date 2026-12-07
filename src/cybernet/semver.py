"""Work out what a Renovate PR actually bumps, from the diff itself.

The PR title and body are untrusted text; the gateway decides patch/minor/major
from the changed lines only.
"""

import re
from dataclasses import dataclass

# A version token: optional v, 1-4 numeric parts, optional suffix (-alpine, -ls12, +build).
VERSION_RE = re.compile(
	r"(?<![\w.])v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?((?:[-+][0-9A-Za-z.\-_]+)?)(?![\w])"
)
DIGEST_RE = re.compile(r"@?sha256:[0-9a-f]{64}")
SEVERITY = {"none": 0, "digest": 1, "patch": 2, "minor": 3, "major": 4, "unknown": 5}


@dataclass(frozen=True)
class Change:
	line_before: str
	line_after: str
	old: str | None
	new: str | None
	bump: str


def parse(v: str) -> tuple[list[int], str] | None:
	m = VERSION_RE.fullmatch(v.strip())
	if not m:
		return None
	parts = [int(p) for p in m.groups()[:4] if p is not None]
	return parts, m.group(5) or ""


def classify(old: str, new: str, zero_minor_is_major: bool = True) -> str:
	"""patch | minor | major | unknown | none for a pair of version strings."""
	a, b = parse(old), parse(new)
	if not a or not b:
		return "unknown"
	(pa, sa), (pb, sb) = a, b
	# A different variant suffix (-alpine vs -debian) is not a version bump we can reason about.
	# Build hashes (linuxserver's -6bf8af3f0-ls329) are noise, so drop them before comparing.
	hashes = re.compile(r"-[0-9a-f]{7,40}(?=-|$)")
	strip = re.compile(r"[\d.]+")
	if strip.sub("", hashes.sub("", sa)) != strip.sub("", hashes.sub("", sb)):
		return "unknown"
	n = max(len(pa), len(pb))
	pa = pa + [0] * (n - len(pa))
	pb = pb + [0] * (n - len(pb))
	if pb < pa:
		return "unknown"  # downgrade: never automatic
	if pa[0] != pb[0]:
		return "major"
	if n > 1 and pa[1] != pb[1]:
		return "major" if (pa[0] == 0 and zero_minor_is_major) else "minor"
	if pa != pb:
		return "patch"
	return "patch" if sa != sb else "none"


def _template(line: str) -> str:
	"""Line with versions and digests blanked, used to pair removed/added lines."""
	return VERSION_RE.sub("<v>", DIGEST_RE.sub("<d>", line)).strip()


def _versions(line: str) -> list[str]:
	return [m.group(0) for m in VERSION_RE.finditer(DIGEST_RE.sub("", line))]


def analyze_diff(diff: str, zero_minor_is_major: bool = True) -> list[Change]:
	"""Pair removed and added lines per hunk and classify each version change."""
	changes: list[Change] = []
	removed: list[str] = []
	added: list[str] = []

	def flush() -> None:
		pool = list(removed)
		for line in added:
			match = next((r for r in pool if _template(r) == _template(line)), None)
			if match is None:
				continue
			pool.remove(match)
			if match == line:
				continue
			old_v, new_v = _versions(match), _versions(line)
			if old_v == new_v:
				# Only the digest moved (or nothing version-like changed).
				bump = "digest" if DIGEST_RE.search(line) else "unknown"
				changes.append(Change(match, line, None, None, bump))
				continue
			worst = "none"
			for o, n in zip(old_v, new_v, strict=False):
				if o != n:
					b = classify(o, n, zero_minor_is_major)
					if SEVERITY[b] > SEVERITY[worst]:
						worst = b
			if len(old_v) != len(new_v):
				worst = "unknown"
			changes.append(Change(match, line, ",".join(old_v), ",".join(new_v), worst))
		# Added lines with no partner (new dependency) are not something a bump rule covers.
		for line in added:
			if not any(_template(r) == _template(line) for r in removed) and line.strip():
				changes.append(Change("", line, None, None, "unknown"))
		removed.clear()
		added.clear()

	for raw in diff.splitlines():
		if raw.startswith(("+++", "---", "diff ", "index ")):
			continue
		if raw.startswith("@@"):
			flush()
		elif raw.startswith("-"):
			removed.append(raw[1:])
		elif raw.startswith("+"):
			added.append(raw[1:])
		else:
			flush()
	flush()
	return changes


def overall(changes: list[Change]) -> str:
	if not changes:
		return "unknown"
	return max((c.bump for c in changes), key=lambda b: SEVERITY[b])


def changed_paths(diff: str) -> list[str]:
	paths = []
	for line in diff.splitlines():
		if line.startswith("+++ b/"):
			paths.append(line[6:].strip())
	return paths
