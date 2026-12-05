from axitools.storage import StorageManager


def test_panels_round_trip(tmp_path):
    s = StorageManager(tmp_path)
    assert s.get_panels(1) == []
    s.save_panels(1, [{"name": "rules", "kind": "custom"}])
    assert s.get_panels(1) == [{"name": "rules", "kind": "custom"}]
    assert (tmp_path / "guild_1" / "panels.json").exists()
    assert s.get_panels(2) == []


def test_panels_skips_non_dicts(tmp_path):
    s = StorageManager(tmp_path)
    (tmp_path / "guild_1").mkdir()
    (tmp_path / "guild_1" / "panels.json").write_text('[{"name": "a"}, 3, "x"]')
    assert s.get_panels(1) == [{"name": "a"}]


def test_panel_assets_dir(tmp_path):
    d = StorageManager(tmp_path).panel_assets_dir(5)
    assert d == tmp_path / "guild_5" / "panel_assets" and d.is_dir()
