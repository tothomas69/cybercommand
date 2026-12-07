def test_close_leaves_an_empty_wal(tmp_path):
	from cybernet.store import Store

	st = Store(tmp_path / "c.db")
	st.put("k", {"v": 1})
	st.close()
	wal = tmp_path / "c.db-wal"
	assert not wal.exists() or wal.stat().st_size == 0
	assert Store(tmp_path / "c.db").get("k") == {"v": 1}
