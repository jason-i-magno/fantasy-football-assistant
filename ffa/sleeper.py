"""Thin Sleeper API client with an explicit cache policy per endpoint.

| Endpoint                       | Policy                                                      |
|--------------------------------|-------------------------------------------------------------|
| /user/<username>               | once per run                                                |
| /league/<id>, /users, /drafts  | once per run                                                |
| /league/<id>/rosters           | once per run                                                |
| /league/<id>/transactions/<wk> | once per run                                                |
| /state/nfl                     | once per run                                                |
| /draft/<id>                    | every DRAFT_REFRESH_SECONDS, and again whenever the pick    |
|                                | count changes so `last_picked` (the clock) is never stale   |
| /draft/<id>/picks              | never cached; fetched on every poll                         |
| /draft/<id>/traded_picks       | once, then again whenever the pick count changes            |
| /players/nfl?active=true       | once per calendar day on disk; never refetched mid-run      |
| /league/<id>/matchups/<week>   | once per run                                                |
| /projections/nfl/<season>/<wk> | once per run (weekly projections; see PROJECTIONS_URL)      |
| /projections/nfl/<season>      | once per run (season totals, for the staleness check)       |

Errors: 5xx and network failures retry with exponential backoff. A 429 raises
`SleeperRateLimited` immediately so the caller can back off hard without freezing the live
UI. A 404 raises `SleeperNotFound` naming the ID.
"""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from . import __version__
from .files import write_atomic
from .models import FANTASY_POSITIONS

log = logging.getLogger(__name__)

BASE_URL = "https://api.sleeper.app/v1"
# Projections live outside /v1 and are undocumented. One row per player per week, each
# tagged `company` -- in practice always "rotowire", Sleeper's single projection source.
PROJECTIONS_URL = "https://api.sleeper.app/projections/nfl"
PROJECTION_POSITIONS = ("QB", "RB", "WR", "TE", "K", "DEF")
DRAFT_REFRESH_SECONDS = 30.0
PLAYERS_CACHE_FILE = "players_nfl.json"
# Fields kept from each /players/nfl entry; the other ~40 ID/bio fields are dropped.
PLAYER_FIELDS = (
    "player_id", "first_name", "last_name", "full_name", "position", "fantasy_positions",
    "team", "search_rank", "active", "status", "injury_status", "injury_body_part",
    "age", "years_exp", "depth_chart_position", "depth_chart_order", "number", "news_updated",
    # `espn_id` is the join key for ESPN's projection feed (ffa/projections.py). Sleeper
    # fills it for only a minority of players, so that join falls back to name and team.
    "espn_id",
)
# Bumped whenever PLAYER_FIELDS changes: the cache is keyed by date, so without this a
# trimmed copy written earlier the same day would be served missing the new field.
PLAYERS_CACHE_VERSION = 2


class SleeperError(Exception):
    """Any failure talking to Sleeper."""


class SleeperNotFound(SleeperError):
    """Sleeper has no such user, league, or draft."""


class SleeperUnavailable(SleeperError):
    """Network failure or 5xx that persisted through retries."""


