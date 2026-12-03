import logging

import pytest

from webcam_aggregator import config
from webcam_aggregator.config import (
    _bool_env,  # pyright: ignore[reportPrivateUsage]
)


def test_requires_api_key() -> None:
    with pytest.raises(ValueError, match="YOUTUBE_API_KEY"):
        config.load({})


def test_defaults_and_strip_trailing_slash() -> None:
    c = config.load(
        {"YOUTUBE_API_KEY": "k", "PUBLIC_BASE_URL": "https://cams.example/"}
    )
    assert c.public_base_url == "https://cams.example"
    assert c.source_interval_hours == {}


def test_source_interval_overrides_parsed() -> None:
    c = config.load(
        {"YOUTUBE_API_KEY": "k", "SOURCE_INTERVAL_HOURS": " skyline=48, windy = 0.5 "}
    )
    assert c.source_interval_hours == {"skyline": 48.0, "windy": 0.5}


def test_bad_source_interval_entries_warn_and_are_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # each bad entry is dropped on its own (that source keeps its default); the good
    # entries beside it still apply
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        c = config.load(
            {
                "YOUTUBE_API_KEY": "k",
                "SOURCE_INTERVAL_HOURS": "skyline=48,windy=fast,explore,feratel=0,"
                "hdontap=-2,=3,viewsurf=nan,shareju=inf",
            }
        )
    assert c.source_interval_hours == {"skyline": 48.0}
    for bad in (
        "windy=fast",
        "'explore'",
        "feratel=0",
        "hdontap=-2",
        "'=3'",
        "viewsurf=nan",
        "shareju=inf",
    ):
        assert bad in caplog.text


def test_removed_catalogue_interval_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        config.load({"YOUTUBE_API_KEY": "k", "CATALOGUE_INTERVAL_HOURS": "12"})
    assert "CATALOGUE_INTERVAL_HOURS" in caplog.text
    assert "SOURCE_INTERVAL_HOURS" in caplog.text  # points at its replacement


def test_source_budget_parses_name_count_pairs() -> None:
    c = config.load(
        {"YOUTUBE_API_KEY": "k", "SOURCE_BUDGET": " cxtvlive=120, windy = 3000 "}
    )
    assert c.source_budget == {"cxtvlive": 120, "windy": 3000}


def test_bad_source_budget_entries_warn_and_are_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        c = config.load(
            {
                "YOUTUBE_API_KEY": "k",
                "SOURCE_BUDGET": "cxtvlive=120,windy=lots,skyline=0,feratel=1.5,"
                "hdontap=-2,explore,=3",
            }
        )
    assert c.source_budget == {"cxtvlive": 120}
    for bad in (
        "windy=lots",
        "skyline=0",
        "feratel=1.5",
        "hdontap=-2",
        "'explore'",
        "'=3'",
    ):
        assert bad in caplog.text
    assert "SOURCE_BUDGET" in caplog.text


def test_new_field_defaults() -> None:
    c = config.load({"YOUTUBE_API_KEY": "k"})
    assert c.search_query  # non-empty built-in default
    assert c.log_level == "INFO"
    assert c.proxy_youtube is False
    assert c.max_parallel_sources == 4


def test_new_fields_from_env() -> None:
    c = config.load(
        {
            "YOUTUBE_API_KEY": "k",
            "SEARCH_QUERY": "trains|railway",
            "LOG_LEVEL": "debug",
            "PROXY_YOUTUBE": "true",
            "MAX_PARALLEL_SOURCES": "8",
        }
    )
    assert c.search_query == "trains|railway"
    assert c.log_level == "DEBUG"  # normalised to upper-case
    assert c.proxy_youtube is True
    assert c.max_parallel_sources == 8


def test_exclude_categories_parsed_casefolded() -> None:
    c = config.load(
        {"YOUTUBE_API_KEY": "k", "EXCLUDE_CATEGORIES": "Religion, Sports ,music"}
    )
    assert c.exclude_categories == frozenset({"religion", "sports", "music"})


def test_exclude_categories_default_empty() -> None:
    assert config.load({"YOUTUBE_API_KEY": "k"}).exclude_categories == frozenset()


