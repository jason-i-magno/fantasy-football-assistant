"""Turning projections into advice: which bugs this layer is allowed to have is the point.

Each test here pins something that was wrong against live data first. The recurring theme
is that a plausible-looking number is not advice: a reshuffle worth nothing, a drop judged
on the one week a player happens to be idle, or a waiver claim on someone who would never
crack the lineup.
"""

import random
from datetime import datetime, timedelta, timezone

import pytest

from ffa.config import load_config
from ffa.leagues import UnknownLeague, directory, resolve
from ffa.lineup.advice import (
    MAX_ADDS_PER_POSITION,
    Horizon,
    NoRosterError,
    build_advice,
    resolve_roster,
    target_week,
)
from ffa.models import Player
from ffa.projections import Projection
from ffa.sleeper import SleeperError
from ffa.waivers.status import FREE_AGENT, ROSTERED, WAIVERS, WaiverReport, WaiverRules, WaiverStatus

NOW = datetime(2026, 11, 3, 20, 0, tzinfo=timezone.utc)
THURSDAY = datetime(2026, 11, 5, 1, 15, tzinfo=timezone.utc)
SUNDAY = datetime(2026, 11, 8, 18, 0, tzinfo=timezone.utc)
SLOTS = ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "FLEX", "K", "DEF"]
LEAGUE = {"name": "A League", "roster_positions": SLOTS + ["BN"] * 5,
          "scoring_settings": {"rec": 1.0}}
KICKOFFS = {t: SUNDAY for t in ("SF", "KC", "DET", "BUF", "NYJ", "MIA", "LAR", "SEA")}


def player(player_id, position, name=None, team="SF", **kwargs):
    return Player(player_id=player_id, name=name or f"{position} {player_id}",
                  position=position, fantasy_positions=(position,), team=team,
                  search_rank=1, **kwargs)


def projection(player_id, position, points, *, season=None, team="SF", **kwargs):
    kwargs.setdefault("sources", ("sleeper",))  # overridable: provenance is testable too
    return Projection(player_id=player_id, position=position, team=team, points=points,
                      sleeper=points, season_per_game=season, **kwargs)


def roster_world(starters, bench, *, free_agents=(), ir=(), now=NOW, kickoffs=None):
    """Assemble the whole input set for `build_advice` from (id, pos, points, season) tuples.

    `ir` goes into the roster's `reserve` list *and* into `players`, which is how Sleeper
    reports it: a player on IR is in both, so a reader of `players` alone sees a bench.
    """
    players, projections, statuses = {}, {}, []
    owned = []
    for group, rostered in ((starters, True), (bench, True), (ir, True), (free_agents, False)):
        for entry in group:
            pid, position, points, season = entry[0], entry[1], entry[2], entry[3]
            team = entry[4] if len(entry) > 4 else "SF"
            extra = entry[5] if len(entry) > 5 else {}
            players[pid] = player(pid, position, team=team, **extra.get("player", {}))
            projections[pid] = projection(pid, position, points, season=season, team=team,
                                          **extra.get("projection", {}))
            if rostered:
                owned.append(pid)
            statuses.append(WaiverStatus(
                player=players[pid],
                status=ROSTERED if rostered else (extra.get("status") or FREE_AGENT),
                clears_at=extra.get("clears_at"),
                rostered_by="me" if rostered else None,
            ))
    report = WaiverReport(
        league_name="A League", week=9, now=now,
        rules=WaiverRules(clear_weekday=2, drop_hold=timedelta(hours=47)),
        statuses=statuses, locked_teams={},
    )
    rosters = [{"roster_id": 3, "owner_id": "u1", "players": owned,
                "reserve": [e[0] for e in ir],
                "starters": [s[0] for s in starters]}]
    return dict(report=report, league=LEAGUE, rosters=rosters, user_id="u1",
                projections=projections, players=players, week=9,
                kickoffs=KICKOFFS if kickoffs is None else kickoffs, now=now)


# A lineup that is already optimal, used wherever the starting point shouldn't matter.
SETTLED_STARTERS = [
    ("qb", "QB", 19.0, 19.0), ("rb1", "RB", 13.0, 13.0), ("rb2", "RB", 12.0, 12.0),
    ("wr1", "WR", 21.0, 21.0), ("wr2", "WR", 14.0, 14.0), ("te1", "TE", 18.0, 18.0),
    ("wr3", "WR", 14.5, 14.5), ("te2", "TE", 11.0, 11.0),
    ("k", "K", 7.0, 7.0), ("def", "DEF", 8.0, 8.0),
]
SETTLED_BENCH = [("rb3", "RB", 9.0, 9.0), ("wr4", "WR", 6.0, 6.0)]


# -- which week ------------------------------------------------------------------------


def test_the_target_week_is_the_first_with_a_game_still_to_come():
    schedules = {8: {"SF": NOW - timedelta(days=2)}, 9: {"SF": THURSDAY}, 10: {"SF": SUNDAY + timedelta(days=7)}}
    assert target_week(schedules, NOW) == 9


def test_the_target_week_stays_put_while_the_week_is_still_being_played():
    """Mid-Sunday, most of the lineup is still changeable; jumping to next week is wrong."""
    midday = SUNDAY + timedelta(hours=2)
    schedules = {9: {"SF": SUNDAY, "KC": SUNDAY + timedelta(hours=27)}, 10: {"SF": SUNDAY + timedelta(days=7)}}
    assert target_week(schedules, midday) == 9


def test_the_target_week_rolls_over_once_the_last_game_has_started():
    schedules = {9: {"SF": SUNDAY}, 10: {"SF": SUNDAY + timedelta(days=7)}}
    assert target_week(schedules, SUNDAY + timedelta(minutes=1)) == 10


