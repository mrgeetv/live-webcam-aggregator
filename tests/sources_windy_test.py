import json
import logging
import re
from typing import TYPE_CHECKING, override

from webcam_aggregator.sources.page_cache import PageCache
from webcam_aggregator.sources.windy import WindySource
from webcam_aggregator.store import Store

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest

    from webcam_aggregator.store import Tx

_NEARBY = re.compile(r"nearby=(-?[\d.]+),(-?[\d.]+).*offset=(\d+)")
_STREAM = re.compile(r"/webcams/stream/(\d+)$")
_DAY = 86400

# three cams somewhere on the grid: one live feratel embed, one live direct m3u8,
# one not-live stub. total=3 fits one page, so no pagination requests happen.
_CAMS: list[dict[str, object]] = [
    {
        "id": 101,
        "title": "Innsbruck: Bergisel",
        "location": {"city": "Innsbruck", "country": "Austria"},
    },
    {
        "id": 202,
        "title": "Malibu Pier",
        "location": {"city": "Malibu", "country": "United States"},
    },
    {
        "id": 303,
        "title": "Quiet Meadow",
        "location": {"city": "Nowhere", "country": "Nowhere"},
    },
]
_FERATEL = "https://webtv.feratel.com/webtv/?cam=5751"
_MALIBU = "https://wzmedia.dot.ca.gov/D7/malibu.stream/playlist.m3u8"

_PAD = "<!-- " + "x" * 300 + " -->"  # push live pages past the stub-size floor
_PAGES = {
    101: (
        _PAD + '<iframe src="https://webtv.feratel.com/webtv/'
        '?cam&#x3D;5751&amp;lg&#x3D;en"></iframe>'
    ),
    202: (
        _PAD + '<iframe src="https://wzmedia.dot.ca.gov/D7/malibu.stream'
        '/playlist.m3u8"></iframe>'
    ),
    # the "not available" stub: 200 but tiny, must be treated as not live
    303: (
        "<div>Sorry. The live stream for this webcam is currently not available.</div>"
    ),
}


class _Clock:
    now: float

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class _FakeFetch:
    """The list API serves `cams` from one grid point, the rest of the world empty."""

    cams: list[dict[str, object]]
    fail_one: bool
    stream_fetches: list[int]
    list_fetches: int

    def __init__(
        self, cams: list[dict[str, object]] | None = None, *, fail_one: bool = False
    ) -> None:
        self.cams = _CAMS if cams is None else cams
        self.fail_one = fail_one
        self.stream_fetches = []
        self.list_fetches = 0

    def get(self, url: str, _timeout: float = 20.0) -> str | None:
        sm = _STREAM.search(url)
        if sm:
            cid = int(sm.group(1))
            self.stream_fetches.append(cid)
            return _PAGES.get(cid)
        if _NEARBY.search(url):
            self.list_fetches += 1
            if self.list_fetches == 1:
                return json.dumps({"cams": self.cams, "total": len(self.cams)})
            if self.fail_one and self.list_fetches == 2:
                return None
            return json.dumps({"cams": [], "total": 0})
        return None


def _windy(fetch: _FakeFetch, db: Path, clock: _Clock) -> WindySource:
    """Return a windy source on the page cache, its store opened afresh (a restart)."""
    return WindySource(fetch, pages=PageCache(Store(db), "windy", clock=clock))


def _targets(src: WindySource) -> set[str]:
    return {c.target_url for c in src.discover()}


def test_windy_enumerates_probes_and_extracts_provider_embeds(tmp_path: Path) -> None:
    fetch = _FakeFetch()
    src = _windy(fetch, tmp_path / "s.db", _Clock())
    cands = {c.target_url: c for c in src.discover()}

    # the two live cams yield their provider embeds; the stub page yields nothing
    assert set(cands) == {_FERATEL, _MALIBU}
    assert sorted(fetch.stream_fetches) == [101, 202, 303]
    feratel, hls = cands[_FERATEL], cands[_MALIBU]

    # entity-encoded iframe src decoded, shared predisc keys assigned -> dedup
    # against the first-party sources does real work
    assert feratel.predisc_key == "feratel:5751"
    assert (hls.predisc_key or "").startswith("hls:")
    assert feratel.title == "Innsbruck: Bergisel — Austria"
    # the city is already in the title, so only the country gets appended
    assert hls.title == "Malibu Pier — United States"
    for c in cands.values():
        assert c.source == "windy"
        assert c.category is None


def test_windy_restart_reuses_the_stored_index_and_records(tmp_path: Path) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))

    clock.now += _DAY
    fetch = _FakeFetch()
    # a restart: a new source on the same DB scans nothing and fetches nothing
    cams = {c.target_url: c.title for c in _windy(fetch, db, clock).discover()}
    assert cams == {
        _FERATEL: "Innsbruck: Bergisel — Austria",
        _MALIBU: "Malibu Pier — United States",
    }
    assert fetch.list_fetches == 0
    assert fetch.stream_fetches == []