def test_bad_log_level_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        config.load({"YOUTUBE_API_KEY": "k", "LOG_LEVEL": "VERBOSE"})
    assert "LOG_LEVEL" in caplog.text


def test_bad_proxy_youtube_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        c = config.load({"YOUTUBE_API_KEY": "k", "PROXY_YOUTUBE": "maybe"})
    assert "PROXY_YOUTUBE" in caplog.text
    assert c.proxy_youtube is False  # bad value falls back to the default


def test_bad_max_parallel_sources_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        c = config.load({"YOUTUBE_API_KEY": "k", "MAX_PARALLEL_SOURCES": "lots"})
    assert "MAX_PARALLEL_SOURCES" in caplog.text
    assert c.max_parallel_sources == 4  # bad value falls back to the default


def test_max_parallel_sources_clamped_to_minimum() -> None:
    c = config.load({"YOUTUBE_API_KEY": "k", "MAX_PARALLEL_SOURCES": "0"})
    assert c.max_parallel_sources == 1  # _int_env clamps to the minimum


def test_localhost_public_base_url_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        config.load({"YOUTUBE_API_KEY": "k"})
    assert "PUBLIC_BASE_URL" in caplog.text


def test_non_localhost_public_base_url_no_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        config.load(
            {"YOUTUBE_API_KEY": "k", "PUBLIC_BASE_URL": "https://cams.example.com"}
        )
    assert "PUBLIC_BASE_URL" not in caplog.text


def test_unknown_exclude_category_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        config.load({"YOUTUBE_API_KEY": "k", "EXCLUDE_CATEGORIES": "Relgion"})
    assert "relgion" in caplog.text.lower()


def test_legacy_var_renamed_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        config.load({"YOUTUBE_API_KEY": "k", "EXCLUDED_CATEGORIES": "Sports"})
    # points at the setting to use instead
    assert "EXCLUDED_CATEGORIES" in caplog.text
    assert "EXCLUDE_CATEGORIES" in caplog.text


def test_legacy_var_removed_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        config.load({"YOUTUBE_API_KEY": "k", "MAX_VIDEOS_PER_CYCLE": "500"})
    assert "MAX_VIDEOS_PER_CYCLE" in caplog.text


def test_blank_env_vars_mean_unset_not_invalid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A blank value takes the default silently.

    docker-compose passes `FOO=${FOO:-}` through as an empty string when the var isn't
    in .env, so a blank must not warn about a bad value.
    """
    with caplog.at_level(logging.WARNING, logger="webcam-aggregator.config"):
        c = config.load(
            {
                "YOUTUBE_API_KEY": "k",
                "CATALOGUE_INTERVAL_HOURS": "",
                "SOURCE_INTERVAL_HOURS": "",
                "SOURCE_BUDGET": "",
                "MAX_PARALLEL_SOURCES": "",
                "PROXY_YOUTUBE": "",
                "SEARCH_QUERY": "",
                "EXCLUDE_CATEGORIES": "",
            }
        )
    assert c.source_interval_hours == {}
    assert c.source_budget == {}
    assert c.max_parallel_sources == 4
    assert c.proxy_youtube is False
    assert c.search_query  # falls back to the built-in default
    assert c.exclude_categories == frozenset()
    assert "invalid" not in caplog.text
    assert "CATALOGUE_INTERVAL_HOURS" not in caplog.text  # blank: not "set"


def test_whitespace_only_env_var_also_means_unset() -> None:
    c = config.load({"YOUTUBE_API_KEY": "k", "MAX_PARALLEL_SOURCES": "   "})
    assert c.max_parallel_sources == 4


def test_blank_bool_takes_the_default_not_false() -> None:
    """Blank means UNSET for bools too.

    With PROXY_YOUTUBE defaulting False, "" -> False looks right by coincidence; the
    trap is any future bool defaulting True.
    """
    assert _bool_env({"X": ""}, "X", default=True) is True
    assert _bool_env({"X": "  "}, "X", default=True) is True


def test_youtube_bitrate_cap_is_on_unless_switched_off() -> None:
    assert config.load({"YOUTUBE_API_KEY": "k"}).youtube_bitrate_cap
    off = {"YOUTUBE_API_KEY": "k", "YOUTUBE_BITRATE_CAP": "false"}
    assert not config.load(off).youtube_bitrate_cap
