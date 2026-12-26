"""Command line entry point."""

import argparse
import json
import logging
import logging.handlers
import os
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.json import JSON
from rich.live import Live
from rich.logging import RichHandler
from rich.panel import Panel
from rich.table import Table

from . import espn
from .draft import board, ui
from .config import (
    DEFAULT_CACHE_DIR,
    Config,
    ConfigError,
    anthropic_credentials_available,
    load_config,
)
from .draft.session import (
    DraftView,
    load_exclusions,
    LiveSource,
    Recorder,
    ReplaySource,
    Session,
    SessionError,
    compute_view,
    load_recording,
    now_ms,
    open_session,
    recording_header,
    resolve_draft_id,
)
from .draft.shortlist import context_block
from .leagues import UnknownLeague, directory, resolve as resolve_league
from .lineup import ui as lineup_ui
from .lineup.advice import NoRosterError
from .lineup.source import LineupUnavailable, load_advice
from .sleeper import SleeperClient, SleeperError, SleeperRateLimited
from .waivers import ui as waivers_ui
from .waivers.status import UnsupportedWaivers, build_report, select_statuses
from .web import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    AppState,
    DraftFeed,
    LeagueDirectory,
    LineupFeed,
    WaiversFeed,
    make_http_server,
    urls,
)

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2

RATE_LIMIT_BACKOFF_SECONDS = 30.0
# Spec: a `recommend` that can't complete in 5s degrades to shortlist output rather than
# burn the clock. `watch` keeps research warm, so a warm result returns instantly.
RECOMMEND_DEADLINE_SECONDS = 5.0
FRAME_SECONDS = 1.0  # redraw (and tick the countdown) this often between polls
WAIVERS_SHOWN = 25
# The web app runs for months. Three of these is the most the log ever takes up.
LOG_BYTES = 5_000_000
LOG_BACKUPS = 2


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    console = Console()
    _setup_logging(args.verbose)
    try:
        return args.func(args, console)
    except ConfigError as exc:
        console.print(f"[bold red]{exc}")
        console.print("[dim]See .env.example for the expected settings.")
        return EXIT_CONFIG
    except (board.UnsupportedDraftError, board.MalformedDraftError) as exc:
        console.print(f"[bold red]{exc}")
        return EXIT_ERROR
    except (SleeperError, SessionError, espn.ESPNError, UnsupportedWaivers) as exc:
        console.print(f"[bold red]{exc}")
        return EXIT_ERROR
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped.")
        return EXIT_OK


# -- draft commands ------------------------------------------------------------------


def _exclusions(args, config: Config) -> list[str]:
    """--exclude plus anything in cache/exclude.txt."""
    return [*(getattr(args, "exclude", None) or []), *load_exclusions(config.cache_dir)]