def test_no_games_left_at_all_has_no_target_week():
    assert target_week({9: {"SF": NOW - timedelta(days=9)}}, NOW) is None


def test_the_target_week_is_always_one_of_the_weeks_it_was_given():
    """Load-bearing since the ESPN fetch stopped waiting for the target week.

    That fetch now starts before the week is known and covers the earliest week offered
    through the league's last, and what it read is sliced by the target week afterwards.
    The slice holds only while the target week is one of the weeks offered -- if this ever
    answered with a week nobody asked about, the projections for the chosen week would
    quietly come back empty rather than wrong, which is the worst way to find out.
    """
    rng = random.Random(4)
    for _ in range(200):
        weeks = sorted(rng.sample(range(1, 19), rng.randint(1, 6)))
        schedules = {
            week: {"SF": NOW + timedelta(days=rng.randint(-20, 20))} for week in weeks
        }
        picked = target_week(schedules, NOW)
        assert picked is None or picked in schedules


# -- the roster ------------------------------------------------------------------------


def test_a_co_owned_roster_still_resolves():
    rosters = [{"roster_id": 1, "owner_id": "someone"},
               {"roster_id": 2, "owner_id": "other", "co_owners": ["u1"]}]
    assert resolve_roster(rosters, "u1")["roster_id"] == 2


def test_a_user_with_no_roster_is_an_error_not_an_empty_lineup():
    with pytest.raises(NoRosterError):
        resolve_roster([{"roster_id": 1, "owner_id": "someone"}], "u1")


# -- swaps -----------------------------------------------------------------------------


def test_moving_a_player_between_two_slots_he_both_fits_is_not_advice():
    """A WR in FLEX and a WR in WR score the same however you label the seats.

    Reported seat by seat, the solver's relabelling reads as two confident swaps on a week
    where the real gain is zero.
    """
    advice = build_advice(**roster_world(SETTLED_STARTERS, SETTLED_BENCH))
    assert advice.gain == pytest.approx(0.0)
    assert advice.swaps == () and advice.settled


def test_a_real_improvement_is_reported_once_with_its_gain():
    starters = list(SETTLED_STARTERS)
    starters[1] = ("rb1", "RB", 3.0, 3.0)  # a weak starter with a better man benched
    advice = build_advice(**roster_world(starters, [("rb3", "RB", 15.0, 15.0)]))
    assert len(advice.swaps) == 1
    swap = advice.swaps[0]
    assert swap.into.player_id == "rb3" and swap.out.player_id == "rb1"
    assert swap.gain == pytest.approx(12.0)
    assert advice.gain == pytest.approx(12.0)
    assert not advice.settled


def test_a_change_worth_a_rounding_error_is_not_reported():
    starters = list(SETTLED_STARTERS)
    starters[1] = ("rb1", "RB", 9.01, 9.01)
    advice = build_advice(**roster_world(starters, [("rb3", "RB", 9.06, 9.06)]))
    assert advice.swaps == ()


# -- byes, injuries and locks -----------------------------------------------------------


def test_a_bye_week_starter_is_zero_and_says_why():
    starters = list(SETTLED_STARTERS)
    starters[3] = ("wr1", "WR", 21.0, 21.0, "PIT")  # PIT has no kickoff this week
    advice = build_advice(**roster_world(starters, SETTLED_BENCH))
    line = advice.lines["wr1"]
    assert line.points == 0.0 and "his team has no game this week" in line.reasons


def test_a_player_ruled_out_does_not_start_whatever_the_feed_says():
    """Both feeds will happily project a player his team has already ruled out."""
    starters = list(SETTLED_STARTERS)
    starters[1] = ("rb1", "RB", 20.0, 20.0, "SF", {"player": {"injury_status": "Out"}})
    advice = build_advice(**roster_world(starters, [("rb3", "RB", 8.0, 8.0)]))
    assert advice.lines["rb1"].points == 0.0
    assert "rb3" in advice.optimal.started


def test_questionable_is_flagged_but_still_plays():
    """It is the designation most likely to be a stale in-game tag nobody cleared."""
    starters = list(SETTLED_STARTERS)
    starters[1] = ("rb1", "RB", 13.0, 13.0, "SF", {"player": {"injury_status": "Questionable"}})
    advice = build_advice(**roster_world(starters, SETTLED_BENCH))
    line = advice.lines["rb1"]
    assert line.points == pytest.approx(13.0)
    assert any("questionable" in reason for reason in line.reasons)


def test_a_started_player_whose_game_began_cannot_be_moved():
    kickoffs = {**KICKOFFS, "DET": NOW - timedelta(hours=1)}
    starters = list(SETTLED_STARTERS)
    starters[1] = ("rb1", "RB", 2.0, 2.0, "DET")  # locked in, however bad
    world = roster_world(starters, [("rb3", "RB", 20.0, 20.0)], kickoffs=kickoffs)
    advice = build_advice(**world)
    assert advice.lines["rb1"].locked
    assert advice.optimal.seats[1].player_id == "rb1"
    assert "rb1" in advice.optimal.started


# -- adds ------------------------------------------------------------------------------


