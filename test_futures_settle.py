#!/usr/bin/env python3
"""Futures settle by themselves (futures_settle.py).

    python3 test_futures_settle.py          # offline
    python3 test_futures_settle.py --live   # also asks ESPN about 2026

The offline cases are shaped like ESPN's real answers (Dec 18 2026); the
live check asks the real scoreboard and awards about the three markets
settled by hand that day, and must come up with the same winners: Utah
(Big 12), Wake Forest (ACC), Jeremiah Smith (Heisman).
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import futures_settle as fs  # noqa: E402

checks = failures = 0


def check(name, got, want):
    global checks, failures
    checks += 1
    if got != want:
        failures += 1
        print(f"FAIL {name}: {got!r} != {want!r}")


def game(note, home, away, home_won, done=True, series=None):
    c = {"notes": [{"headline": note}] if note else [],
         "competitors": [{"team": {"id": home}, "winner": home_won},
                         {"team": {"id": away}, "winner": not home_won}]}
    if series is not None:
        c["series"] = {"completed": series}
    return {"status": {"type": {"completed": done}}, "competitions": [c]}


# ── Which note decides which market ──
p = fs.title_pattern
check("Big 12 note", bool(__import__("re").search(
    p("ncaaf", "Big 12 Champion"), "Edward Jones Big 12 Championship")), True)
check("SEC is not ACC", bool(__import__("re").search(
    p("ncaaf", "SEC Champion"), "ACC Championship")), False)
check("national title", p("ncaaf", "National Champion") is not None, True)
check("semis are not one game", p("ncaaf", "Reach the Playoff Semifinals"), None)
check("Heisman is not a game", p("ncaaf", "Heisman Trophy"), None)
check("NFL division is manual", p("nfl", "AFC East"), None)
check("NBA division is manual", p("nba", "Central Division"), None)

# ── Title games ──
week = [game("Edward Jones Big 12 Championship", "254", "2641", True),
        game("ACC Championship", "2390", "154", False),
        game(None, "1", "2", True)]
check("Big 12 → Utah", fs.title_winner(week, p("ncaaf", "Big 12 Champion"),
                                       False), "t254")
check("ACC → Wake Forest", fs.title_winner(week, p("ncaaf", "ACC Champion"),
                                           False), "t154")
check("SEC not played here", fs.title_winner(week, p("ncaaf", "SEC Champion"),
                                             False), None)
check("not finished yet", fs.title_winner(
    [game("Super Bowl LXI", "17", "26", True, done=False)],
    p("nfl", "Super Bowl Champion"), False), None)
check("Super Bowl", fs.title_winner(
    [game("Super Bowl LX", "17", "26", False)],
    p("nfl", "Super Bowl Champion"), False), "t26")
finals = [game("NBA Finals - Game 4", "18", "24", True, series=False),
          game("NBA Finals - Game 5", "24", "18", False, series=True)]
check("NBA title: the game that won the series", fs.title_winner(
    finals, p("nba", "NBA Champion"), True), "t18")
check("NBA title: series still going", fs.title_winner(
    finals[:1], p("nba", "NBA Champion"), True), None)
check("two different winners: nothing", fs.title_winner(
    [game("AFC Championship", "7", "17", True),
     game("AFC Championship", "7", "17", False)],
    p("nfl", "AFC Champion"), False), None)


# ── Awards ──
def award(name, *ids):
    return {"name": name, "winners": [
        {"athlete": {"$ref": f"http://x/athletes/{i}?lang=en"}} for i in ids]}


awards = [award("Fred Biletnikoff Award", "5079720"),
          award("Heisman Memorial Trophy", "5079720"),
          award("MVP", "4278073"), award("All-NBA 1st Team", "1", "2")]
check("Heisman", fs.award_winner(awards, "Heisman Memorial Trophy"),
      "a5079720")
check("NBA MVP", fs.award_winner(awards, "MVP"), "a4278073")
check("not awarded yet", fs.award_winner(awards, "NFL MVP"), None)
check("a team of winners is not one", fs.award_winner(
    awards, "All-NBA 1st Team"), None)

# ── Noticing ──
prior = {"markets": [{"id": "4092", "name": "Big 12 Champion"},
                     {"id": "2758", "name": "National Champion"}]}
fresh = {"markets": [{"id": "2758", "name": "National Champion"}]}
check("a vanished market", fs.dropped(prior, fresh), {"4092": "Big 12 Champion"})
check("first copy ever", fs.dropped(None, fresh), {})

# ── One pass ──
now = dt.datetime(2026, 12, 6, 12, tzinfo=dt.timezone.utc)


def fake(url):
    if "awards" in url:
        return {"items": []}
    return {"events": week if "20261205" in url else []}


logs = []
pending = {
    "ncaaf:4092": {"name": "Big 12 Champion", "season": 2026,
                   "since": "2026-12-06T00:00:00Z"},
    "ncaaf:11071": {"name": "ACC Champion", "season": 2026,
                    "since": "2026-12-06T00:00:00Z"},
    "ncaaf:2758": {"name": "National Champion", "season": 2026,
                   "since": "2026-12-06T00:00:00Z"},
    "nfl:2740": {"name": "AFC East", "season": 2026,
                 "since": "2026-11-01T00:00:00Z"},
    "nfl:2739": {"name": "AFC West", "season": 2026,
                 "since": "2026-12-01T00:00:00Z"},
}
results, left, changed = fs.settle({"ncaaf:11071": "t9999"}, pending, now,
                                   get=fake, log=logs.append)
check("Big 12 settled", results.get("ncaaf:4092"), "t254")
check("a result by hand is kept", results.get("ncaaf:11071"), "t9999")
check("what's left waiting", sorted(left), ["ncaaf:2758", "nfl:2739"])
check("a manual market drops off after 14 days, said so",
      any("nfl:2740" in l and "by hand" in l for l in logs), True)
check("changed", changed, True)
check("inputs left alone", "ncaaf:4092" in pending, True)


def broken(url):
    raise OSError("ESPN down")


_, left, changed = fs.settle({}, {"ncaaf:2758": pending["ncaaf:2758"]}, now,
                             get=broken, log=lambda _: None)
check("ESPN down: still waiting", sorted(left), ["ncaaf:2758"])
check("ESPN down: nothing to write", changed, False)

# ── update_cache wiring: one masked write of both fields ──
import update_cache  # noqa: E402

writes = []
update_cache.fs_get = lambda tok, path: {"fields": {
    "json": {"stringValue": '{"ncaaf:15234": "a5079720"}'}}}
update_cache._fs_patch = lambda tok, path, fields, mask=None: writes.append(
    (path, sorted(fields), mask))
update_cache.settle_futures("tok", {"ncaaf:4092": {
    "name": "Big 12 Champion", "season": 2026}}, now=now, get=fake)
check("writes futures_results, both fields, masked", writes,
      [("cache/futures_results", ["json", "pending"], ["json", "pending"])])
writes.clear()
update_cache.settle_futures("tok", {}, now=now, get=fake)
check("nothing waiting: no write", writes, [])

# ── Live: this season's three, from ESPN itself ──
if "--live" in sys.argv:
    for league, name, day, want in [
            ("ncaaf", "Big 12 Champion", dt.date(2026, 12, 6), "t254"),
            ("ncaaf", "ACC Champion", dt.date(2026, 12, 7), "t154"),
            ("ncaaf", "Heisman Trophy", dt.date(2026, 12, 13), "a5079720")]:
        check(f"live {name}", fs.find_winner(league, name, 2026, day), want)

print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