def cmd_doctor(args, console: Console) -> int:
    config = _config_for(args)
    problems: list[str] = []

    table = Table(box=None, show_header=False)
    table.add_column(style="bold")
    table.add_column()
    table.add_row("username", config.sleeper_username)
    table.add_row("league_id", config.league_id or "[dim](unset)")
    table.add_row("draft_id override", config.draft_id or "[dim](unset)")
    table.add_row("model", config.model)
    table.add_row("poll interval", f"{config.poll_interval_seconds:g}s")
    table.add_row("research", f"concurrency {config.research_concurrency}, budget {config.research_budget}")
    table.add_row("anthropic key", 
                  "set" if config.anthropic_api_key
                  else "not set, using other Anthropic credentials" if anthropic_credentials_available()
                  else "[yellow]not set")
    console.print(table)

    client = SleeperClient(config.cache_dir)
    user = client.user(config.sleeper_username)
    console.print(f"\n[green]✓[/green] user [bold]{user.get('display_name')}[/bold] -> user_id {user['user_id']}")

    draft_id = resolve_draft_id(config, client)
    session = open_session(config, client)
    raw_draft = client.draft(draft_id)
    console.print(f"[green]✓[/green] draft_id [bold]{draft_id}[/bold]")
    if session.league_name:
        console.print(f"[green]✓[/green] league [bold]{session.league_name}[/bold] ({session.league_id})")
    else:
        console.print("[yellow]•[/yellow] no league attached (mock draft): roster slots come from draft settings")

    console.print("\n[bold]Raw draft settings[/bold] [dim](eyeball this before the draft)[/dim]")
    console.print(JSON(json.dumps(raw_draft.get("settings") or {}, sort_keys=True)))

    settings = board.parse_draft(raw_draft)
    console.print(
        f"[green]✓[/green] {settings.draft_type} draft, {settings.teams} teams, {settings.rounds} rounds, "
        f"pick timer {settings.pick_timer}s"
        + (f", reversal from round {settings.reversal_round}" if settings.reversal_round else "")
    )
    for warning in board.settings_warnings(settings):
        console.print(f"[yellow]![/yellow] {warning}")

    console.print(f"[green]✓[/green] scoring: {session.scoring_summary}")
    console.print(f"[green]✓[/green] starters: {session.requirements.describe()}")
    if session.requirements.ignored:
        console.print(f"[yellow]![/yellow] roster slots not modeled: {sorted(set(session.requirements.ignored))}")

    if settings.draft_order is None:
        console.print("[yellow]![/yellow] draft_order is not set yet (commissioner hasn't randomized). `watch` will poll for it.")
    else:
        slot = settings.draft_order.get(session.user_id)
        if slot is None:
            problems.append(
                f"{config.sleeper_username} (user_id {session.user_id}) is not in this draft's draft_order. "
                "Wrong league or a co-owner account? Use --slot N to override."
            )
            console.print(f"[red]✗[/red] {problems[-1]}")
        else:
            console.print(
                f"[green]✓[/green] your draft slot: [bold]{slot}[/bold] "
                f"(roster_id {settings.slot_to_roster_id.get(slot)})"
            )

    picks = client.picks(draft_id)
    traded = client.traded_picks(draft_id, pick_count=len(picks))
    console.print(f"[green]✓[/green] {len(picks)} picks made, {len(traded)} traded picks, status [bold]{settings.status}[/bold]")

    console.print(f"[green]✓[/green] player map: {len(session.players)} fantasy-relevant players, fetched {session.players_date}")

    note = _check_anthropic(config)
    console.print(f"[yellow]![/yellow] {note}" if note else f"[green]✓[/green] Anthropic credentials and model {config.model} look valid")

    if problems:
        console.print(f"\n[bold red]{len(problems)} problem(s) to fix before draft day.")
        return EXIT_ERROR
    console.print("\n[bold green]All checks passed.[/bold green] Next: run `ffa draft watch` against a mock draft.")
    return EXIT_OK


def cmd_watch(args, console: Console) -> int:
    config = _config_for(args)
    client = SleeperClient(config.cache_dir)
    session = open_session(config, client)
    _print_startup(console, session, client)

    recorder = None
    if args.record:
        recorder = Recorder(Path(args.record), recording_header(session, client))
        console.print(f"[dim]Recording raw snapshots to {args.record}")

    worker, research_off = _research_worker(config, console)
    try:
        return _run_loop(
            console,
            session,
            LiveSource(client, session.draft_id),
            interval=config.poll_interval_seconds,
            my_slot=args.slot,
            recorder=recorder,
            worker=worker,
            research_off=research_off,
            excluded=lambda: _exclusions(args, config),
        )
    finally:
        if worker is not None:
            worker.shutdown()


def cmd_shortlist(args, console: Console) -> int:
    config = _config_for(args)
    client = SleeperClient(config.cache_dir)
    session = open_session(config, client)
    view = compute_view(session, LiveSource(client, session.draft_id).poll(),
                        my_slot=args.slot, excluded=_exclusions(args, config))
    _print_shortlist(console, view)
    return EXIT_OK


