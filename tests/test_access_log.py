import logging

from cybernet.main import AccessQueryFilter


def record(path: str) -> logging.LogRecord:
	return logging.LogRecord(
		"uvicorn.access",
		logging.INFO,
		__file__,
		1,
		'%s - "%s %s HTTP/%s" %d',
		("1.2.3.4:5", "GET", path, "1.1", 200),
		None,
	)


def test_callback_query_is_redacted() -> None:
	r = record("/api/graph/callback?code=SECRET&state=abc")
	assert AccessQueryFilter().filter(r)
	assert "SECRET" not in r.getMessage()
	assert "/api/graph/callback?[redacted]" in r.getMessage()


def test_other_paths_untouched() -> None:
	for path in ("/api/status?x=1", "/api/graph/callback", "/api/graph/callbackx?code=1"):
		r = record(path)
		assert AccessQueryFilter().filter(r)
		assert path in r.getMessage()
