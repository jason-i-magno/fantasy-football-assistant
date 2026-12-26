"""The phone UI in a real browser: the real page and server, over the fakes in test_web.

`app.js` has state -- which league, which team, which answer is newest, how old it is --
and none of that is visible to a test that only reads the JSON. These are the ways it has
gone wrong. They need Playwright and a Chromium, which are in their own dependency group:

    uv run --isolated --group browser --python 3.14+gil playwright install --only-shell chromium
    uv run --isolated --group browser --python 3.14+gil pytest tests/test_browser.py

Without them the whole file is skipped, unless FFA_REQUIRE_BROWSER is set. CI sets it, so
that a browser that would not start cannot pass for a UI that works.
"""

import os
import re
import sys
import threading
from dataclasses import replace

import pytest

from ffa.lineup.source import LineupUnavailable
from ffa.playoffs import PlayoffPicture
from ffa.web import make_http_server
from ffa.web.state import LINEUP_TTL_SECONDS, LeagueDirectory
from test_web import _advice_loader, _FakeLeagues, build_state, make_config

REQUIRED = bool(os.environ.get("FFA_REQUIRE_BROWSER"))
LEAGUES = {"123": "First", "456": "Second"}
TOKEN = "s3cret; ü"
PHONE = {"width": 390, "height": 844}
MINUTE = 60 * 1000


def _unavailable(reason: str):
    if REQUIRED:
        pytest.fail(f"FFA_REQUIRE_BROWSER is set and {reason}", pytrace=False)
    pytest.skip(reason)


@pytest.fixture(scope="module")
def browser():
    # Before the import: greenlet, which Playwright's sync API runs on, crashes the whole
    # interpreter on a free-threaded build rather than raising anything.
    if not getattr(sys, "_is_gil_enabled", lambda: True)():
        _unavailable("Playwright cannot run on free-threaded Python")
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        _unavailable("Playwright is not installed")
    with sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch(timeout=20_000)
        except Error as exc:
            _unavailable(f"Chromium would not start: {exc.message.splitlines()[0]}")
        yield chromium
        chromium.close()


class Phone:
    """One server and one page looking at it, with a hand on what the network does."""

    def __init__(self, state, clock, server, page):
        self.state, self.clock, self.page = state, clock, page
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.asked: list[str] = []  # the league each /api/lineup request was for
        self.down = False  # the lineup loader fails while this is set
        self.held: dict[str, list] = {}  # leagues whose answers are being kept back
        self.errors: list[str] = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.route("**/*", self._route)

    def _route(self, route):
        url = route.request.url
        if not url.startswith(self.url):
            self.errors.append(f"asked for {url}")
            return route.abort()
        if "/api/lineup" in url:
            league = (re.search(r"league=(\d+)", url) or ("", "123"))[1]
            self.asked.append(league)
            if league in self.held:
                self.held[league].append(route)
                return None
        return route.continue_()

    def hold(self, league):
        self.held[league] = []

    def release(self, league):
        """Let the held answers through, and return once the page has had them."""
        routes = self.held.pop(league)
        assert routes, f"nothing was asked about league {league}"
        for route in routes:
            with self.page.expect_response(lambda r: f"league={league}" in r.url) as got:
                route.continue_()
            got.value.finished()
        self.page.evaluate("() => new Promise(done => requestAnimationFrame(() => done()))")

    def open(self, path="/"):
        self.page.goto(self.url + path)

    def tab(self, name):
        self.page.click(f'[data-tab="{name}"]')

    def league(self, league_id):
        self.page.click(f'[data-league="{league_id}"]')

    def shows(self, selector, text):
        self.page.locator(selector, has_text=text).wait_for(state="visible")

    def visible(self, selector):
        return self.page.is_visible(selector)

    def pass_time(self, ms):
        """On the phone and on the server, so the server's own cache expires too."""
        self.clock.advance(ms / 1000)
        self.page.clock.run_for(ms)