def test_windy_saves_a_listed_title_holding_a_lone_surrogate(tmp_path: Path) -> None:
    # valid JSON, but no UTF-8: the title is stored with a replacement character
    odd = [{**_CAMS[0], "title": "Bergisel \ud83d"}, *_CAMS[1:]]
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(odd), db, clock))

    clock.now += _DAY
    fetch = _FakeFetch(odd)
    titles = {c.target_url: c.title for c in _windy(fetch, db, clock).discover()}
    assert fetch.list_fetches == 0
    assert titles[_FERATEL] == "Bergisel \ufffd — Innsbruck, Austria"


def test_windy_holds_a_scan_the_store_cant_save_until_it_is_due(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = Store.write

    def full_disk(
        self: Store,
        label: str,
        fn: Callable[[Tx], None],
        *,
        key: str | None = None,
        quiet: bool = False,
    ) -> bool:
        if "page listing" in label:
            return False
        return write(self, label, fn, key=key, quiet=quiet)

    monkeypatch.setattr(Store, "write", full_disk)
    db, clock = tmp_path / "s.db", _Clock()
    fetch = _FakeFetch()
    src = _windy(fetch, db, clock)
    caplog.set_level(logging.INFO)
    _targets(src)
    assert "not saved, so held in memory; due again in 7.0 days" in caplog.text
    scanned = fetch.list_fetches

    clock.now += _DAY
    assert _targets(src) == {_FERATEL, _MALIBU}
    assert fetch.list_fetches == scanned


def test_windy_says_whether_it_scanned_the_grid_or_reused_its_index(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    caplog.set_level(logging.INFO)
    _targets(_windy(_FakeFetch(), db, clock))
    assert "windy: grid scan listed 3 cams; due again in 7.0 days" in caplog.text

    caplog.clear()
    clock.now += _DAY
    _targets(_windy(_FakeFetch(), db, clock))
    assert "windy: stored index of 3 cams; rescan due in 6.0 days" in caplog.text


def test_windy_refetches_every_stream_page_once_due(tmp_path: Path) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))

    clock.now += 7 * _DAY + 1  # every record due; the index is 7 days old too
    fetch = _FakeFetch()
    _targets(_windy(fetch, db, clock))
    assert fetch.list_fetches > 0
    assert sorted(fetch.stream_fetches) == [101, 202, 303]


def test_windy_rescans_the_grid_only_once_the_index_is_a_week_old(
    tmp_path: Path,
) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))

    clock.now += 6.9 * _DAY
    fetch = _FakeFetch()
    _targets(_windy(fetch, db, clock))
    assert fetch.list_fetches == 0

    clock.now += 0.2 * _DAY
    fetch = _FakeFetch()
    _targets(_windy(fetch, db, clock))
    assert fetch.list_fetches > 0


def test_windy_drops_a_delisted_cam_only_after_a_complete_scan(
    tmp_path: Path,
) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))
    without_malibu = [c for c in _CAMS if c["id"] != 202]

    # a scan with a failed list fetch may have missed it: its record still serves
    clock.now += 7 * _DAY + 1
    partial = _windy(_FakeFetch(without_malibu, fail_one=True), db, clock)
    assert _MALIBU in _targets(partial)

    # and an incomplete scan is retried a day later, not a week
    clock.now += _DAY + 1
    complete = _windy(_FakeFetch(without_malibu), db, clock)
    assert _targets(complete) == {_FERATEL}


def test_windy_keeps_its_index_when_a_scan_comes_back_near_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))

    # every list call answers, but with nothing: a soft block, not a delisting
    clock.now += 7 * _DAY + 1
    assert _targets(_windy(_FakeFetch([]), db, clock)) == {_FERATEL, _MALIBU}
    assert "windy: grid scan listed 0 cams, under half the 3 stored" in caplog.text

    # and the stored index is due again a day later
    clock.now += 0.9 * _DAY
    fetch = _FakeFetch()
    _targets(_windy(fetch, db, clock))
    assert fetch.list_fetches == 0
    clock.now += 0.2 * _DAY
    fetch = _FakeFetch()
    _targets(_windy(fetch, db, clock))
    assert fetch.list_fetches > 0


def test_windy_drops_what_a_scan_left_out_once_it_comes_back_small_twice(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))
    only_feratel = _CAMS[:1]

    clock.now += 7 * _DAY + 1
    assert _targets(_windy(_FakeFetch(only_feratel), db, clock)) == {
        _FERATEL,
        _MALIBU,
    }

    clock.now += _DAY + 1
    assert _targets(_windy(_FakeFetch(only_feratel), db, clock)) == {_FERATEL}
    assert "2 scans in a row; dropping the 2 cams it no longer lists" in caplog.text
    clock.now += _DAY
    assert _targets(_windy(_FakeFetch(), db, clock)) == {_FERATEL}


