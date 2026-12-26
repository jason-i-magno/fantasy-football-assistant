# Backlog

From a full read of the repository on 2026-12-23. Every bug below was shown to happen on the
code as it was, by a live run, a test that fails there or a browser, except W4 and W5, which
were found by reading.

Priority: **P1** gives a wrong answer or breaks a feature, **P2** is wrong in a narrower
case or degrades badly, **P3** is an improvement.

## Lineup and playoff race

Addressed in #33.

| ID | P | Item |
|----|---|------|
| L1 | P1 | The playoff race refuses to draw once the fantasy playoffs start: `reconciles` counts playoff weeks in `last_scored_leg` as regular-season games. |
| L2 | P1 | A failed fixtures fetch becomes an empty week, so the "guaranteed" clinch numbers are computed on a short schedule with nothing on the card saying so. |
| L3 | P1 | "Add this week" recommends players who cannot score this week: their game has kicked off, or they clear waivers after it does. |
| L4 | P1 | "Worth owning" solves the rest of the season under this Sunday's locks, so your own locked bench players do not count against a claim. |
| L5 | P2 | Swaps list changes worth 0.0 and pair players across positions (a back "for" a kicker) when several starters project the same. |
| L6 | P2 | The lineup as set is looked up with a different owner/co-owner rule from the roster being advised, and a null starter shifts every later slot. |
| L7 | P2 | After a league's final week the tool goes on advising on an NFL week the league does not play. |
| L8 | P3 | The card says the preseason row is "the floor under a drop"; it is only a last resort now. |

## Web app

Addressed in #34.

| ID | P | Item |
|----|---|------|
| W1 | P1 | `--token` breaks the app: `index.html` loads `/app.js` and `/styles.css` without the token, and both come back 401. |
| W2 | P1 | Lineup advice is fetched once per page load and never again, so a phone reopened on Sunday shows Thursday's advice marked live. |
| W3 | P1 | Switching league can show the wrong league: late responses overwrite newer ones, old cards stay up, the saved team id carries over, and the race keeps the last league's odds. |
| W4 | P2 | The token is written to `cache/ffa.log` in request lines and compared with `==`. |
| W5 | P2 | The draft session is opened once per process, so a server up for months never sees a new draft or a fresh player map. |

## Clients, CLI and draft

Addressed in #35.

| ID | P | Item |
|----|---|------|
| C1 | P1 | An empty player-map response is cached to disk for the whole day. |
| C2 | P2 | Concurrent builds share one temporary filename for the player cache (and the ESPN pages) and crash each other. |
| C3 | P2 | `recommend` prints after 5s, then the process hangs until the research call ends (up to 90s). |
| C4 | P2 | `ffa.log` grows without limit, nearly all of it HTTP debug lines, and the test suite writes to the real one. |
| C5 | P2 | An unexpected error in a research job leaves it "researching" forever. (A pick outside the shortlist is also accepted; that is deliberate and has a test, so it stays.) |
| C6 | P2 | A malformed ESPN payload fails the whole build instead of costing the second opinion. |
| C7 | P3 | `replay` on a missing or truncated recording is a traceback. |
| C8 | P3 | `doctor` says research is unavailable when credentials other than `ANTHROPIC_API_KEY` would work. |
| C9 | P3 | ESPN projections omit per-position reception bonuses, so TE-premium leagues blend a short number. |
| C10 | P3 | A dual-eligible player can hold the only slot a teammate fits, inventing an open starter in the draft tool. |

## Tests

Addressed in #37.

| ID | P | Item |
|----|---|------|
| N1 | P3 | `app.js` has no behavioural tests. A headless-browser check would have caught W1 to W3. |

## Not started

| ID | P | Item |
|----|---|------|
| N2 | P3 | Store each week's projections, so `PROJECTION_WEIGHT` in `strength.py` can be measured instead of assumed. |
| N3 | P3 | Model custom daily waivers, league-median games and divisions, which are refused today. |