@pytest.fixture
def phone(browser, recording, request):
    """Two leagues that differ on screen: the second has a race this tool will not model."""
    options = getattr(request, "param", {})
    build = _advice_loader([])

    def load(client, *, league_id, **kwargs):
        if handle.down:
            raise LineupUnavailable("Sleeper is down.")
        advice, view, sources = build(client, league_id=league_id, **kwargs)
        name = LEAGUES[league_id]
        view = replace(view, league_name=name, teams=tuple(
            replace(team, name=f"{name} team {team.roster_id}") for team in view.teams))
        if name == "Second":
            view = replace(view, playoffs=PlayoffPicture(
                spots=1, final_week=10, weeks_left=(), games_left=0, trials=0,
                notes=("not modelled here",)))
        return replace(advice, league_name=name), view, sources

    config = make_config(SLEEPER_LEAGUE_IDS=", ".join(LEAGUES))
    state, clock, _ = build_state(recording, config=config, lineup_loader=load, **options)
    state.leagues = LeagueDirectory(config, client_factory=lambda: _FakeLeagues(LEAGUES),
                                    monotonic=clock)
    server = make_http_server(state, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    context = browser.new_context(viewport=PHONE, locale="en-US")
    context.set_default_timeout(5_000)
    page = context.new_page()
    page.clock.install()
    handle = Phone(state, clock, server, page)
    try:
        yield handle
        assert handle.errors == []
    finally:
        context.close()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_every_tab_draws(phone):
    phone.open()
    phone.shows("#lineup-summary-card", "First · NFL week 9")
    phone.shows("#lineup-card", "QB")
    phone.tab("league")
    phone.shows("#playoff-card", "Playoff race")
    assert phone.visible("#playoff-watch-block") and phone.visible("#playoff-odds-block")
    phone.tab("waivers")
    phone.shows("#waivers-card", "Free Back")
    phone.tab("draft")
    phone.shows("#board-card", "1.01")
    assert not phone.visible("#league-chips")  # the draft follows DRAFT_ID, not the picker


@pytest.mark.parametrize("phone", [{"token": TOKEN}], indirect=True)
def test_a_token_opens_the_app_and_the_bookmark_after_it(phone):
    """The browser asks for the script itself, and used to be refused it."""
    phone.page.goto(phone.url + "/?token=" + "s3cret%3B%20%C3%BC")
    phone.shows("#lineup-summary-card", "First")
    assert phone.page.url == phone.url + "/#lineup"  # and so out of screenshots
    phone.open()
    phone.shows("#lineup-summary-card", "First")


def test_switching_league_leaves_nothing_of_the_last_one(phone):
    phone.open()
    phone.tab("league")
    phone.shows("#league-team-card", "First team")
    phone.page.locator("#team-chips .chip").nth(1).click()
    assert phone.page.evaluate("localStorage.getItem('ffa-team')")

    phone.hold("456")
    phone.league("456")
    phone.shows("#league-team-card", "Reading the league")
    assert not phone.visible("#playoff-card") and not phone.visible("#team-chips")
    assert not phone.page.evaluate("localStorage.getItem('ffa-team')")  # ids are per league

    phone.release("456")
    phone.shows("#league-team-card", "Second team")
    phone.shows("#playoff-card", "not modelled here")
    assert not phone.visible("#playoff-odds-block") and not phone.visible("#playoff-watch-block")


def test_a_late_answer_does_not_draw_over_a_newer_one(phone):
    phone.open()
    phone.shows("#lineup-summary-card", "First")
    phone.hold("456")
    phone.league("456")
    phone.league("123")
    phone.shows("#lineup-summary-card", "First")
    phone.release("456")
    assert "Second" not in phone.page.inner_text("#lineup-summary-card")


def test_advice_left_on_screen_is_fetched_again_once_it_is_old(phone):
    phone.open()
    phone.shows("#lineup-summary-card", "First")
    phone.pass_time(LINEUP_TTL_SECONDS * 1000 - MINUTE)
    assert len(phone.asked) == 1  # the server would only have sent the same one
    with phone.page.expect_response("**/api/lineup*"):
        phone.pass_time(MINUTE + 2000)
    assert len(phone.asked) == 2


def test_advice_that_could_not_be_refreshed_does_not_look_current(phone):
    phone.open()
    phone.shows("#lineup-summary-card", "First")
    phone.down = True
    with phone.page.expect_response("**/api/lineup*"):
        phone.pass_time(LINEUP_TTL_SECONDS * 1000 + 2000)
    phone.shows("#lineup-banner", "Sleeper is down.")
    phone.shows(".statusline.down", "as of")
    phone.shows("#lineup-summary-card", "First")  # still there: old advice beats none


def test_the_chosen_league_survives_a_failed_league_list(phone):
    phone.open()
    phone.league("456")
    phone.shows("#lineup-summary-card", "Second")
    phone.page.route("**/api/leagues", lambda route: route.fulfill(
        status=503, json={"ok": False, "error": "down"}))
    with phone.page.expect_response("**/api/leagues"):
        phone.open()
    phone.shows("#lineup-summary-card", "Second")
    assert phone.asked[-1] == "456"