def cmd_recommend(args, console: Console) -> int:
    """Research the shortlist and print a pick. Degrades to `shortlist` rather than stall."""
    config = _config_for(args)
    client = SleeperClient(config.cache_dir)
    session = open_session(config, client)
    view = compute_view(session, LiveSource(client, session.draft_id).poll(),
                        my_slot=args.slot, excluded=_exclusions(args, config))

    worker, research_off = _research_worker(config, console)
    view = replace(view, research_note=research_off)
    research, status = None, "off"
    if worker is not None:
        try:
            wait = args.wait
            with console.status(f"[cyan]Researching {len(view.shortlist.candidates)} candidates "
                                f"(up to {wait:g}s)…"):
                research = worker.wait(view, wait)
            status = worker.status(view)
            if research is None:
                console.print(
                    f"[yellow]Research didn't finish within {wait:g}s — showing the heuristic "
                    "shortlist. `ffa draft watch` keeps research warm ahead of your pick; "
                    "`--wait 60` waits longer.[/yellow]"
                )
                view = replace(view, research_note=worker.failure(view) or "timed out")
        finally:
            worker.shutdown()
    _print_shortlist(console, view, research=research, status=status)
    return EXIT_OK


def _research_worker(config: Config, console: Console):
    """The prefetch worker and None, or None and why research is off. Never fatal."""
    from .draft.research import build_worker  # imported late: an enhancement, not a dependency

    worker, note = build_worker(config)
    if worker is None:
        console.print(
            f"[dim]Research off: {note}. `shortlist` still prints a block to paste into Claude."
        )
    return worker, note


def cmd_replay(args, console: Console) -> int:
    recording = load_recording(args.file)
    session = recording.session()
    console.print(
        f"[dim]Replaying {len(recording.snapshots)} snapshots from {args.file} "
        f"(draft {session.draft_id}, player map {session.players_date})"
    )
    if args.snapshot is not None:
        if not 0 <= args.snapshot < len(recording.snapshots):
            raise SessionError(f"--snapshot must be 0..{len(recording.snapshots) - 1}")
        view = compute_view(session, recording.snapshots[args.snapshot], my_slot=args.slot)
        _print_shortlist(console, view)
        return EXIT_OK
    return _run_loop(
        console,
        session,
        ReplaySource(recording.snapshots),
        interval=args.delay,
        my_slot=args.slot,
        use_snapshot_clock=True,
    )


# -- waivers command -----------------------------------------------------------------


def cmd_waivers(args, console: Console) -> int:
    """Which unrostered players are free agents and which are on waivers, right now."""
    config = _config_for(args)
    if config.league_id is None and not args.league:
        raise ConfigError(["`ffa waivers` needs a league: pass --league or set SLEEPER_LEAGUE_ID."])
    client = SleeperClient(config.cache_dir)
    try:
        league_id = resolve_league(client, config, args.league)
    except UnknownLeague as exc:
        _close(client)
        console.print(f"[yellow]{exc}")
        return EXIT_ERROR
    report = build_report(client, league_id, datetime.now(timezone.utc), espn.week_kickoffs)
    shown = select_statuses(
        report.statuses,
        positions=args.pos or (),
        names=args.player or (),
        limit=None if args.player else args.limit,
    )
    if args.player and not shown:
        console.print(f"[yellow]No player matches {', '.join(args.player)}.")
        return EXIT_ERROR
    if args.json:
        print(json.dumps(waivers_ui.report_json(report, shown), indent=2))
    else:
        console.print(waivers_ui.header(report))
        console.print(waivers_ui.table(shown, report.now))
    return EXIT_OK


# -- lineup command -----------------------------------------------------------------


