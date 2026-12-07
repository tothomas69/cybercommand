from cybernet.collectors.devices import NodeExporterReader, parse_prometheus_text

from .test_devices_media import SCRAPE_1

FOLDERS = """# TYPE node_directory_size_bytes gauge
node_directory_size_bytes{volume="/mnt/md0",directory="Movies"} 3e12
node_directory_size_bytes{volume="/mnt/md0",directory="TV Shows"} 2e12
node_directory_size_bytes{directory="Say \\"Hi\\" {x}"} 1e9
node_directory_size_scan_timestamp_seconds 1793800000
"""


def test_folder_label_with_quotes_and_braces():
	names = {lb["directory"] for n, lb, _ in parse_prometheus_text(FOLDERS) if lb}
	assert names == {"Movies", "TV Shows", 'Say "Hi" {x}'}


def test_folders_biggest_first_with_share_of_used_space():
	out = NodeExporterReader().read(SCRAPE_1 + FOLDERS, "", 1000)
	# /mnt/md0: 8 TB, 2 TB free -> 6 TB used. Movies is 3 of those 6.
	assert [f["name"] for f in out["folders"]] == ["Movies", "TV Shows", 'Say "Hi" {x}']
	assert out["folders"][0] == {
		"volume": "/mnt/md0",
		"name": "Movies",
		"used_gb": 3000.0,
		"share_pct": 50,
	}
	# A folder from an older scan without a volume label belongs to the storage mount.
	assert out["folders"][2]["volume"] == "/mnt/md0"
	assert out["folders"][1]["share_pct"] == 33
	assert out["folders_ts"] == 1793800000


def test_volumes_skip_system_partitions():
	out = NodeExporterReader().read(SCRAPE_1, "", 1000)
	# "/" is 10 GB (a system partition) and tmpfs is ignored: only the data volume is listed.
	assert out["storages"] == [
		{
			"name": "/mnt/md0",
			"type": "ext4",
			"shared": False,
			"used_pct": 75,
			"used_gb": 6000,
			"size_gb": 8000,
		}
	]
	assert out["folders"] == [] and out["folders_ts"] is None


def test_small_chosen_mount_is_still_listed():
	out = NodeExporterReader().read(SCRAPE_1, "/", 1000)
	assert [v["name"] for v in out["storages"]] == ["/mnt/md0"]
	# Nothing reaches the size floor: fall back to the chosen (largest) mount.
	small = SCRAPE_1.replace("8e12", "8e9").replace("2e12", "2e9")
	assert [v["name"] for v in NodeExporterReader().read(small, "", 1000)["storages"]] == ["/"]


TM_VOLUMES = """node_filesystem_size_bytes{device="/dev/md9",fstype="btrfs",mountpoint="/Volume1"} 16e12
node_filesystem_avail_bytes{device="/dev/md9",fstype="btrfs",mountpoint="/Volume1"} 14e12
node_filesystem_size_bytes{device="/dev/md9",fstype="btrfs",mountpoint="/home"} 16e12
node_filesystem_avail_bytes{device="/dev/md9",fstype="btrfs",mountpoint="/home"} 14e12
node_filesystem_size_bytes{device="/dev/md9",fstype="btrfs",mountpoint="/var/subvols/abc"} 16e12
node_filesystem_avail_bytes{device="/dev/md9",fstype="btrfs",mountpoint="/var/subvols/abc"} 14e12
node_filesystem_size_bytes{device="/dev/md2",fstype="ext4",mountpoint="/Volume2"} 6e12
node_filesystem_avail_bytes{device="/dev/md2",fstype="ext4",mountpoint="/Volume2"} 2e12
node_directory_size_bytes{volume="/Volume2",directory="TV Shows"} 3e12
"""


def test_terramaster_volumes_one_per_device_and_folder_share():
	out = NodeExporterReader().read(TM_VOLUMES, "", 1000)
	assert [v["name"] for v in out["storages"]] == ["/Volume1", "/Volume2"]
	assert out["folders"] == [
		{"volume": "/Volume2", "name": "TV Shows", "used_gb": 3000.0, "share_pct": 75}
	]


# node_exporter's mdadm collector: md2 (RAID 1 behind /Volume2) lost a drive, md9 is healthy.
MD = """node_md_disks{device="md2",state="active"} 1
node_md_disks{device="md2",state="failed"} 0
node_md_disks{device="md2",state="spare"} 0
node_md_disks_required{device="md2"} 2
node_md_state{device="md2",state="active"} 1
node_md_state{device="md2",state="inactive"} 0
node_md_state{device="md2",state="recovering"} 0
node_md_disks{device="md9",state="active"} 2
node_md_disks{device="md9",state="failed"} 0
node_md_disks_required{device="md9"} 2
node_md_state{device="md9",state="active"} 1
"""


def test_md_arrays_are_named_by_their_volume_and_flagged_when_degraded():
	out = NodeExporterReader().read(TM_VOLUMES + MD, "", 1000)
	md2, md9 = out["arrays"]
	assert md2 == {
		"name": "md2",
		"volume": "/Volume2",
		"state": "active",
		"active": 1,
		"required": 2,
		"failed": 0,
		"spare": 0,
		"degraded": True,
	}
	# md9 is mounted as /Volume1 and again under system paths: the volume name wins.
	assert md9["volume"] == "/Volume1" and md9["degraded"] is False