def test_an_add_is_ranked_by_what_it_does_to_the_lineup_not_by_its_projection():
    """A receiver behind better receivers adds little; a tight end filling a hole adds a lot.

    The free agent with the bigger projection is the worse pickup here, which is the whole
    reason the ranking is a lineup solve and not a sort.
    """
    free_agents = [("fa_wr", "WR", 14.4, 14.4), ("fa_te", "TE", 12.0, 12.0)]
    starters = list(SETTLED_STARTERS)
    starters[5] = ("te1", "TE", 2.0, 2.0)  # a genuine hole: both tight ends are useless
    starters[7] = ("te2", "TE", 1.0, 1.0)
    advice = build_advice(**roster_world(starters, SETTLED_BENCH, free_agents=free_agents))
    assert advice.adds, "a hole at TE should produce an add"
    best = advice.adds[0]
    assert best.line.player_id == "fa_te"  # despite projecting fewer points than fa_wr
    assert best.gain == pytest.approx(10.0)
    receiver = next(c for c in advice.adds if c.line.player_id == "fa_wr")
    assert receiver.gain < best.gain


def test_a_full_roster_names_the_drop_and_spares_a_bye_week_starter():
    """Judged on this week alone every bye player projects zero and looks free to drop."""
    bench = [("on_bye", "WR", 0.0, 12.0, "PIT"), ("deadweight", "RB", 1.0, 1.0)]
    world = roster_world(SETTLED_STARTERS, bench,
                         free_agents=[("fa_def", "DEF", 18.0, 18.0)])
    # A full roster: every slot in roster_positions is occupied.
    world["rosters"][0]["players"] += [f"filler{i}" for i in range(15 - len(world["rosters"][0]["players"]))]
    advice = build_advice(**world)
    assert advice.adds
    drop = advice.adds[0].drop
    assert drop is not None and drop.player_id == "deadweight"


# -- reserve slots ---------------------------------------------------------------------


def test_a_player_in_an_ir_slot_is_never_named_as_the_drop():
    """Reported from the phone: "it says drop him, but he is on IR so I can't do that."

    Dropping a player out of a reserve slot frees nothing on the active roster, so it is
    not the other half of an add -- and Sleeper will not accept it as one.

    He is picked by the floor, not by the week: both he and the spare back leave this
    week's lineup untouched, so the two tie and the lowest value from here decides -- and
    the man on IR is worth least from here for the same reason he is on IR.
    """
    bench = [("deadweight", "RB", 1.0, 3.0)]
    world = roster_world(SETTLED_STARTERS, bench,
                         ir=[("hurt", "RB", 0.0, 0.5, "PIT")],
                         free_agents=[("fa_def", "DEF", 18.0, 18.0)])
    owned = world["rosters"][0]["players"]
    # Full on the active roster, with the man on IR sitting outside it.
    owned += [f"filler{i}" for i in range(15 - (len(owned) - 1))]
    advice = build_advice(**world)
    assert advice.adds
    drop = advice.adds[0].drop
    assert drop is not None and drop.player_id == "deadweight"
    assert all(c.drop is None or c.drop.player_id != "hurt" for c in advice.adds + advice.watch)


def test_an_ir_slot_is_not_a_bench_spot_so_the_roster_is_not_full():
    """A filled reserve slot is extra capacity, not a used roster spot.

    `roster_positions` is 15 slots and the roster holds 16 players, one of them on IR, so
    counting the list as it comes says "full" and demands a drop for an add that needs none.
    """
    world = roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                         ir=[("hurt", "WR", 0.0, 9.0, "PIT")],
                         free_agents=[("fa_def", "DEF", 18.0, 18.0)])
    owned = world["rosters"][0]["players"]
    owned += [f"filler{i}" for i in range(14 - (len(owned) - 1))]  # one spot left open
    advice = build_advice(**world)
    assert advice.adds and advice.adds[0].drop is None


def test_an_ir_slot_listed_among_the_roster_positions_is_not_capacity_either():
    """The other spelling. Neither `.env` league uses it, so only a test can hold it.

    Sleeper carries reserve capacity in `settings.reserve_slots` for both of them and lists
    no "IR" entry at all; leagues that do list it would otherwise have the tool count a
    reserve slot as somewhere an added player could sit. Two IR slots with one of them used,
    because a count of the whole list only comes out wrong when they are not all filled.
    """
    world = roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                         ir=[("hurt", "WR", 0.0, 9.0, "PIT")],
                         free_agents=[("fa_def", "DEF", 18.0, 18.0)])
    world["league"] = {**LEAGUE, "roster_positions": SLOTS + ["BN"] * 3 + ["IR"] * 2}
    owned = world["rosters"][0]["players"]
    owned += [f"filler{i}" for i in range(13 - (len(owned) - 1))]  # 13 of 13 active spots
    advice = build_advice(**world)
    assert advice.adds and advice.adds[0].drop is not None  # full, despite the spare IR slot
    assert advice.adds[0].drop.player_id != "hurt"


def test_a_player_in_an_ir_slot_is_never_advised_as_a_start():
    """He has to be activated first, which is a transaction and needs a free roster spot.

    Not a hypothetical: one `.env` league's week-10 card advised a FLEX change that moved a
    back out of an IR slot and a healthy tight end out of the lineup, because the back
    outprojected the man the solver was displacing -- 0.4 points of the week's claimed gain
    on a move the league would refuse. Here he beats a starter by more, to leave no doubt
    about which way the assertion points.
    """
    starters = list(SETTLED_STARTERS)
    starters[2] = ("rb2", "RB", 4.0, 4.0)
    world = roster_world(starters, SETTLED_BENCH, ir=[("hurt", "RB", 20.0, 20.0)])
    advice = build_advice(**world)
    assert all(s.into.player_id != "hurt" for s in advice.swaps)
    assert "hurt" not in {seat.player_id for seat in advice.optimal.seats}
    assert advice.optimal.total == pytest.approx(advice.current.total + 5.0)  # rb3 off the bench