def cmd_lineup(args, console: Console) -> int:
    """What to change about the lineup for the week you can still change."""
    config = _config_for(args)
    if config.league_id is None and not args.league:
        raise ConfigError(["`ffa lineup` needs a league: pass --league or set SLEEPER_LEAGUE_ID."])
    client = SleeperClient(config.cache_dir)
    try:
        league_id = resolve_league(client, config, args.league)
    except UnknownLeague as exc:
        _close(client)
        console.print(f"[yellow]{exc}")
        return EXIT_ERROR
    try:
        advice, view, sources = load_advice(
            client,
            league_id=league_id,
            username=config.sleeper_username,
            now=datetime.now(timezone.utc),
            max_adds=args.adds,
        )
    except (LineupUnavailable, NoRosterError) as exc:
        console.print(f"[yellow]{exc}")
        return EXIT_ERROR
    finally:
        _close(client)
    if args.json:
        payload = lineup_ui.advice_json(advice, sources)
        payload["teams"] = lineup_ui.league_json(view)
        payload["playoffs"] = lineup_ui.playoffs_json(view)
        print(json.dumps(payload, indent=2))
    elif args.teams:
        console.print(lineup_ui.league_render(view))
    else:
        console.print(lineup_ui.render(advice, sources))
    return EXIT_OK


# -- serve command -------------------------------------------------------------------


def cmd_serve(args, console: Console) -> int:
    """Run the web app so a phone on the same network can read the same board."""
    config = _config_for(args)
    token = args.token or config.web_token
    opener, interval = None, None
    if args.replay:
        # One recording, replayed on a loop: lets you try the phone UI with no draft running.
        recording = load_recording(args.replay)
        session = recording.session()
        snapshots = recording.snapshots
        opener = lambda: (session, ReplaySource(snapshots))  # noqa: E731 - one line, used once
        interval = args.delay

    state = AppState(
        config=config,
        draft=DraftFeed(
            config,
            opener=opener,
            interval=interval,
            my_slot=args.slot,
            exclusions=lambda: _exclusions(args, config),
        ),
        waivers=WaiversFeed(config),
        lineup=LineupFeed(config),
        leagues=LeagueDirectory(config),
        token=token,
    )
    try:
        httpd = make_http_server(state, args.host, args.port)
    except OSError as exc:
        console.print(f"[bold red]Could not listen on {args.host}:{args.port} — {exc}")
        console.print("[dim]Another server may already be running; try --port 8766.")
        return EXIT_ERROR

    console.print(f"[bold]ffa serve[/bold] · poll every {state.draft.interval:g}s"
                  + (f" · replaying {args.replay}" if args.replay else "")
                  + (" · token required" if token else ""))
    console.print("[dim]Open this on your phone (same wi-fi):")
    for url in urls(args.host, args.port, token):
        console.print(f"  [bold cyan]{url}")
    if not token:
        console.print("[dim]Anyone on your network can read it; `--token SECRET` if that matters.")
    console.print("[dim]Ctrl-C to stop.")

    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        state.shutdown()
    return EXIT_OK


# -- shared plumbing -----------------------------------------------------------------


def _close(client) -> None:
    """Close a client if it can be; the test fakes stand in for one and cannot."""
    close = getattr(client, "close", None)
    if callable(close):
        close()


def _config_for(args) -> Config:
    """Load config, letting --user stand in for SLEEPER_USERNAME and --league for SLEEPER_LEAGUE_ID.

    One checkout, two managers: each runs their own `watch` against the same draft.
    """
    # A numeric --league stands in for SLEEPER_LEAGUE_ID here; a name cannot, because
    # resolving one needs a client. `resolve_league` does that, so a name is left alone and
    # the configured default keeps the config valid until it is resolved.
    league = getattr(args, "league", None)
    environ = {**os.environ, "SLEEPER_LEAGUE_ID": league} if league and league.isdigit() else None
    config = load_config(environ, env_file=args.env_file)
    user = getattr(args, "user", None)
    return replace(config, sleeper_username=user) if user else config