def test_windy_keeps_what_two_small_scans_left_out_with_a_full_one_between(
    tmp_path: Path,
) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))
    for cams in (_CAMS[:1], _CAMS, _CAMS[:1]):
        clock.now += 7 * _DAY + 1
        assert _targets(_windy(_FakeFetch(cams), db, clock)) == {_FERATEL, _MALIBU}


def test_windy_reads_every_grid_point_even_when_a_scan_outgrows_its_ceiling(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class _DenseEverywhere(_FakeFetch):
        @override
        def get(self, url: str, _timeout: float = 20.0) -> str | None:
            body = super().get(url, _timeout)  # counts the list call
            m = _NEARBY.search(url)
            if not m:
                return body
            # the grid's top row, the last points a scan reaches
            here = float(m[1]) > 69 and m[3] == "0"
            return json.dumps({"cams": [_CAMS[1]] if here else [], "total": 4500})

    fetch = _DenseEverywhere()
    assert _targets(_windy(fetch, tmp_path / "s.db", _Clock())) == {_MALIBU}
    assert fetch.list_fetches == 12000
    assert "grid scan needed 686520 list calls, over its ceiling of 12000" in (
        caplog.text
    )


def test_windy_retries_a_scan_cut_short_by_the_request_ceiling_a_day_later(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class _Dense(_FakeFetch):
        @override
        def get(self, url: str, _timeout: float = 20.0) -> str | None:
            body = super().get(url, _timeout)
            if body is None or not _NEARBY.search(url):
                return body
            # every circle claims more cams than the ceiling lets the scan page through
            return json.dumps({"cams": json.loads(body)["cams"], "total": 4500})

    db, clock = tmp_path / "s.db", _Clock()
    assert _targets(_windy(_Dense(), db, clock)) == {_FERATEL, _MALIBU}
    assert "list calls, over its ceiling of 12000" in caplog.text

    clock.now += 0.9 * _DAY
    fetch = _Dense()
    _targets(_windy(fetch, db, clock))
    assert fetch.list_fetches == 0
    clock.now += 0.2 * _DAY
    _targets(_windy(fetch, db, clock))
    assert fetch.list_fetches > 0


def test_windy_refetches_a_stream_page_whose_cam_failed_liveness(
    tmp_path: Path,
) -> None:
    db, clock = tmp_path / "s.db", _Clock()
    _targets(_windy(_FakeFetch(), db, clock))

    clock.now += _DAY
    src = _windy(_FakeFetch(), db, clock)
    _targets(src)
    src.evict({_MALIBU}, set())

    fetch = _FakeFetch()
    assert _targets(_windy(fetch, db, clock)) == {_FERATEL, _MALIBU}
    assert fetch.stream_fetches == [202]


def test_windy_budget_caps_stream_page_fetches(tmp_path: Path) -> None:
    fetch = _FakeFetch()
    src = _windy(fetch, tmp_path / "s.db", _Clock())
    assert src.budget == 3000
    src.budget = 1
    _targets(src)
    assert len(fetch.stream_fetches) == 1


def test_windy_paginates_a_dense_circle(tmp_path: Path) -> None:
    class _Paged(_FakeFetch):
        def __init__(self) -> None:
            super().__init__()
            self.offsets: list[str] = []
            self._done: bool = False

        @override
        def get(self, url: str, _timeout: float = 20.0) -> str | None:
            if _STREAM.search(url):
                return _PAD + '<iframe src="https://cdn/x.m3u8"></iframe>'
            m = _NEARBY.search(url)
            if m:
                off = m.group(3)
                if not self._done:
                    self._done = True  # one populated circle, rest empty
                    self.offsets.append(off)
                    cams = [
                        {"id": 1000 + i, "title": f"c{i}", "location": {}}
                        for i in range(int(off), int(off) + 25)
                    ]
                    return json.dumps({"cams": cams, "total": 60})
                if off != "0":
                    self.offsets.append(off)
                    return json.dumps({"cams": [], "total": 60})
                return json.dumps({"cams": [], "total": 0})
            return None

    f = _Paged()
    _targets(_windy(f, tmp_path / "s.db", _Clock()))
    # offset 0 plus the two extra pages (25, 50) for a 60-cam circle
    assert "25" in f.offsets
    assert "50" in f.offsets


def test_windy_survives_dead_api(tmp_path: Path) -> None:
    class _Dead(_FakeFetch):
        @override
        def get(self, url: str, _timeout: float = 20.0) -> str | None:
            return None

    assert _targets(_windy(_Dead(), tmp_path / "s.db", _Clock())) == set()


def test_windy_takes_no_more_cams_from_a_list_call_than_it_asked_for(
    tmp_path: Path,
) -> None:
    cams: list[dict[str, object]] = [
        {"id": 1000 + i, "title": f"c{i}", "location": {}} for i in range(40)
    ]
    f = _FakeFetch(cams)
    _targets(_windy(f, tmp_path / "s.db", _Clock()))
    assert sorted(f.stream_fetches) == [1000 + i for i in range(25)]
