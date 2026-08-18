from __future__ import annotations

from oss_dashboard.config import Config
from oss_dashboard.events import ItemType, RepoKind
from oss_dashboard.routing import (
    GitHubRef,
    RoutingError,
    RoutingErrorCode,
    TodoText,
    route,
)


def test_bare_number_uses_the_default_repository(config: Config) -> None:
    result = route("#2345", config)
    assert result == GitHubRef("gfx-rs", "wgpu", 2345)


def test_bare_number_without_a_default_is_an_error() -> None:
    empty = Config.defaults()
    result = route("#2345", empty)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.NO_DEFAULT_REPOSITORY


def test_a_token_matches_a_configured_repository_case_insensitively(
    config: Config,
) -> None:
    assert route("WG#2345", config) == GitHubRef("gfx-rs", "wgpu", 2345)
    assert route("na#7", config) == GitHubRef("gfx-rs", "naga", 7)
    assert route("SOLO#7", config) == GitHubRef("connorf", "solo", 7)


def test_an_exact_name_wins_outright() -> None:
    config = Config.defaults()
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED)
    config.add_repository("gfx-rs", "wgpu-native", RepoKind.SHARED)
    assert route("wgpu#1", config) == GitHubRef("gfx-rs", "wgpu", 1)
    assert route("WGPU#1", config) == GitHubRef("gfx-rs", "wgpu", 1)


def test_a_shared_prefix_goes_to_the_closest_name() -> None:
    config = Config.defaults()
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED)
    config.add_repository("gfx-rs", "wgpu-native", RepoKind.SHARED)
    # Both start with "wgp"; wgpu leaves fewer characters unmatched.
    assert route("wgp#1", config) == GitHubRef("gfx-rs", "wgpu", 1)


def test_a_token_falls_back_to_a_subsequence_of_owner_and_name() -> None:
    config = Config.defaults()
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED)
    config.add_repository("connorf", "solo", RepoKind.EXCLUSIVE)
    # No name matches "gfx"; only gfx-rs/wgpu contains it in order.
    assert route("gfx#1", config) == GitHubRef("gfx-rs", "wgpu", 1)


def test_a_name_prefix_beats_a_subsequence() -> None:
    config = Config.defaults()
    config.add_repository("gfx-rs", "naga", RepoKind.SHARED)
    config.add_repository("nagas-org", "tools", RepoKind.SHARED)
    assert route("nag#1", config) == GitHubRef("gfx-rs", "naga", 1)


def test_a_tie_across_repositories_names_the_candidates() -> None:
    config = Config.defaults()
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED)
    config.add_repository("other", "wgsl", RepoKind.SHARED)
    result = route("w#1", config)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.AMBIGUOUS_PREFIX
    assert set(result.candidates) == {"gfx-rs/wgpu", "other/wgsl"}


def test_the_same_name_under_two_owners_is_a_tie() -> None:
    config = Config.defaults()
    config.add_repository("gfx-rs", "naga", RepoKind.SHARED)
    config.add_repository("other-org", "naga", RepoKind.SHARED)
    result = route("naga#1", config)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.AMBIGUOUS_PREFIX
    assert set(result.candidates) == {"gfx-rs/naga", "other-org/naga"}


def test_unmatched_token_is_an_error_not_a_todo(config: Config) -> None:
    result = route("nope#1", config)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.NO_MATCHING_REPOSITORY


def test_out_of_order_characters_do_not_match(config: Config) -> None:
    result = route("upgw#1", config)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.NO_MATCHING_REPOSITORY


def test_exact_owner_name_needs_no_configuration(config: Config) -> None:
    assert route("some-org/some-repo#12", config) == GitHubRef(
        "some-org", "some-repo", 12
    )


def test_malformed_reference_is_an_error(config: Config) -> None:
    for text in ("wg#", "wg#abc", "#", "#12x"):
        result = route(text, config)
        assert isinstance(result, RoutingError), text
        assert result.code is RoutingErrorCode.MALFORMED_REFERENCE, text


def test_multiple_tokens_are_a_todo_even_with_a_hash(config: Config) -> None:
    assert route("look at wg#2345 tomorrow", config) == TodoText(
        "look at wg#2345 tomorrow"
    )
    assert route("ship #1", config) == TodoText("ship #1")


def test_plain_text_is_a_todo(config: Config) -> None:
    assert route("  write the changelog  ", config) == TodoText("write the changelog")


def test_empty_input_is_an_error(config: Config) -> None:
    result = route("   ", config)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.EMPTY_INPUT


def test_github_urls_route_to_a_ref(config: Config) -> None:
    assert route("https://github.com/gfx-rs/wgpu/pull/2345", config) == GitHubRef(
        "gfx-rs", "wgpu", 2345, ItemType.PR
    )
    assert route(
        "https://github.com/gfx-rs/wgpu/issues/99#issuecomment-1", config
    ) == GitHubRef("gfx-rs", "wgpu", 99, ItemType.ISSUE)


def test_unclaimed_urls_are_an_error(config: Config) -> None:
    result = route("https://gitlab.com/a/b/-/issues/1", config)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.UNKNOWN_URL


def test_github_urls_that_are_not_items_are_an_error(config: Config) -> None:
    result = route("https://github.com/gfx-rs/wgpu", config)
    assert isinstance(result, RoutingError)
    assert result.code is RoutingErrorCode.UNKNOWN_URL


def test_routing_follows_the_configured_list(config: Config) -> None:
    assert isinstance(route("solo#1", config), GitHubRef)
    config.remove_repository("connorf", "solo")
    assert isinstance(route("solo#1", config), RoutingError)