class SleeperRateLimited(SleeperError):
    def __init__(self, message: str, retry_after: float | None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class _Cached:
    fetched_at: float
    pick_count: int | None
    data: Any


def filter_players(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Keep fantasy-relevant players only, trimmed to PLAYER_FIELDS."""
    kept: dict[str, dict[str, Any]] = {}
    for player_id, entry in (raw or {}).items():
        if not isinstance(entry, dict):
            continue
        positions = set(entry.get("fantasy_positions") or ()) | {entry.get("position")}
        if positions.isdisjoint(FANTASY_POSITIONS):
            continue
        kept[str(player_id)] = {k: entry[k] for k in PLAYER_FIELDS if k in entry}
    return kept


class SleeperClient:
    def __init__(
        self,
        cache_dir: Path,
        *,
        http: httpx.Client | None = None,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], date] = date.today,
    ):
        self.cache_dir = cache_dir
        self._http = http or httpx.Client(
            base_url=BASE_URL,
            timeout=timeout,
            headers={"User-Agent": f"ffa/{__version__}"},
        )
        self._max_retries = max_retries
        self._backoff = backoff_seconds
        self._sleep = sleep
        self._clock = clock
        self._today = today
        self._once: dict[str, Any] = {}
        self._drafts: dict[str, _Cached] = {}
        self._traded: dict[str, _Cached] = {}
        self._players: tuple[dict[str, dict[str, Any]], str] | None = None

    def close(self) -> None:
        self._http.close()

    # -- once per run ---------------------------------------------------------------

    def user(self, username: str) -> dict[str, Any]:
        data = self._once_per_run(
            f"user:{username.lower()}", f"/user/{quote(username)}", f"user '{username}'"
        )
        if not isinstance(data, dict) or not data.get("user_id"):
            # Sleeper answers an unknown username with HTTP 200 and a `null` body.
            raise SleeperNotFound(f"Sleeper user '{username}' was not found. Check SLEEPER_USERNAME.")
        return data

    def league(self, league_id: str) -> dict[str, Any]:
        data = self._once_per_run(f"league:{league_id}", f"/league/{league_id}", f"league {league_id}")
        if not isinstance(data, dict):
            raise SleeperNotFound(f"Sleeper league {league_id} was not found. Check SLEEPER_LEAGUE_ID.")
        return data

    def league_users(self, league_id: str) -> list[dict[str, Any]]:
        data = self._once_per_run(
            f"users:{league_id}", f"/league/{league_id}/users", f"users for league {league_id}"
        )
        return data if isinstance(data, list) else []

    def league_drafts(self, league_id: str) -> list[dict[str, Any]]:
        data = self._once_per_run(
            f"drafts:{league_id}", f"/league/{league_id}/drafts", f"drafts for league {league_id}"
        )
        return data if isinstance(data, list) else []

    def rosters(self, league_id: str) -> list[dict[str, Any]]:
        data = self._once_per_run(
            f"rosters:{league_id}", f"/league/{league_id}/rosters", f"rosters for league {league_id}"
        )
        return data if isinstance(data, list) else []

    def transactions(self, league_id: str, week: int) -> list[dict[str, Any]]:
        data = self._once_per_run(
            f"transactions:{league_id}:{week}",
            f"/league/{league_id}/transactions/{week}",
            f"week {week} transactions for league {league_id}",
        )
        return data if isinstance(data, list) else []

    def nfl_state(self) -> dict[str, Any]:
        data = self._once_per_run("state:nfl", "/state/nfl", "the NFL state")
        if not isinstance(data, dict) or not data.get("season"):
            raise SleeperError("Sleeper sent an unusable NFL state payload.")
        return data

    # -- live board -----------------------------------------------------------------

    def draft(self, draft_id: str, *, pick_count: int | None = None) -> dict[str, Any]:
        cached = self._drafts.get(draft_id)
        now = self._clock()
        if (
            cached is not None
            and now - cached.fetched_at < DRAFT_REFRESH_SECONDS
            and pick_count == cached.pick_count
        ):
            return cached.data
        data = self._get_json(f"/draft/{draft_id}", what=f"draft {draft_id}")
        if not isinstance(data, dict):
            raise SleeperNotFound(f"Sleeper draft {draft_id} was not found. Check DRAFT_ID.")
        if not data.get("draft_id"):
            # A dict-shaped error or partial body. Don't cache it for 30s mid-draft.
            raise SleeperError(f"Sleeper sent an unusable draft payload for draft {draft_id}.")
        self._drafts[draft_id] = _Cached(now, pick_count, data)
        return data

    def picks(self, draft_id: str) -> list[dict[str, Any]]:
        data = self._get_json(f"/draft/{draft_id}/picks", what=f"picks for draft {draft_id}")
        return data if isinstance(data, list) else []

    def traded_picks(self, draft_id: str, *, pick_count: int | None = None) -> list[dict[str, Any]]:
        cached = self._traded.get(draft_id)
        if cached is not None and cached.pick_count == pick_count:
            return cached.data
        data = self._get_json(
            f"/draft/{draft_id}/traded_picks", what=f"traded picks for draft {draft_id}"
        )
        data = data if isinstance(data, list) else []
        self._traded[draft_id] = _Cached(self._clock(), pick_count, data)
        return data

    # -- player map -----------------------------------------------------------------

    def players(self) -> tuple[dict[str, dict[str, Any]], str]:
        """Return (player map, date stamp). Hits the network at most once per day and per run."""
        if self._players is not None:
            return self._players
        path = self.cache_dir / PLAYERS_CACHE_FILE
        today = self._today().isoformat()
        cached = _read_players_cache(path)
        if cached is not None and cached[1] == today:
            self._players = cached
            return cached
        try:
            raw = self._get_json("/players/nfl", params={"active": "true"}, what="the NFL player map")
            players = filter_players(raw if isinstance(raw, dict) else {})
            if not players:
                # Kept, an empty map would be served for the rest of the day, and every
                # player in every league would be unknown.
                raise SleeperError("Sleeper sent an empty NFL player map.")
        except SleeperError as exc:
            if cached is None:
                raise
            log.warning(
                "Could not refresh the player map (%s); using the stale copy from %s.", exc, cached[1]
            )
            self._players = cached
            return cached
        _write_players_cache(path, today, players)
        self._players = (players, today)
        return self._players

    def matchups(self, league_id: str, week: int) -> list[dict[str, Any]]:
        """One week's matchups, which carry each roster's lineup for that week.

        A roster's own `starters` is whatever is set for Sleeper's current week; the matchup
        is where the lineup for a *specific* week lives, including one not yet played.
        """
        data = self._once_per_run(
            f"matchups:{league_id}:{week}",
            f"/league/{league_id}/matchups/{int(week)}",
            f"week {week} matchups for league {league_id}",
        )
        return data if isinstance(data, list) else []

    def projections_week(self, season: str, week: int) -> list[dict[str, Any]]:
        """RotoWire's projection rows for one week, as Sleeper serves them.

        Every player in the pool gets a row; only a few hundred carry real stats, the rest
        just an ADP field. The caller re-scores the raw stats with the league's own
        `scoring_settings` rather than trusting the row's `pts_ppr`.
        """
        data = self._once_per_run(
            f"proj:{season}:{week}",
            f"{PROJECTIONS_URL}/{season}/{int(week)}",
            f"week {week} projections",
            params={"season_type": "regular", "order_by": "ppr",
                    "position[]": list(PROJECTION_POSITIONS)},
        )
        return data if isinstance(data, list) else []

    def projections_season(self, season: str) -> list[dict[str, Any]]:
        """Season-total projection rows, the input to the role-change check.

        These reflect the preseason depth chart and are not revised when a starter goes
        down, which is exactly why `ffa/projections.py` compares them against a fresh
        weekly number instead of averaging the two.
        """
        data = self._once_per_run(
            f"proj:{season}",
            f"{PROJECTIONS_URL}/{season}",
            f"{season} season projections",
            params={"season_type": "regular", "order_by": "ppr",
                    "position[]": list(PROJECTION_POSITIONS)},
        )
        return data if isinstance(data, list) else []

    # -- plumbing -------------------------------------------------------------------

    def _once_per_run(self, key: str, path: str, what: str,
                      params: dict[str, Any] | None = None) -> Any:
        if key not in self._once:
            self._once[key] = self._get_json(path, what=what, params=params)
        return self._once[key]

    def _get_json(self, path: str, *, what: str, params: dict[str, Any] | None = None) -> Any:
        for attempt in range(self._max_retries + 1):
            final = attempt == self._max_retries
            try:
                response = self._http.get(path, params=params)
            except httpx.RequestError as exc:  # a garbled body as well as a dropped connection
                if final:
                    raise SleeperUnavailable(f"Could not reach Sleeper for {what}: {exc}") from exc
                self._sleep(self._backoff * 2**attempt)
                continue

            status = response.status_code
            if status == 404:
                raise SleeperNotFound(f"Sleeper returned 404 for {what}. Check that ID.")
            if status == 429:
                retry_after = _retry_after_seconds(response)
                log.warning("Sleeper rate limit (HTTP 429) while fetching %s; backing off.", what)
                raise SleeperRateLimited(f"Sleeper is rate limiting requests ({what}).", retry_after)
            if status >= 500:
                if final:
                    raise SleeperUnavailable(
                        f"Sleeper returned HTTP {status} for {what} after {attempt + 1} attempts."
                    )
                log.info("Sleeper HTTP %s for %s; retrying.", status, what)
                self._sleep(self._backoff * 2**attempt)
                continue
            if status >= 400:
                raise SleeperError(f"Sleeper returned HTTP {status} for {what}.")
            try:
                return response.json()
            except ValueError as exc:
                raise SleeperError(f"Sleeper sent invalid JSON for {what}.") from exc
        raise AssertionError("unreachable")


def _retry_after_seconds(response: httpx.Response) -> float | None:
    try:
        return float(response.headers["retry-after"])
    except (KeyError, ValueError):
        return None


def _read_players_cache(path: Path) -> tuple[dict[str, dict[str, Any]], str] | None:
    try:
        payload = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("Ignoring unreadable player cache %s: %s", path, exc)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("players"), dict):
        return None
    if payload.get("version") != PLAYERS_CACHE_VERSION:
        return None  # written by an older PLAYER_FIELDS; refetch rather than serve a gap
    return payload["players"], str(payload.get("date"))


def _write_players_cache(path: Path, stamp: str, players: dict[str, dict[str, Any]]) -> None:
    body = json.dumps({"version": PLAYERS_CACHE_VERSION, "date": stamp, "players": players})
    try:
        write_atomic(path, body.encode())
    except OSError as exc:  # the map is in hand; not being able to keep it costs a refetch
        log.warning("Could not cache the player map at %s: %s", path, exc)
