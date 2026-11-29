from dataclasses import replace

from webcam_aggregator.dedup import assign_ids, dedupe
from webcam_aggregator.models import Candidate, stable_id


def _c(
    source: str,
    key: str | None = None,
    *,
    page: str = "p",
    cat: str | None = None,
    title: str = "t",
    angle: str | None = None,
    target: str = "u",
    name_rank: int | None = None,
) -> Candidate:
    return Candidate(
        title=title,
        angle_key=angle,
        category=cat,
        source=source,
        source_page_url=page,
        target_url=target,
        predisc_key=key,
        name_rank=name_rank,
    )


def test_cross_source_yt_dup_merges_with_best_fields() -> None:
    out = dedupe(
        [
            _c("youtube-api", "yt:AAA", cat=None, title="Official Title"),
            _c("cxtvlive", "yt:AAA", page="p2", cat="Beaches", title="slug-name"),
        ]
    )
    assert len(out) == 1
    assert out[0].category == "Beaches"  # scraper category wins
    assert out[0].title == "Official Title"  # youtube title wins for a yt cam


def test_unkeyed_cams_merge_only_on_the_identical_target() -> None:
    """With no merge key, the exact target is the identity: one URL, one stream."""
    out = dedupe(
        [
            _c("airportwebcams", None, page="ajaccio", target="https://yt/@corse/live"),
            _c("airportwebcams", None, page="bastia", target="https://yt/@bastia/live"),
            _c(
                "airportwebcams",
                None,
                page="calvi",
                title="Calvi airport",
                target="https://yt/@corse/live",
            ),
        ]
    )
    assert len(out) == 2
    [corse] = [c for c in out if c.target_url == "https://yt/@corse/live"]
    assert corse.source_page_url == "ajaccio"  # tie on rank: the first copy is the base
    assert corse.title == "Calvi airport"  # the longest title, as for keyed cams


def test_a_repeat_within_one_source_keeps_its_category() -> None:
    """A source listing one stream on two pages merges like two sources would.

    The copy that has a category is the base, so its page fixes the stable id.
    """
    out = dedupe(
        [
            _c("webcamerapl", "hls:x", page="alias", cat=None),
            _c("webcamerapl", "hls:x", page="listed", cat="Beaches"),
        ]
    )
    assert len(out) == 1
    assert out[0].category == "Beaches"
    assert out[0].source_page_url == "listed"


def test_multiangle_distinct_keys_kept() -> None:
    out = dedupe(
        [
            _c("worldcams", "yt:AAA", page="p", angle="0"),
            _c("worldcams", "yt:BBB", page="p", angle="1"),
        ]
    )
    assert len(out) == 2


def test_category_precedence_cxtvlive_over_worldcams() -> None:
    out = dedupe(
        [_c("worldcams", "hls:x", cat="Cities"), _c("cxtvlive", "hls:x", cat="Beaches")]
    )
    assert len(out) == 1
    assert out[0].category == "Beaches"


def test_non_yt_title_uses_longest() -> None:
    out = dedupe(
        [
            _c("worldcams", "hls:x", title="short"),
            _c("cxtvlive", "hls:x", title="a much longer title"),
        ]
    )
    assert out[0].title == "a much longer title"


def test_a_category_we_can_map_beats_one_we_cannot() -> None:
    """An unrecognised slug only lands a cam in "Unmapped Category": take a real one."""
    within = dedupe(
        [
            _c("viewsurf", "hls:x", page="surf", cat="surf-unknown-slug"),
            _c("viewsurf", "hls:x", page="plage", cat="Beaches"),
        ]
    )
    # within one source the mapped copy is also the base, so its page fixes the id
    assert (within[0].category, within[0].source_page_url) == ("Beaches", "plage")
    across = dedupe(
        [
            _c("cxtvlive", "hls:x", cat="surf-unknown-slug"),
            _c("worldcams", "hls:x", cat="Cities"),
        ]
    )
    assert across[0].category == "Cities"  # even over a higher-ranked source


def test_name_rank_picks_the_title_and_the_base_copy() -> None:
    """A source that ranks where it found each copy names the cam from the best one."""
    out = dedupe(
        [
            _c(
                "wt", "yt:A", page="blog", title="a much longer blog title", name_rank=2
            ),
            _c("wt", "yt:A", page="cam-page", title="Barn owls", name_rank=0),
            _c("wt", "yt:A", page="index", title="Owl card", name_rank=1),
        ]
    )
    assert (out[0].title, out[0].source_page_url) == ("Barn owls", "cam-page")


