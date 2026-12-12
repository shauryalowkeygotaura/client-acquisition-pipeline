

def test_overpass_falls_through_chain_to_working_mirror(monkeypatch):
    """Main 502s, first mirror serves HTML, second mirror answers: leads come back."""
    from modules import osm_scraper as osm
    monkeypatch.setattr(osm, "OVERPASS_MIRRORS", ["https://m1.example/api", "https://m2.example/api"])
    monkeypatch.setattr(osm, "_SLEEP_BETWEEN_QUERIES_S", 0)
    monkeypatch.setattr(osm, "_RETRY_MAIN_AFTER_S", 0)
    calls = []

    def fake(url, data):
        calls.append(url)
        if url == "https://m2.example/api":
            return [{"id": 1}]
        raise RuntimeError("boom")
    monkeypatch.setattr(osm, "_post_once", fake)
    assert osm._post_overpass("q") == [{"id": 1}]
    assert calls == [osm.OVERPASS_URL, "https://m1.example/api", "https://m2.example/api"]


def test_overpass_all_fail_raises_last_error_after_retrying_main(monkeypatch):
    from modules import osm_scraper as osm
    import pytest
    monkeypatch.setattr(osm, "OVERPASS_MIRRORS", ["https://m1.example/api"])
    monkeypatch.setattr(osm, "_SLEEP_BETWEEN_QUERIES_S", 0)
    monkeypatch.setattr(osm, "_RETRY_MAIN_AFTER_S", 0)
    calls = []

    def fake(url, data):
        calls.append(url)
        raise RuntimeError(f"fail {len(calls)}")
    monkeypatch.setattr(osm, "_post_once", fake)
    with pytest.raises(RuntimeError, match="fail 3"):
        osm._post_overpass("q")
    assert calls == [osm.OVERPASS_URL, "https://m1.example/api", osm.OVERPASS_URL]