def _print_shortlist(console: Console, view: DraftView, research=None, status: str = "off") -> None:
    context = context_block(
        view.state,
        view.fill,
        view.shortlist,
        scoring_summary=view.session.scoring_summary,
        players=view.session.players,
        recent=view.recent,
        runs=view.runs,
    )
    ui.print_one_shot(console, view, context, research=research, research_status=status)


def _print_startup(console: Console, session: Session, client: SleeperClient) -> None:
    raw = client.draft(session.draft_id)
    console.print(
        f"[bold]ffa draft[/bold] · {session.league_name or 'mock draft'} · draft {session.draft_id} · "
        f"you are {session.display_name}"
    )
    console.print("[dim]raw draft settings:[/dim]")
    console.print(JSON(json.dumps(raw.get("settings") or {}, sort_keys=True)))


def _run_loop(
    console: Console,
    session: Session,
    source,
    *,
    interval: float,
    my_slot: int | None = None,
    recorder: Recorder | None = None,
    worker=None,
    research_off: str | None = None,
    excluded=None,
    use_snapshot_clock: bool = False,
    sleep=time.sleep,
    monotonic=time.monotonic,
    max_frames: int | None = None,
) -> int:
    """Poll, rebuild, render. Polls on `interval`; redraws every second so the clock ticks."""
    view: DraftView | None = None
    note: str | None = None
    next_poll = 0.0
    errors = 0
    frames = 0

    # screen=False keeps the final board on screen after Ctrl-C instead of restoring the
    # terminal; the Layout fills the window, so there is nothing to overflow.
    with Live(console=console, auto_refresh=False, screen=False) as live:
        while True:
            now = monotonic()
            if now >= next_poll:
                try:
                    snapshot = source.poll()
                    view = compute_view(session, snapshot, my_slot=my_slot,
                                        excluded=excluded() if excluded else ())
                    if recorder is not None and recorder.add(snapshot):
                        log.debug("recorded snapshot at %s picks", len(snapshot.picks))
                    note, errors = None, 0
                    next_poll = now + interval
                except SleeperRateLimited as exc:
                    errors += 1
                    wait = max(exc.retry_after or 0.0, RATE_LIMIT_BACKOFF_SECONDS * errors)
                    note = f"rate limited by Sleeper — backing off {wait:.0f}s"
                    next_poll = now + wait
                except SleeperError as exc:
                    errors += 1
                    note = f"{exc} (retry {errors})"
                    next_poll = now + interval * min(errors, 5)
                except board.UnsupportedDraftError:
                    raise  # the pick math can't work here at all; bail out loudly
                # A MalformedDraftError is one bad payload, not a bad draft: it falls through
                # to the retry below rather than ending the session.
                except Exception as exc:  # noqa: BLE001 - a live draft must not die on us
                    errors += 1
                    log.exception("Unexpected failure while rebuilding the board")
                    note = f"internal error: {exc} (see {DEFAULT_CACHE_DIR / 'ffa.log'})"
                    next_poll = now + interval * min(errors, 5)

            frames += 1
            if view is not None:
                research, status = None, "off"
                if worker is None:
                    view = replace(view, research_note=research_off)
                else:
                    # Start research for the current shortlist now, during someone else's
                    # pick, so it is already warm when the clock comes round.
                    worker.ensure(view)
                    research, status = worker.get(view), worker.status(view)
                    if status == "failed":
                        view = replace(view, research_note=worker.failure(view))
                frame_ms = view.fetched_at_ms if use_snapshot_clock else now_ms()
                live.update(
                    ui.dashboard(view, now_ms=frame_ms, note=note, width=console.width,
                                 height=console.height, research=research, research_status=status),
                    refresh=True,
                )
                if view.state.is_complete or getattr(source, "finished", False):
                    break
            else:
                # Nothing rendered yet: say why rather than showing an empty screen.
                live.update(Panel(note or "Waiting for the first poll...", style="yellow"), refresh=True)
            if max_frames is not None and frames >= max_frames:
                break
            sleep(max(0.05, min(FRAME_SECONDS, next_poll - monotonic())))

    if view is not None and view.state.is_complete:
        console.print("[dim]Draft complete.")
    return EXIT_OK