def test_name_rank_counts_only_between_ranked_copies() -> None:
    """A copy with no rank has no say on it: the usual field rules decide."""
    out = dedupe(
        [
            _c("wt", "yt:A", page="cam-page", title="Barn owls", name_rank=0),
            _c("other", "yt:A", page="elsewhere", title="a much longer title"),
        ]
    )
    assert out[0].title == "a much longer title"


def test_ranked_copies_settle_before_meeting_other_sources() -> None:
    """Another source's copy arriving first can't hand the title to a worse-ranked copy.

    The ranked copies reduce to their best one, which then meets the other source's
    copy under the usual rules, whatever order they arrive in.
    """
    wt = [
        _c("wt", "yt:A", page="blog", title="a much longer blog title", name_rank=2),
        _c("wt", "yt:A", page="cam-page", title="Barn owls", name_rank=0),
        _c("wt", "yt:A", page="index", title="Owl card", name_rank=1),
    ]
    camscape = _c("camscape", "yt:A", page="cs", cat="Animals", title="Owl cam")
    for copies in ([camscape, *wt], [camscape, *reversed(wt)], [*wt, camscape]):
        assert dedupe(copies)[0].title == "Barn owls"


def test_a_merged_cam_keeps_its_id_when_the_copy_it_came_from_leaves() -> None:
    worldcams = _c("worldcams", "yt:AAA", page="https://worldcams/a")
    youtube = _c("youtube-api", "yt:AAA", page="https://youtube/a")
    both = [youtube, worldcams]
    ids, aliases = assign_ids(both, dedupe(both), {})

    alone = [youtube]
    assert assign_ids(alone, dedupe(alone), aliases)[0] == ids


def test_a_new_cam_takes_its_merged_copy_id() -> None:
    cams = [_c("explore", "hls:x", page="https://explore/x")]
    assert assign_ids(cams, dedupe(cams), {})[0] == [stable_id(cams[0])]


def test_a_cam_split_in_two_leaves_the_id_with_the_copy_it_came_from() -> None:
    a = _c("worldcams", "yt:AAA", page="https://worldcams/a")
    b = _c("youtube-api", "yt:AAA", page="https://youtube/a")
    _, aliases = assign_ids([a, b], dedupe([a, b]), {})
    (served,) = set(aliases.values())

    b_alone = replace(b, predisc_key="yt:BBB")
    split = [b_alone, a]
    ids = assign_ids(split, dedupe(split), aliases)[0]
    origin = a if stable_id(a) == served else b_alone
    other = b_alone if origin is a else a
    assert dict(zip([c.source for c in dedupe(split)], ids, strict=True)) == {
        origin.source: served,
        other.source: stable_id(other),
    }


def test_two_cams_never_share_an_id() -> None:
    a = _c("youtube-api", "yt:AAA", page="https://youtube/a")
    x = _c("worldcams", "yt:AAA", page="https://worldcams/x")
    _, aliases = assign_ids([a, x], dedupe([a, x]), {})
    _, aliases = assign_ids([a], dedupe([a]), aliases)

    x_moved = replace(x, predisc_key="yt:XXX")
    both = [a, x_moved]
    ids = assign_ids(both, dedupe(both), aliases)[0]
    assert len(set(ids)) == 2


def test_a_cam_keeps_its_page_id_across_a_broadcast_restart() -> None:
    youtube = _c("youtube-api", "yt:OLD", page="https://youtube/old")
    page = _c("worldcams", "yt:OLD", page="https://worldcams/a")
    _, aliases = assign_ids([youtube, page], dedupe([youtube, page]), {})
    (served,) = set(aliases.values())
    assert served == stable_id(page)

    # youtube-api finds the new broadcast a refresh before worldcams does
    new = _c("youtube-api", "yt:NEW", page="https://youtube/new")
    _, aliases = assign_ids([new, page], dedupe([new, page]), aliases)
    moved = replace(page, predisc_key="yt:NEW")
    ids = assign_ids([new, moved], dedupe([new, moved]), aliases)[0]
    assert ids == [served]