def test_a_failed_member_is_degraded_even_with_enough_active():
	text = MD.replace('state="failed"} 0', 'state="failed"} 1', 1).replace(
		'device="md2",state="active"} 1', 'device="md2",state="active"} 2', 1
	)
	md2 = NodeExporterReader().read(text, "", 1000)["arrays"][0]
	assert (md2["active"], md2["failed"], md2["degraded"]) == (2, 1, True)


def test_no_md_metrics_means_no_arrays():
	assert NodeExporterReader().read(TM_VOLUMES, "", 1000)["arrays"] == []


# ---------- drive health (smartctl_exporter) ----------

from cybernet.collectors.devices import parse_smart  # noqa: E402

# sdd: the bay 4 drive of Nov 2026 (I/O errors, SMART still passed, link at 3 of 6 Gb/s).
SMART = """smartctl_device{device="sda",model_name="WDC WD60EFPX-68C5ZN0",serial_number="WD-WX12AB345678",interface="sat"} 1
smartctl_device_smart_status{device="sda"} 1
smartctl_device_attribute{attribute_name="Reallocated_Sector_Ct",attribute_value_type="raw",device="sda",attribute_id="5"} 0
smartctl_device_attribute{attribute_name="Reallocated_Sector_Ct",attribute_value_type="value",device="sda",attribute_id="5"} 200
smartctl_device_attribute{attribute_name="UDMA_CRC_Error_Count",attribute_value_type="raw",device="sda",attribute_id="199"} 0
smartctl_device_temperature{device="sda",temperature_type="current"} 31
smartctl_device_interface_speed{device="sda",speed_type="current"} 6e+09
smartctl_device_interface_speed{device="sda",speed_type="max"} 6e+09
smartctl_device{device="/dev/sdd",model_name="WDC WD60EFAX-68SHWN0",serial_number="WD-WX21D9876543"} 1
smartctl_device_smart_status{device="/dev/sdd"} 1
smartctl_device_error_log_count{device="/dev/sdd",error_log_type="summary"} 7
smartctl_device_attribute{attribute_name="Current_Pending_Sector",attribute_value_type="raw",device="/dev/sdd",attribute_id="197"} 0
smartctl_device_interface_speed{device="/dev/sdd",speed_type="current"} 3e+09
smartctl_device_interface_speed{device="/dev/sdd",speed_type="max"} 6e+09
"""


def test_parse_smart_one_record_per_drive():
	sda, sdd = parse_smart(SMART)
	assert sda["device"] == "sda" and sda["model"] == "WDC WD60EFPX-68C5ZN0"
	# Only raw attribute values are kept (value 200 is the normalised score).
	assert (sda["reallocated"], sda["crc_errors"], sda["pending"]) == (0, 0, None)
	assert (sda["smart_ok"], sda["temp_c"], sda["link_gbps"], sda["link_max_gbps"]) == (
		True,
		31,
		6.0,
		6.0,
	)
	# /dev/ prefix from older exporters is dropped.
	assert sdd["device"] == "sdd" and sdd["io_errors"] == 7 and sdd["link_gbps"] == 3.0


def test_parse_smart_empty():
	assert parse_smart("") == []


# A TerraMaster TOS layout: Volume5 is ext4 on LVM (vg4-lv4) on md4,
# a RAID 1 that lost a drive (md removed it, so it isn't even counted as failed).
TM_LVM = """node_filesystem_size_bytes{device="/dev/mapper/vg4-lv4",fstype="ext4",mountpoint="/Volume5"} 5.94e12
node_filesystem_avail_bytes{device="/dev/mapper/vg4-lv4",fstype="ext4",mountpoint="/Volume5"} 5.87e12
node_md_disks{device="md4",state="active"} 1
node_md_disks{device="md4",state="failed"} 0
node_md_disks{device="md4",state="spare"} 0
node_md_disks_required{device="md4"} 2
node_md_state{device="md4",state="active"} 1
node_md_state{device="md4",state="recovering"} 0
"""


def test_lvm_volume_is_named_from_the_sidecar_mapping():
	from cybernet.collectors.health import _array_issue

	without = NodeExporterReader().read(TM_LVM, "", 1000)["arrays"][0]
	assert without["degraded"] and without["volume"] is None  # md4 alone can't be placed
	mapping = 'node_md_volume_info{md="md4",dm_name="vg4-lv4"} 1\n'
	arr = NodeExporterReader().read(TM_LVM + mapping, "", 1000)["arrays"][0]
	assert arr["volume"] == "/Volume5" and arr["degraded"]
	issues = {}
	_array_issue(lambda k, lvl, src, msg, **x: issues.update({k: (lvl, msg)}), "NAS", arr)
	level, msg = issues["raid:NAS:md4"]
	assert level == "alert" and "/Volume5 (md4) is degraded: 1 of 2 drives active" in msg