def test_a_reserve_slot_outranks_a_bye_on_the_card():
    """The one IR player in the `.env` league was also on a bye, and his card said "on bye".

    True, and not the news: a week off and a season on IR are different facts, and the
    reasons are ordered so the one that governs is the one shown.
    """
    world = roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                         ir=[("hurt", "WR", 0.0, 9.0, "PIT")])
    advice = build_advice(**world)
    line = advice.lines["hurt"]
    assert line.reserved == "IR"
    assert line.reasons == ("in an IR slot",)
    assert line.points == 0.0


def test_another_managers_ir_players_are_not_points_left_on_his_bench():
    """"He left eleven points on the bench" has to mean points he could have started."""
    world, build = league_world({
        3: (SETTLED_STARTERS, SETTLED_BENCH),
        4: (SETTLED_STARTERS, [], [("their_hurt", "WR", 30.0, 30.0)]),
    })
    view = build(**world)
    rival = view.team(4)
    assert rival.left_on_bench == pytest.approx(0.0)
    assert [l.player_id for l in rival.bench] == ["their_hurt"]
    assert rival.bench[0].reasons == ("in an IR slot",)


def test_one_bye_does_not_fill_the_list_with_interchangeable_streamers():
    free_agents = [(f"fa_def{i}", "DEF", 18.0 - i, 18.0 - i) for i in range(6)]
    starters = list(SETTLED_STARTERS)
    starters[9] = ("def", "DEF", 0.0, 0.0, "PIT")
    advice = build_advice(**roster_world(starters, SETTLED_BENCH, free_agents=free_agents))
    defenses = [c for c in advice.adds if c.line.player.position == "DEF"]
    assert 0 < len(defenses) <= MAX_ADDS_PER_POSITION


def test_an_add_carries_whether_it_can_be_made_now():
    clears = NOW + timedelta(hours=5)
    free_agents = [
        ("fa_te", "TE", 12.0, 12.0, "SF", {"status": WAIVERS, "clears_at": clears}),
    ]
    starters = list(SETTLED_STARTERS)
    starters[5] = ("te1", "TE", 2.0, 2.0)
    advice = build_advice(**roster_world(starters, SETTLED_BENCH, free_agents=free_agents))
    assert advice.adds[0].clears_at == clears
    assert not advice.adds[0].available_now


# -- the watchlist -----------------------------------------------------------------------


def test_the_watchlist_is_about_the_rest_of_the_season_not_this_week():
    """A back who just took over a backfield may not help on Sunday and still be the claim."""
    free_agents = [("riser", "RB", 11.0, 16.0)]  # modest this week, strong going forward
    advice = build_advice(**roster_world(SETTLED_STARTERS, SETTLED_BENCH, free_agents=free_agents))
    assert not any(c.line.player_id == "riser" for c in advice.adds)
    assert [c.line.player_id for c in advice.watch] == ["riser"]


def test_a_backup_who_would_never_start_is_not_on_the_watchlist():
    """One quarterback slot, two better quarterbacks already owned."""
    free_agents = [("backup_qb", "QB", 17.0, 17.0)]
    advice = build_advice(**roster_world(SETTLED_STARTERS,
                                         SETTLED_BENCH + [("qb2", "QB", 18.0, 18.0)],
                                         free_agents=free_agents))
    assert not any(c.line.player_id == "backup_qb" for c in advice.watch)


# -- what a player is worth from here ---------------------------------------------------


def test_a_playoff_week_counts_double_in_what_a_drop_costs():
    p = projection("x", "RB", 0.0, season=4.0, rest_per_game=12.0, playoff_per_game=6.0)
    nine_weeks = Horizon(rest_weeks=9, playoff_weeks=3)
    assert nine_weeks.later(p) == pytest.approx((9 * 12.0 + 3 * 6.0) / 12)


def test_the_playoff_window_weighs_more_as_the_season_runs_out():
    """No date arithmetic: the rest window shrinks and the playoff window does not."""
    p = projection("x", "RB", 0.0, season=4.0, rest_per_game=12.0, playoff_per_game=6.0)
    september, december = Horizon(13, 3).later(p), Horizon(4, 3).later(p)
    assert 6.0 < december < september < 12.0


def test_with_no_playoff_window_the_value_is_just_the_rest_of_the_season():
    p = projection("x", "RB", 0.0, season=4.0, rest_per_game=12.0)
    assert Horizon(9, 3).later(p) == 12.0  # no playoff figure to weigh
    assert Horizon(9, 0).later(p) == 12.0  # a league with no playoffs configured


def test_a_bench_player_is_not_kept_for_points_he_cannot_score():
    """The floor only breaks ties between players this week's lineup cannot tell apart --
    players who are not starting. Counting their week-`n` points would blunt the playoff
    weighting on exactly the drops it exists to decide."""
    p = projection("x", "RB", 0.0, season=4.0, rest_per_game=5.0, playoff_per_game=5.0)
    assert Horizon(9, 3).keep(p, this_week=20.0) == 5.0


def test_a_player_nothing_is_known_about_keeps_this_week_as_his_floor():
    """Scoring him zero would make the one player no feed has an opinion on the drop."""
    p = projection("x", "RB", 0.0, season=None)
    assert Horizon(9, 3).keep(p, this_week=8.0) == 8.0


