"""Prometheus targets, NVR cameras/disk, *arr disks and Kea pools become issues."""

from cybernet.collectors import health

from .conftest import set_cfg

NOW = 1_800_000_000.0


def run(app, sources, fail_since=None, now=NOW):
	fs = {} if fail_since is None else fail_since
	out = health.platform_issues(None, None, sources, fs, 180, now, app.config)
	return out, fs


def src(**data):
	return {k: {"ok": 1, "data": v} for k, v in data.items()}


def test_down_prometheus_target_warns_after_grace(app):
	s = src(prometheus={"down_targets": [{"job": "node", "instance": "arrstack:9100"}]})
	out, fs = run(app, s)
	assert out == {}
	out, _ = run(app, s, fs, NOW + 300)
	assert out["target:node:arrstack:9100"]["level"] == "warn"


def test_nvr_camera_offline_and_disk_unmounted(app):
	set_cfg(app, "reolink", enabled=True)
	s = src(
		reolink={
			"cameras": [
				{"channel": 2, "name": "Deck", "online": False},
				{"channel": 3, "name": "Side yard", "online": True},
			],
			"hdd": [{"available": False, "used_pct": 99.3}],
		}
	)
	out, fs = run(app, s)
	assert out["nvr-hdd:0"]["level"] == "alert"  # no grace: nothing records
	assert "camera:2" not in out
	out, _ = run(app, s, fs, NOW + 600)
	assert "Deck has been offline for 10 min" in out["camera:2"]["message"]
	assert "camera:3" not in out


def test_arr_disk_levels_and_small_mounts_ignored(app):
	s = src(
		media={
			"tv": {
				"disks": [
					{"path": "/tv", "free_gb": 400, "total_gb": 4000},
					{"path": "/config", "free_gb": 1, "total_gb": 20},
				]
			},
			"movie": {"disks": [{"path": "/movies", "free_gb": 100, "total_gb": 4000}]},
		}
	)
	out, _ = run(app, s)
	assert out["arr-disk:tv:/tv"]["level"] == "warn"  # 90 %
	assert out["arr-disk:movie:/movies"]["level"] == "alert"  # 98 %
	assert not any("/config" in k for k in out)


def test_dhcp_pool_levels(app):
	s = src(
		kea={
			"subnets": {
				"1": {"assigned": 90, "total": 100},
				"2": {"assigned": 99, "total": 100},
				"3": {"assigned": 10, "total": 100},
			}
		}
	)
	out, _ = run(app, s)
	assert out["dhcp-pool:1"]["level"] == "warn"
	assert out["dhcp-pool:2"]["level"] == "alert"
	assert "dhcp-pool:3" not in out
