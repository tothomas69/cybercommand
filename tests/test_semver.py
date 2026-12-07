from cybernet.semver import analyze_diff, changed_paths, classify, overall

COMPOSE_MINOR = """\
diff --git a/core/monitoring/docker-compose.yml b/core/monitoring/docker-compose.yml
--- a/core/monitoring/docker-compose.yml
+++ b/core/monitoring/docker-compose.yml
@@ -3,7 +3,7 @@ services:
   prometheus:
-    image: prom/prometheus:v3.14.0
+    image: prom/prometheus:v3.15.0
     container_name: prometheus
"""

DIGEST_ONLY = (
	"""\
+++ b/core/monitoring/docker-compose.yml
@@ -10,1 +10,1 @@
-    image: gcr.io/cadvisor/cadvisor:v0.52.1@sha256:"""
	+ "a" * 64
	+ """
+    image: gcr.io/cadvisor/cadvisor:v0.52.1@sha256:"""
	+ "b" * 64
	+ """
"""
)

MAJOR_SINGLE = """\
+++ b/core/renovate/docker-compose.yml
@@ -1,1 +1,1 @@
-    image: renovate/renovate:44
+    image: renovate/renovate:45
"""


def test_classify_basic():
	assert classify("1.2.3", "1.2.4") == "patch"
	assert classify("1.2.3", "1.3.0") == "minor"
	assert classify("1.2.3", "2.0.0") == "major"
	assert classify("v3.14.0", "v3.15.0") == "minor"
	assert classify("44", "45") == "major"
	assert classify("44.1", "44.2") == "minor"


def test_classify_zero_minor_and_downgrade():
	assert classify("0.4.1", "0.5.0") == "major"
	assert classify("0.4.1", "0.5.0", zero_minor_is_major=False) == "minor"
	assert classify("2.0.0", "1.9.9") == "unknown"


def test_classify_suffix_variants():
	assert classify("4.0.15-ls250", "4.0.16-ls251") == "patch"
	assert classify("1.25-alpine", "1.25-debian") == "unknown"
	assert classify("latest", "1.0") == "unknown"


def test_analyze_compose_minor():
	changes = analyze_diff(COMPOSE_MINOR)
	assert overall(changes) == "minor"
	assert changes[0].old == "v3.14.0" and changes[0].new == "v3.15.0"
	assert changed_paths(COMPOSE_MINOR) == ["core/monitoring/docker-compose.yml"]


def test_analyze_digest_only():
	assert overall(analyze_diff(DIGEST_ONLY)) == "digest"


def test_analyze_major_single_number():
	assert overall(analyze_diff(MAJOR_SINGLE)) == "major"


def test_unpaired_added_line_is_unknown():
	diff = "+++ b/x.yml\n@@ -1,0 +1,1 @@\n+    image: evil/new:1.0.0\n"
	assert overall(analyze_diff(diff)) == "unknown"


def test_worst_bump_wins_across_hunks():
	assert overall(analyze_diff(COMPOSE_MINOR + MAJOR_SINGLE)) == "major"


def test_empty_diff_is_unknown():
	assert overall(analyze_diff("")) == "unknown"


def test_linuxserver_build_hash_is_noise():
	assert classify("1.43.5.11029-6bf8af3f0-ls329", "1.43.5.11079-b3b13e506-ls330") == "patch"
	assert classify("4.0.15-ls250", "4.1.0-ls251") == "minor"