def test_the_drop_prefers_the_player_who_is_absent_in_december():
    """Two bench players this week cannot tell apart: equal rest-of-season rates, and one
    of them is on a bye in the title week. That is the one to let go."""
    bench = [
        ("decembers", "RB", 1.0, 9.0, "SF",
         {"projection": {"rest_per_game": 9.0, "playoff_per_game": 12.0}}),
        ("septembers", "RB", 1.0, 9.0, "SF",
         {"projection": {"rest_per_game": 9.0, "playoff_per_game": 2.0}}),
    ]
    world = roster_world(SETTLED_STARTERS, bench,
                         free_agents=[("fa_def", "DEF", 18.0, 18.0)])
    world["rosters"][0]["players"] += [f"filler{i}"
                                       for i in range(15 - len(world["rosters"][0]["players"]))]
    world["rest_weeks"], world["playoff_weeks"] = range(9, 18), (15, 16, 17)
    advice = build_advice(**world)
    assert advice.adds
    drop = advice.adds[0].drop
    assert drop is not None and drop.player_id == "septembers"


# -- what the two surfaces show ---------------------------------------------------------


def _rendered(advice):
    from rich.console import Console

    from ffa.lineup.source import LineupSources
    from ffa.lineup.ui import render

    console = Console(width=200, no_color=True)
    with console.capture() as capture:
        console.print(render(advice, LineupSources(sleeper=True, espn=False)))
    return capture.get()


def test_a_waiver_candidate_shows_both_horizons_and_not_just_this_week():
    """A claim is kept for weeks, so "what is he worth later" has to be on the row too.

    The playoff figure arrived first and the rest-of-season one was left on the bench table
    only, which read as though a candidate had no value past Sunday at all.
    """
    from ffa.lineup.source import LineupSources
    from ffa.lineup.ui import advice_json

    free_agents = [("fa_te", "TE", 12.0, 9.0, "SF", {"projection": {"rest_per_game": 17.0}})]
    advice = build_advice(**roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                                         free_agents=free_agents))
    assert [c.line.player_id for c in advice.adds] == ["fa_te"]
    assert advice.adds[0].line.rest == 17.0  # the fresh rate, not the 9.0 preseason row

    adds = _rendered(advice).split("Add this week")[1]
    assert "Rest of season" in adds and "17.0/g" in adds

    payload = advice_json(advice, LineupSources(sleeper=True, espn=False))
    assert payload["adds"][0]["player"]["rest"] == 17.0


def test_the_figure_shown_is_the_fresh_one_not_the_preseason_row():
    """Against live data a back's preseason row had him in a committee at 9.5/g while the
    same provider's weekly rows had him leading a backfield at 14.5/g. The card showed the
    9.5 and called it rest of season."""
    bench = SETTLED_BENCH + [("lead_back", "RB", 0.0, 9.5, "PIT",
                              {"projection": {"rest_per_game": 14.5, "on_bye": True}})]
    advice = build_advice(**roster_world(SETTLED_STARTERS, bench))
    line = advice.line_of("lead_back")
    assert line.rest == 14.5
    assert line.keep == 14.5  # and what a drop costs follows the fresh rate, not the row
    assert "14.5/g" in _rendered(advice)


def test_a_player_the_weekly_feed_has_no_row_for_keeps_his_season_floor():
    """Only the *display* falls back to a dash. Ranking him at zero would make a player
    nobody is projecting this week the obvious man to drop, which is the old bug."""
    free_agents = [("no_rows", "RB", 0.0, 16.0)]  # season row only, no fresh rate
    advice = build_advice(**roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                                         free_agents=free_agents))
    watch = {c.line.player_id: c for c in advice.watch}
    assert "no_rows" in watch and watch["no_rows"].line.rest is None
    assert watch["no_rows"].line.keep == 16.0


def test_a_starter_carries_the_same_two_horizons_as_the_bench():
    """A starter is a keep-or-trade decision too: the week he is strong in is not always
    the week the league is decided in, and the card said nothing about either for him."""
    from ffa.lineup.source import LineupSources
    from ffa.lineup.ui import advice_json

    starters = [(pid, pos, pts, season) for pid, pos, pts, season in SETTLED_STARTERS]
    starters[0] = ("qb", "QB", 19.0, 19.0, "SF",
                   {"projection": {"rest_per_game": 21.0, "playoff_per_game": 23.0}})
    advice = build_advice(**roster_world(starters, SETTLED_BENCH))

    line = advice.line_of("qb")
    assert line.starting and line.rest == 21.0 and line.playoff == 23.0

    lineup = _rendered(advice).split("Bench")[0]
    assert "Rest of season" in lineup and "21.0/g" in lineup and "23.0/g" in lineup

    seat = advice_json(advice, LineupSources(sleeper=True, espn=False))["lineup"][0]
    assert seat["player"]["rest"] == 21.0 and seat["player"]["playoff"] == 23.0


def test_the_watchlist_ranks_on_the_fresh_rate_not_the_stale_row():
    """Two free agents the preseason rows rank backwards: one has taken over a role and
    one has lost it, and only the weekly feed knows."""
    free_agents = [
        ("riser", "RB", 10.0, 6.0, "SF", {"projection": {"rest_per_game": 16.0}}),
        ("fader", "RB", 10.0, 16.0, "SF", {"projection": {"rest_per_game": 6.0}}),
    ]
    advice = build_advice(**roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                                         free_agents=free_agents))
    assert [c.line.player_id for c in advice.watch] == ["riser"]


def test_a_figure_only_one_feed_stands_behind_says_so():
    """A backup one feed has written up and the other has not looks, as a number, exactly
    like one they agree on -- and these figures now decide drops and rank the watchlist."""
    bench = SETTLED_BENCH + [("one_feed", "RB", 8.0, 8.0, "SF", {"projection": {
        "rest_per_game": 16.0, "rest_sources": ("espn",), "sources": ("sleeper", "espn")}})]
    advice = build_advice(**roster_world(SETTLED_STARTERS, bench))
    assert "espn only from here" in advice.line_of("one_feed").reasons


