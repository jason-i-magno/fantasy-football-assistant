"""Sleeper client: cache policies, retries, and error messages."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import httpx
import pytest

from ffa.sleeper import (
    BASE_URL,
    PLAYERS_CACHE_FILE,
    SleeperClient,
    SleeperError,
    SleeperNotFound,
    SleeperRateLimited,
    SleeperUnavailable,
    _read_players_cache,
    _write_players_cache,
    filter_players,
)


class Recorder:
    """Scripted transport: records requests and returns queued responses per path."""

    def __init__(self, responses):
        self.responses = responses  # path -> list of (status, json) or single
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        queued = self.responses[request.url.path]
        entry = queued.pop(0) if isinstance(queued, list) else queued
        status, payload = entry if isinstance(entry, tuple) else (200, entry)
        if payload is None:
            # Sleeper answers unknown users with HTTP 200 and a literal `null` body.
            return httpx.Response(status, content=b"null")
        return httpx.Response(status, json=payload)

    def count(self, path):
        return sum(1 for call in self.calls if call == path)


def make_client(tmp_path, responses, **kwargs):
    recorder = Recorder(responses)
    http = httpx.Client(transport=httpx.MockTransport(recorder), base_url=BASE_URL)
    client = SleeperClient(tmp_path, http=http, sleep=lambda _: None, **kwargs)
    return client, recorder


def test_user_lookup_and_once_per_run_cache(tmp_path):
    client, recorder = make_client(tmp_path, {"/v1/user/jason": {"user_id": "42", "display_name": "J"}})
    assert client.user("jason")["user_id"] == "42"
    client.user("jason")
    assert recorder.count("/v1/user/jason") == 1


def test_unknown_user_returns_null_body_not_404(tmp_path):
    client, _ = make_client(tmp_path, {"/v1/user/nope": (200, None)})
    with pytest.raises(SleeperNotFound, match="nope"):
        client.user("nope")


def test_404_names_the_id(tmp_path):
    client, _ = make_client(tmp_path, {"/v1/draft/bad": (404, None)})
    with pytest.raises(SleeperNotFound, match="draft bad"):
        client.draft("bad")


def test_5xx_retries_then_succeeds(tmp_path):
    client, recorder = make_client(
        tmp_path, {"/v1/draft/d1": [(503, None), (500, None), (200, {"draft_id": "d1"})]}
    )
    assert client.draft("d1")["draft_id"] == "d1"
    assert recorder.count("/v1/draft/d1") == 3


def test_5xx_gives_up_after_max_retries(tmp_path):
    client, recorder = make_client(tmp_path, {"/v1/draft/d1": [(500, None)] * 5}, max_retries=2)
    with pytest.raises(SleeperUnavailable, match="HTTP 500"):
        client.draft("d1")
    assert recorder.count("/v1/draft/d1") == 3


def test_rate_limit_raises_immediately_so_the_caller_can_back_off(tmp_path):
    client, recorder = make_client(tmp_path, {"/v1/draft/d1": [(429, None)] * 3})
    with pytest.raises(SleeperRateLimited):
        client.draft("d1")
    assert recorder.count("/v1/draft/d1") == 1  # no retry storm against a rate limit


def test_transport_errors_retry(tmp_path):
    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, json=[{"pick_no": 1}])

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url=BASE_URL)
    client = SleeperClient(tmp_path, http=http, sleep=lambda _: None)
    assert client.picks("d1") == [{"pick_no": 1}]
    assert attempts["n"] == 3


def test_draft_cache_refreshes_on_pick_count_change_and_ttl(tmp_path):
    now = {"t": 1000.0}
    client, recorder = make_client(
        tmp_path, {"/v1/draft/d1": [(200, {"draft_id": "d1", "last_picked": n}) for n in range(5)]},
        clock=lambda: now["t"],
    )
    client.draft("d1", pick_count=3)
    client.draft("d1", pick_count=3)
    assert recorder.count("/v1/draft/d1") == 1  # inside the TTL, same pick count
    client.draft("d1", pick_count=4)
    assert recorder.count("/v1/draft/d1") == 2  # a pick landed: refetch for a fresh clock
    now["t"] += 31
    client.draft("d1", pick_count=4)
    assert recorder.count("/v1/draft/d1") == 3  # TTL expired


def test_unusable_draft_payload_is_not_cached(tmp_path):
    """A dict-shaped error body must not be served from cache for the next 30 seconds."""
    client, recorder = make_client(
        tmp_path, {"/v1/draft/d1": [(200, {"error": "nope"}), (200, {"draft_id": "d1"})]}
    )
    with pytest.raises(SleeperError):
        client.draft("d1", pick_count=1)
    assert client.draft("d1", pick_count=1)["draft_id"] == "d1"
    assert recorder.count("/v1/draft/d1") == 2


def test_picks_are_never_cached(tmp_path):
    client, recorder = make_client(tmp_path, {"/v1/draft/d1/picks": [(200, [])] * 3})
    client.picks("d1")
    client.picks("d1")
    assert recorder.count("/v1/draft/d1/picks") == 2


def test_traded_picks_refetch_only_when_the_pick_count_changes(tmp_path):
    client, recorder = make_client(tmp_path, {"/v1/draft/d1/traded_picks": [(200, [])] * 3})
    client.traded_picks("d1", pick_count=5)
    client.traded_picks("d1", pick_count=5)
    assert recorder.count("/v1/draft/d1/traded_picks") == 1
    client.traded_picks("d1", pick_count=6)
    assert recorder.count("/v1/draft/d1/traded_picks") == 2


# -- player map ----------------------------------------------------------------------

RAW_PLAYERS = {
    "1": {"player_id": "1", "position": "RB", "fantasy_positions": ["RB"], "active": True,
          "search_rank": 5, "team": "SF", "full_name": "Back One", "espn_id": 77,
          "hashtag": "#BackOne-NFL-SF-1", "practice_participation": None},
    "2": {"player_id": "2", "position": "OL", "fantasy_positions": ["OL"], "active": True},
    "DET": {"player_id": "DET", "position": "DEF", "fantasy_positions": ["DEF"], "team": "DET",
            "active": True},
}


def test_filter_players_drops_non_fantasy_and_trims_fields():
    filtered = filter_players(RAW_PLAYERS)
    assert set(filtered) == {"1", "DET"}
    assert "hashtag" not in filtered["1"] and "practice_participation" not in filtered["1"]
    assert filtered["1"]["search_rank"] == 5
    # Kept on purpose: ffa/projections.py joins ESPN's feed on it.
    assert filtered["1"]["espn_id"] == 77


def test_players_cached_to_disk_for_the_day(tmp_path):
    client, recorder = make_client(
        tmp_path, {"/v1/players/nfl": [(200, RAW_PLAYERS)] * 3}, today=lambda: date(2026, 9, 15)
    )
    players, stamp = client.players()
    assert stamp == "2026-09-15" and set(players) == {"1", "DET"}
    cached = json.loads((tmp_path / "players_nfl.json").read_text())
    assert cached["date"] == "2026-09-15"

    # A fresh client on the same day reads the disk cache instead of the network.
    client2, recorder2 = make_client(
        tmp_path, {"/v1/players/nfl": [(200, RAW_PLAYERS)]}, today=lambda: date(2026, 9, 15)
    )
    assert client2.players()[0].keys() == players.keys()
    assert recorder2.count("/v1/players/nfl") == 0


def test_players_cache_goes_stale_the_next_day(tmp_path):
    client, _ = make_client(tmp_path, {"/v1/players/nfl": [(200, RAW_PLAYERS)]},
                            today=lambda: date(2026, 9, 15))
    client.players()
    client2, recorder2 = make_client(tmp_path, {"/v1/players/nfl": [(200, RAW_PLAYERS)]},
                                     today=lambda: date(2026, 9, 16))
    assert client2.players()[1] == "2026-09-16"
    assert recorder2.count("/v1/players/nfl") == 1


def test_stale_player_cache_is_used_when_the_refresh_fails(tmp_path):
    client, _ = make_client(tmp_path, {"/v1/players/nfl": [(200, RAW_PLAYERS)]},
                            today=lambda: date(2026, 9, 15))
    client.players()
    client2, _ = make_client(tmp_path, {"/v1/players/nfl": [(500, None)] * 5},
                             today=lambda: date(2026, 9, 16), max_retries=1)
    players, stamp = client2.players()
    assert stamp == "2026-09-15" and set(players) == {"1", "DET"}


def test_player_fetch_failure_without_a_cache_is_fatal(tmp_path):
    client, _ = make_client(tmp_path, {"/v1/players/nfl": [(500, None)] * 5}, max_retries=1)
    with pytest.raises(SleeperError):
        client.players()


def test_league_endpoints_for_waivers_are_fetched_once_per_run(tmp_path):
    client, recorder = make_client(tmp_path, {
        "/v1/league/9/rosters": (200, [{"roster_id": 1, "players": ["1"]}]),
        "/v1/league/9/transactions/7": (200, [{"type": "free_agent", "drops": {"1": 1}}]),
        "/v1/state/nfl": {"season": "2026", "season_type": "regular", "week": 7},
    })
    for _ in range(2):
        assert client.rosters("9")[0]["roster_id"] == 1
        assert client.transactions("9", 7)[0]["type"] == "free_agent"
        assert client.nfl_state()["week"] == 7
    assert recorder.calls == ["/v1/league/9/rosters", "/v1/league/9/transactions/7", "/v1/state/nfl"]


def test_unusable_nfl_state_is_an_error(tmp_path):
    client, _ = make_client(tmp_path, {"/v1/state/nfl": {"week": 7}})
    with pytest.raises(SleeperError, match="NFL state"):
        client.nfl_state()


def test_players_cache_from_an_older_field_set_is_refetched(tmp_path):
    """A cache written before PLAYER_FIELDS grew must not be served with the field missing."""
    (tmp_path / "players_nfl.json").write_text(
        json.dumps({"version": 1, "date": date(2026, 9, 15).isoformat(),
                    "players": {"1": {"player_id": "1", "position": "RB"}}})
    )
    client, recorder = make_client(
        tmp_path, {"/v1/players/nfl": [(200, RAW_PLAYERS)]}, today=lambda: date(2026, 9, 15)
    )
    players, _ = client.players()
    assert recorder.count("/v1/players/nfl") == 1  # the stale schema was ignored
    assert players["1"]["espn_id"] == 77


def test_an_empty_player_map_is_never_kept(tmp_path):
    """Cached, it would leave every player unknown until tomorrow."""
    client, _ = make_client(tmp_path, {"/v1/players/nfl": [(200, {})]})
    with pytest.raises(SleeperError, match="empty"):
        client.players()
    assert not (tmp_path / PLAYERS_CACHE_FILE).exists()


def test_an_empty_player_map_falls_back_to_yesterdays(tmp_path):
    yesterday = {"1": {"player_id": "1", "position": "RB"}}
    _write_players_cache(tmp_path / PLAYERS_CACHE_FILE, "2026-01-01", yesterday)
    client, _ = make_client(tmp_path, {"/v1/players/nfl": [(200, {})]})
    assert client.players() == (yesterday, "2026-01-01")


def test_two_builds_can_refresh_the_player_cache_at_once(tmp_path):
    path, players = tmp_path / PLAYERS_CACHE_FILE, {str(i): {"name": "x" * 40} for i in range(3000)}
    with ThreadPoolExecutor(4) as pool:
        for job in [pool.submit(_write_players_cache, path, "d", players) for _ in range(40)]:
            job.result()  # one shared temporary name raised FileNotFoundError here
    assert _read_players_cache(path) == (players, "d")
    assert [p.name for p in tmp_path.iterdir()] == [PLAYERS_CACHE_FILE]


def test_a_garbled_body_is_retried_like_a_dropped_connection(tmp_path):
    bodies = [httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"junk")),
              httpx.Response(200, json={"season": "2026"})]
    http = httpx.Client(transport=httpx.MockTransport(lambda request: bodies.pop(0)),
                        base_url="https://sleeper.test")
    assert SleeperClient(tmp_path, http=http, sleep=lambda _: None).nfl_state()["season"] == "2026"
