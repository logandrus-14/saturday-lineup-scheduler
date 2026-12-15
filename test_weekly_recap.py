#!/usr/bin/env python3
"""Checks for weekly_recap.py — the Sunday-morning recap push."""
import datetime as dt
import sys

import weekly_recap as wr

failures = checks = 0


def check(name, got, want):
    global failures, checks
    checks += 1
    if got != want:
        failures += 1
        print(f"FAIL {name}: {got!r} != {want!r}")


UTC = dt.timezone.utc
MT = -7 * 60
ET = -5 * 60

# Sunday Dec 13 2026, 9:05am Mountain = 16:05Z.
sun_9 = dt.datetime(2026, 12, 13, 16, 5, tzinfo=UTC)
check("9am Mountain on Sunday: due, Sun Dec 6 to Sun Dec 13 (Mountain)",
      wr.week_due(sun_9, MT),
      (dt.datetime(2026, 12, 6, tzinfo=dt.timezone(dt.timedelta(minutes=MT))),
       dt.datetime(2026, 12, 13, tzinfo=dt.timezone(dt.timedelta(minutes=MT)))))
check("8:59am: not yet", wr.week_due(sun_9 - dt.timedelta(minutes=6), MT),
      None)
check("an Eastern player got theirs two hours earlier",
      wr.week_due(dt.datetime(2026, 12, 13, 14, 0, tzinfo=UTC), ET) is not None,
      True)
check("Saturday: never", wr.week_due(
    dt.datetime(2026, 12, 12, 17, 0, tzinfo=UTC), MT), None)
check("9pm Sunday: too late", wr.week_due(
    dt.datetime(2026, 12, 14, 4, 0, tzinfo=UTC), MT), None)
check("cheap look: Saturday is never", wr.could_be_due(
    dt.datetime(2026, 12, 12, 20, 0, tzinfo=UTC)), False)
check("cheap look: Sunday morning UTC", wr.could_be_due(sun_9), True)
check("cheap look: Monday 3am UTC (Sunday evening in Hawaii)",
      wr.could_be_due(dt.datetime(2026, 12, 14, 3, 0, tzinfo=UTC)), True)

# ── counting the week as the app does (weekNet) ─────────────────────────
frm, to = wr.week_due(sun_9, MT)


def leg(gid, start, home=True):
    return {"gameId": gid, "season": 2026, "week": 1, "market": "moneyline",
            "home": home, "homeTeam": "BYU", "awayTeam": "Utah", "line": 0,
            "price": 100, "_start": start}


games = {"g1": {"final": True, "home": 30, "away": 20},
         "g2": {"final": True, "home": 10, "away": 20},
         "g3": {"final": False}, "old": {"final": True, "home": 1, "away": 0}}
game_of = lambda l: games.get(l["gameId"])
start_of = lambda l: l["_start"]
slips = [
    {"id": "a", "legs": [leg("g1", "2026-12-07T01:00:00Z")], "stake": 100.0,
     "createdAt": "2026-12-06T20:00:00Z"},  # won +100
    {"id": "b", "legs": [leg("g2", "2026-12-10T01:00:00Z")], "stake": 50.0,
     "createdAt": "2026-12-09T20:00:00Z"},  # lost −50
    {"id": "c", "legs": [leg("g2", "2026-12-10T01:00:00Z")], "stake": 50.0,
     "free": True, "createdAt": "2026-12-09T20:00:00Z"},  # free miss: 0
    {"id": "d", "legs": [leg("g3", "2026-12-12T20:00:00Z")], "stake": 70.0,
     "createdAt": "2026-12-12T19:00:00Z"},  # still open
    {"id": "e", "legs": [leg("old", "2026-12-05T20:00:00Z")], "stake": 70.0,
     "createdAt": "2026-12-05T19:00:00Z"},  # the week before (Saturday)
    {"id": "f", "legs": [leg("g1", "2026-12-07T01:00:00Z")], "stake": 40.0,
     "cashOut": 55.0, "createdAt": "2026-12-06T20:00:00Z"},  # cashed out +15
]
ledger = [{"amount": 25.0, "at": "2026-12-08T12:00:00Z"},
          {"amount": 999.0, "at": "2026-12-01T12:00:00Z"}]
check("net, record, settled",
      wr.week_numbers(slips, ledger, frm, to, game_of, start_of),
      (90.0, 1, 2, 4))

# ── the words ──────────────────────────────────────────────────────────
check("won the crew",
      wr.recap_text(1240, 9, 6, ("OGs", 1, [("You", 1240), ("Zane", 5)])),
      ("Your week: +$1,240 📈", "9–6, and you won OGs. Tap for your best hit."))
check("second of four",
      wr.recap_text(1240, 9, 6, ("OGs", 2, [("Zane Smith", 2010),
                                            ("You", 1240), ("Ben", -150),
                                            ("Dallin", -980)]))[1],
      "9–6, and you beat everyone in OGs but Zane. Tap for your best hit.")
check("a down week, third, no crew line style",
      wr.recap_text(-300, 2, 5, ("OGs", 3, [("a", 1), ("b", 0), ("You", -300)])),
      ("Your week: −$300 📉", "2–5, 3rd in OGs. Tap for your best hit."))
check("no crew", wr.recap_text(0, 1, 1)[1], "1–1. Tap for your best hit.")
check("even", wr.recap_text(0, 1, 1)[0], "Your week: even 🤝")

crews = [("OGs", {"me": "Me", "z": "Zane"}), ("Big", {"me": "Me", "a": "A",
                                                   "b": "B"}),
         ("Solo", {"me": "Me"})]
check("the biggest crew", wr.pick_crew("me", crews)[0], "Big")
check("no crew of one", wr.pick_crew("x", [("Solo", {"x": "X"})]), None)
check("place in it",
      wr.crew_place("me", crews[0], {"me": 10.0, "z": 30.0}),
      ("OGs", 2, [("Zane", 30.0), ("You", 10.0)]))

print(f"{checks - failures}/{checks} weekly recap checks pass")
sys.exit(1 if failures else 0)