def test_it_is_not_said_twice_when_this_week_already_says_it():
    bench = SETTLED_BENCH + [("one_feed", "RB", 8.0, 8.0, "SF", {"projection": {
        "rest_per_game": 16.0, "rest_sources": ("espn",), "sources": ("espn",)}})]
    reasons = build_advice(**roster_world(SETTLED_STARTERS, bench)).line_of("one_feed").reasons
    assert "espn only" in reasons and "espn only from here" not in reasons


def test_a_player_on_a_bye_still_gets_the_label():
    """The bye-week card shows nothing but forward figures, so it needs the label most --
    and `_effective` returns early on a bye, which is why this is computed outside it."""
    bench = SETTLED_BENCH + [("one_feed", "RB", 0.0, 8.0, "PIT", {"projection": {
        "rest_per_game": 16.0, "rest_sources": ("espn",), "on_bye": True}})]
    reasons = build_advice(**roster_world(SETTLED_STARTERS, bench)).line_of("one_feed").reasons
    assert reasons == ("on bye", "espn only from here")


def test_a_waiver_candidate_carries_the_label_too():
    """A claim on a player one feed invented is the riskiest kind, so the add list is the
    last place the label should be missing -- it was, until candidates were built by the
    same function as every other row."""
    free_agents = [("one_feed", "RB", 14.0, 14.0, "SF", {"projection": {
        "rest_per_game": 16.0, "rest_sources": ("espn",), "sources": ("sleeper", "espn")}})]
    advice = build_advice(**roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                                         free_agents=free_agents))
    candidate = next(c for c in advice.adds if c.line.player_id == "one_feed")
    assert "espn only from here" in candidate.line.reasons


def test_a_kicker_is_not_nagged_about_coming_from_one_source():
    """Kickers are Sleeper-only by design; saying so every week is noise, not a warning."""
    bench = SETTLED_BENCH + [("k2", "K", 8.0, 8.0, "SF", {"projection": {
        "rest_per_game": 8.0, "rest_sources": ("sleeper",), "sources": ("sleeper",)}})]
    assert build_advice(**roster_world(SETTLED_STARTERS, bench)).line_of("k2").reasons == ()


# -- every other manager ----------------------------------------------------------------


def league_world(teams, *, mine=3, matchups=None, users=None):
    """A whole league from {roster_id: (starters, bench)} tuples, for the league view."""
    from ffa.lineup.league import build_league_view

    players, projections, rosters = {}, {}, []
    for roster_id, entries in teams.items():
        starters, bench = entries[0], entries[1]
        ir = entries[2] if len(entries) > 2 else []
        owned = []
        for entry in [*starters, *bench, *ir]:
            pid, position, points, season = entry[0], entry[1], entry[2], entry[3]
            team = entry[4] if len(entry) > 4 else "SF"
            players[pid] = player(pid, position, team=team)
            projections[pid] = projection(pid, position, points, season=season, team=team)
            owned.append(pid)
        rosters.append({"roster_id": roster_id, "owner_id": f"u{roster_id}",
                        "players": owned, "reserve": [e[0] for e in ir],
                        "starters": [s[0] for s in starters]})
    return dict(
        league=LEAGUE, rosters=rosters,
        users=users if users is not None else [
            {"user_id": f"u{r}", "display_name": f"manager {r}"} for r in teams
        ],
        matchups=matchups if matchups is not None else [],
        projections=projections, players=players, week=9, kickoffs=KICKOFFS, now=NOW,
        my_roster_id=mine,
    ), build_league_view


def test_every_team_is_scored_the_same_way_your_own_is():
    world, build = league_world({
        3: (SETTLED_STARTERS, SETTLED_BENCH),
        4: (SETTLED_STARTERS, []),
    })
    view = build(**world)
    assert [t.roster_id for t in view.teams] == [3, 4]  # yours first
    mine = view.team(3)
    assert mine.is_mine and [s.slot for s in mine.seats] == SLOTS
    assert mine.total == pytest.approx(sum(s[2] for s in SETTLED_STARTERS))
    assert [l.player_id for l in mine.bench] == ["rb3", "wr4"]


def test_the_opponent_comes_second_and_is_marked():
    world, build = league_world(
        {3: (SETTLED_STARTERS, []), 4: (SETTLED_STARTERS, []), 5: (SETTLED_STARTERS, [])},
        matchups=[{"roster_id": 3, "matchup_id": 1}, {"roster_id": 5, "matchup_id": 1},
                  {"roster_id": 4, "matchup_id": 2}],
    )
    view = build(**world)
    assert [t.roster_id for t in view.teams] == [3, 5, 4]
    assert view.opponent.roster_id == 5 and not view.team(4).is_opponent


def test_a_lone_roster_in_its_matchup_has_no_opponent():
    """An odd number of teams gives someone a bye, which is not an error."""
    world, build = league_world({3: (SETTLED_STARTERS, [])},
                                matchups=[{"roster_id": 3, "matchup_id": 1}])
    assert build(**world).opponent is None


def test_the_matchup_lineup_wins_over_the_roster_one():
    """A roster's own `starters` is Sleeper's current week, not the week being shown."""
    world, build = league_world({3: (SETTLED_STARTERS, SETTLED_BENCH)})
    swapped = [s[0] for s in SETTLED_STARTERS]
    swapped[1] = "rb3"  # the manager has since benched rb1 for rb3
    world["matchups"] = [{"roster_id": 3, "starters": swapped,
                          "players": [s[0] for s in [*SETTLED_STARTERS, *SETTLED_BENCH]]}]
    view = build(**world)
    assert view.team(3).seats[1].line.player_id == "rb3"
    assert "rb1" in {l.player_id for l in view.team(3).bench}