def _check_anthropic(config: Config) -> str | None:
    """Preflight the research credentials; returns a warning string or None when healthy."""
    if not config.anthropic_api_key and not anthropic_credentials_available():
        return "no Anthropic credentials (ANTHROPIC_API_KEY is not set) — `recommend` will be unavailable, `shortlist` still works."
    try:
        import anthropic
    except ImportError:  # pragma: no cover - dependency is declared
        return "the `anthropic` package is not installed."
    try:
        # No key means the SDK resolves its own credentials, as the research client does.
        client = anthropic.Anthropic(
            **({"api_key": config.anthropic_api_key} if config.anthropic_api_key else {}))
        client.models.retrieve(config.model)
    except anthropic.AuthenticationError:
        return "the Anthropic credentials were rejected (401)."
    except anthropic.NotFoundError:
        return f"model {config.model!r} was not found — set FFA_MODEL to a model your key can use."
    except anthropic.AnthropicError as exc:
        return f"could not reach the Anthropic API: {exc}"
    return None


def _setup_logging(verbose: bool) -> None:
    DEFAULT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        DEFAULT_CACHE_DIR / "ffa.log", maxBytes=LOG_BYTES, backupCount=LOG_BACKUPS)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    file_handler.setLevel(logging.DEBUG)
    # Warnings go to stderr, because stdout is the output: `ffa lineup --json | jq` breaks
    # on a line of log text in front of the document, and the warning that found this one
    # fires whenever a feed serves a corrupt weekly row, which is not rare enough to live
    # with. Rich's default console is stdout, so it has to be said explicitly.
    console_handler = RichHandler(console=Console(stderr=True), show_path=False,
                                  show_time=False,
                                  level=logging.INFO if verbose else logging.WARNING)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler], force=True)
    # A line per socket event, which was five lines in six of the log and none of its use.
    # `httpx` still logs one line a request.
    logging.getLogger("httpcore").setLevel(logging.INFO)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    # Shared options are accepted on either side of the subcommand; SUPPRESS keeps the
    # subparser copy from clobbering a value given before it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file", type=Path, default=argparse.SUPPRESS, help="defaults to ./.env")
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
                        help="log at INFO to the console")

    parser = argparse.ArgumentParser(
        prog="ffa", parents=[common], description="Fantasy football assistant for Sleeper leagues."
    )
    tools = parser.add_subparsers(dest="tool", required=True)

    draft = tools.add_parser("draft", parents=[common], help="live assistant for Sleeper snake drafts")
    sub = draft.add_subparsers(dest="command", required=True)

    slot_help = "view the board as this draft slot (mock drafts, replays, co-owner accounts)"
    user_help = "Sleeper username to run as, overriding SLEEPER_USERNAME"

    doctor = sub.add_parser("doctor", parents=[common],
                            help="validate config, resolve IDs, dump raw draft settings")
    doctor.add_argument("--user", help=user_help)
    doctor.set_defaults(func=cmd_doctor)

    watch = sub.add_parser("watch", parents=[common], help="live board, polled continuously")
    watch.add_argument("--slot", type=int, help=slot_help)
    watch.add_argument("--record", type=Path, help="append raw API snapshots to this file")
    watch.add_argument("--user", help=user_help)
    watch.add_argument("--exclude", action="append", metavar="NAME",
                            help="keep a player off the board (repeatable); also reads cache/exclude.txt")
    watch.set_defaults(func=cmd_watch)

    shortlist = sub.add_parser("shortlist", parents=[common],
                               help="one-shot candidates plus a pasteable context block")
    shortlist.add_argument("--slot", type=int, help=slot_help)
    shortlist.add_argument("--user", help=user_help)
    shortlist.add_argument("--exclude", action="append", metavar="NAME",
                            help="keep a player off the board (repeatable); also reads cache/exclude.txt")
    shortlist.set_defaults(func=cmd_shortlist)

    recommend = sub.add_parser("recommend", parents=[common],
                               help="one-shot researched recommendation")
    recommend.add_argument("--slot", type=int, help=slot_help)
    recommend.add_argument("--wait", type=float, default=RECOMMEND_DEADLINE_SECONDS,
                           help="seconds to wait for research before degrading to the shortlist")
    recommend.add_argument("--user", help=user_help)
    recommend.add_argument("--exclude", action="append", metavar="NAME",
                            help="keep a player off the board (repeatable); also reads cache/exclude.txt")
    recommend.set_defaults(func=cmd_recommend)

    replay = sub.add_parser("replay", parents=[common], help="replay a recording offline, no network")
    replay.add_argument("file", type=Path)
    replay.add_argument("--snapshot", type=int, help="render just this snapshot index")
    replay.add_argument("--delay", type=float, default=1.0, help="seconds between frames")
    replay.add_argument("--slot", type=int, help=slot_help)
    replay.set_defaults(func=cmd_replay)

    waivers = tools.add_parser("waivers", parents=[common],
                               help="which unrostered players are free agents and which are on waivers")
    waivers.add_argument("--league", help="Sleeper league ID, or the name of one listed in SLEEPER_LEAGUE_IDS. Defaults to SLEEPER_LEAGUE_ID.")
    waivers.add_argument("--pos", action="append", metavar="POS", help="only these positions (repeatable)")
    waivers.add_argument("--player", action="append", metavar="NAME",
                         help="look players up by name, rostered or not (repeatable)")
    waivers.add_argument("--limit", type=int, default=WAIVERS_SHOWN,
                         help="rows to show when not looking players up (default %(default)s)")
    waivers.add_argument("--json", action="store_true", help="print JSON instead of a table")
    waivers.set_defaults(func=cmd_waivers)

    lineup = tools.add_parser("lineup", parents=[common],
                              help="what to change about your lineup this week, and who to add")
    lineup.add_argument("--league", help="Sleeper league ID, or the name of one listed in SLEEPER_LEAGUE_IDS. Defaults to SLEEPER_LEAGUE_ID.")
    lineup.add_argument("--user", help=user_help)
    lineup.add_argument("--adds", type=int, default=None, metavar="N",
                        help="how many waiver adds to rank (default 6)")
    lineup.add_argument("--teams", action="store_true",
                        help="every manager's lineup as set, instead of advice on your own")
    lineup.add_argument("--json", action="store_true", help="print JSON instead of tables")
    lineup.set_defaults(func=cmd_lineup)

    serve = tools.add_parser("serve", parents=[common],
                             help="run both tools as a web app you can open on your phone")
    serve.add_argument("--host", default=DEFAULT_HOST,
                       help="bind address (default %(default)s: every interface, so the phone can reach it)")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT, help="default %(default)s")
    serve.add_argument("--token", help="require this token on every request (or set FFA_WEB_TOKEN)")
    serve.add_argument("--league", help="Sleeper league ID, overriding SLEEPER_LEAGUE_ID")
    serve.add_argument("--user", help=user_help)
    serve.add_argument("--slot", type=int, help=slot_help)
    serve.add_argument("--exclude", action="append", metavar="NAME",
                       help="keep a player off the board (repeatable); also reads cache/exclude.txt")
    serve.add_argument("--replay", type=Path, metavar="FILE",
                       help="serve a recorded draft instead of a live one; the draft tab then "
                            "needs no network")
    serve.add_argument("--delay", type=float, default=3.0,
                       help="seconds between replay frames (default %(default)s)")
    serve.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    args.env_file = getattr(args, "env_file", Path(".env"))
    args.verbose = getattr(args, "verbose", False)
    return args


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