def test_what_a_manager_has_left_on_his_bench_is_reported():
    """The most useful thing to know about an opponent on a Sunday morning."""
    starters = list(SETTLED_STARTERS)
    starters[1] = ("rb1", "RB", 2.0, 2.0)  # he is starting the wrong back
    world, build = league_world({3: ([*starters], [("rb9", "RB", 15.0, 15.0)])})
    card = build(**world).team(3)
    assert card.left_on_bench == pytest.approx(13.0)


def test_an_empty_slot_and_an_idle_starter_are_called_out():
    starters = list(SETTLED_STARTERS)
    starters[0] = ("qb", "QB", 0.0, 19.0, "PIT")  # on bye: PIT has no kickoff
    world, build = league_world({3: ([*starters], [])})
    world["matchups"] = [{"roster_id": 3, "starters": [s[0] for s in starters][:-1],
                          "players": [s[0] for s in starters]}]
    notes = build(**world).team(3).notes
    assert "1 empty starting slot" in notes
    assert "starting 1 player projected to score nothing" in notes


def test_a_team_is_named_by_its_manager_when_he_has_not_named_it():
    world, build = league_world(
        {3: (SETTLED_STARTERS, []), 4: (SETTLED_STARTERS, [])},
        users=[{"user_id": "u3", "display_name": "one", "metadata": {"team_name": "The Ones"}},
               {"user_id": "u4", "display_name": "two"}],
    )
    view = build(**world)
    assert (view.team(3).name, view.team(3).manager) == ("The Ones", "one")
    assert (view.team(4).name, view.team(4).manager) == ("two", "two")


def test_a_roster_whose_owner_has_left_still_has_a_name():
    world, build = league_world({3: (SETTLED_STARTERS, [])}, users=[])
    assert build(**world).team(3).name == "Roster 3"


# -- more than one league ---------------------------------------------------------------


class FakeLeagues:
    def __init__(self, names, fail=()):
        self._names = names
        self._fail = set(fail)

    def league(self, league_id):
        if league_id in self._fail:
            raise SleeperError(f"nope: {league_id}")
        return {"name": self._names[league_id]}


def two_league_config():
    return load_config(
        environ={"SLEEPER_USERNAME": "u", "SLEEPER_LEAGUE_ID": "111",
                 "SLEEPER_LEAGUE_IDS": "111, 222"},
        env_file=None,
    )


def test_the_configured_leagues_keep_their_order_with_the_default_first():
    config = two_league_config()
    assert config.league_ids == ("111", "222") and config.league_id == "111"
    refs = directory(FakeLeagues({"111": "First", "222": "Second"}), config)
    assert [(r.league_id, r.name, r.is_default) for r in refs] == [
        ("111", "First", True), ("222", "Second", False)
    ]


def test_a_list_on_its_own_supplies_the_default():
    config = load_config(environ={"SLEEPER_USERNAME": "u", "SLEEPER_LEAGUE_IDS": "777,888"},
                         env_file=None)
    assert config.league_id == "777" and config.league_ids == ("777", "888")


def test_a_league_that_cannot_be_read_does_not_break_the_picker():
    """One deleted or renamed league must not cost you the others."""
    refs = directory(FakeLeagues({"111": "First", "222": ""}, fail=["222"]), two_league_config())
    assert [r.available for r in refs] == [True, False]
    assert refs[1].label == "222"  # falls back to the id, so it can still be chosen


def test_a_league_can_be_named_instead_of_numbered():
    client, config = FakeLeagues({"111": "The Example Bowl", "222": "Dynasty"}), two_league_config()
    assert resolve(client, config, "Dynasty") == "222"
    assert resolve(client, config, "dynasty") == "222"  # case doesn't matter
    assert resolve(client, config, "example") == "111"  # nor does a partial name
    assert resolve(client, config, "222") == "222"  # an id still passes through
    assert resolve(client, config, None) == "111"  # and nothing means the default


def test_an_ambiguous_name_is_refused_rather_than_guessed():
    client = FakeLeagues({"111": "Dynasty A", "222": "Dynasty B"})
    with pytest.raises(UnknownLeague, match="more than one"):
        resolve(client, two_league_config(), "Dynasty")


def test_an_unknown_name_lists_what_is_configured():
    client = FakeLeagues({"111": "First", "222": "Second"})
    with pytest.raises(UnknownLeague, match="'First', 'Second'"):
        resolve(client, two_league_config(), "Third")


def test_a_player_in_a_reserve_slot_has_no_rate_from_here_either():
    """Both feeds keep publishing weekly rows for a player on IR.

    Found live: a back in an IR slot read 0.0 for the week -- correctly, he cannot be
    started -- and 2.6 a game for the rest of the season beside it, in the column that
    decides drops. The number is real and it is about a player this roster cannot play,
    so the card shows the same dash it shows for anyone nobody projects.
    """
    forward = {"projection": {"rest_per_game": 2.6, "playoff_per_game": 2.4}}
    world = roster_world(
        SETTLED_STARTERS,
        [("rb3", "RB", 9.0, 9.0, "SF", forward), ("wr4", "WR", 6.0, 6.0)],
        ir=[("hurt", "RB", 0.0, 44.0, "SF", forward)],
    )
    advice = build_advice(**world)
    hurt = next(l for l in advice.bench if l.player_id == "hurt")
    assert hurt.reserved == "IR" and hurt.reasons == ("in an IR slot",)
    assert hurt.points == 0.0 and hurt.rest is None and hurt.playoff is None

    # The dash belongs to the reserve slot, not to the feed: the same figures on a bench
    # player come through, which is what makes the IR card's silence mean something.
    healthy = next(l for l in advice.bench if l.player_id == "rb3")
    assert (healthy.rest, healthy.playoff) == (2.6, 2.4)


def test_an_add_worth_a_fraction_of_a_point_is_not_advice():
    """An add spends a waiver claim, a roster spot and usually somebody's place. A gain
    inside what the two feeds disagree about on one player does not pay for that."""
    world = roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                         free_agents=[("meh", "K", 7.3, 7.3)])  # the K starts at 7.0
    advice = build_advice(**world)
    assert [c.line.player_id for c in advice.adds] == [], "0.3 is not a reason to claim"

    better = roster_world(SETTLED_STARTERS, SETTLED_BENCH,
                          free_agents=[("good", "K", 8.2, 8.2)])
    assert [c.line.player_id for c in build_advice(**better).adds] == ["good"]


def test_the_watchlist_keeps_the_lower_bar_it_had():
    """Two floors, because they are two different numbers.

    An add's gain is this Sunday's points; the watchlist's is per game over every week
    still to be played, where a tenth sustained is most of a point of real value. A player
    who is not worth a claim today can still be worth watching, and one threshold for both
    made that impossible to say.
    """
    # Deliberately *between* the two floors: 0.2 of this Sunday against the kicker in the
    # lineup, and 0.3 a game over the weeks still to come. One threshold for both cannot
    # tell those apart, whichever value it takes.
    forward = {"projection": {"rest_per_game": 7.3, "playoff_per_game": 7.3}}
    world = roster_world(
        SETTLED_STARTERS, SETTLED_BENCH,
        free_agents=[("later", "K", 7.2, 7.2, "SF", forward)],
    )
    advice = build_advice(**world)
    assert [c.line.player_id for c in advice.adds] == [], "not worth a claim this week"
    assert "later" in [c.line.player_id for c in advice.watch], "but worth watching"


# -- moves that cannot pay off this week -------------------------------------------------


def _sunday_evening():
    """KC played yesterday; everyone else kicks off in two hours."""
    return SUNDAY - timedelta(hours=2), {**KICKOFFS, "KC": SUNDAY - timedelta(days=1)}


def test_a_player_whose_game_has_started_is_not_an_add_for_this_week():
    """His projection for the week is still in the feed, and none of it can be scored."""
    now, kickoffs = _sunday_evening()
    advice = build_advice(**roster_world(
        SETTLED_STARTERS, SETTLED_BENCH, now=now, kickoffs=kickoffs,
        free_agents=[("gone", "RB", 25.0, 25.0, "KC")]))
    assert not advice.adds
    assert [c.line.player_id for c in advice.watch] == ["gone"]  # still worth owning


@pytest.mark.parametrize("clears_at, expected", [
    (SUNDAY - timedelta(hours=1), ["fa"]),
    (SUNDAY + timedelta(hours=1), []),
])
def test_an_add_has_to_clear_waivers_before_his_own_kickoff(clears_at, expected):
    advice = build_advice(**roster_world(
        SETTLED_STARTERS, SETTLED_BENCH,
        free_agents=[("fa", "RB", 25.0, 25.0, "SF",
                      {"status": WAIVERS, "clears_at": clears_at})]))
    assert [c.line.player_id for c in advice.adds] == expected


def test_this_weeks_locks_do_not_reach_the_watchlist():
    """A locked bench player is unavailable on Sunday and yours for the rest of the season.

    Solved without him, a free agent no better than he is looks like an upgrade.
    """
    now, kickoffs = _sunday_evening()
    bench = [("mine", "RB", 0.0, 16.0, "KC"), ("wr4", "WR", 6.0, 6.0)]
    free = [("fa", "RB", 0.1, 12.5)]
    unlocked = build_advice(**roster_world(SETTLED_STARTERS, bench, free_agents=free))
    locked = build_advice(**roster_world(SETTLED_STARTERS, bench, free_agents=free,
                                         now=now, kickoffs=kickoffs))
    assert locked.lines["mine"].locked
    gains = [[(c.line.player_id, round(c.gain, 2)) for c in a.watch] for a in (unlocked, locked)]
    assert gains[0] == gains[1]


def test_a_swap_worth_nothing_is_not_listed_beside_a_real_one():
    """Two idle kickers are the same kicker, and a back does not come in for either."""
    starters = [("z_rb", "RB", 0.0, 9.0) if s[0] == "rb1"
                else ("z_k", "K", 0.0, 5.0) if s[0] == "k" else s for s in SETTLED_STARTERS]
    advice = build_advice(**roster_world(
        starters, [("rb3", "RB", 9.0, 9.0), ("a_k", "K", 0.0, 1.0)]))
    assert [(s.into.player_id, s.out.player_id, s.gain) for s in advice.swaps] == [
        ("rb3", "z_rb", 9.0)]
    assert advice.gain == pytest.approx(9.0)


def test_swaps_pair_players_who_fit_the_slot_and_never_lose_points():
    rng = random.Random(7)
    for _ in range(150):
        def some(prefix, count):
            return [(f"{prefix}{i}", rng.choice(("RB", "WR", "TE")), rng.randint(0, 20), 1.0)
                    for i in range(count)]
        starters = [(s[0], s[1], rng.randint(0, 20), 1.0) for s in SETTLED_STARTERS]
        advice = build_advice(**roster_world(starters, some("b", 5)))
        assert all(s.gain > -0.01 for s in advice.swaps)
        assert sum(s.gain for s in advice.swaps) == pytest.approx(
            advice.gain if advice.swaps else 0.0, abs=0.01)
