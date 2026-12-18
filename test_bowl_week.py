"""Bowl season: one long week (Dec 18 2026). Run: python3 test_bowl_week.py

Logan: the bowls and the playoff are ONE lineup, the season's final week,
picked from every bowl and playoff game. See scoring.BOWL_WEEK.
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from scoring import (BOWL_WEEK, as_bowl_week, blank_slot_deadline,  # noqa: E402
                     build_slate, cfbd_query_for, weekly_lost)

failed = 0


def check(name, got, want):
    global failed
    ok = got == want
    failed += not ok
    print(f"{'ok ' if ok else 'FAIL'} {name}" + ("" if ok else f": got {got!r}, want {want!r}"))


def game(gid, home, away, start, season_type="postseason", hp=None, ap=None,
         done=False):
    return {"id": gid, "homeTeam": home, "awayTeam": away, "startDate": start,
            "seasonType": season_type, "week": 1, "homePoints": hp,
            "awayPoints": ap, "completed": done}


def line(gid, spread):
    return {"id": gid, "lines": [{"provider": "Bovada", "spread": spread}]}


check("bowl week asks CFBD for postseason week 1",
      cfbd_query_for(BOWL_WEEK), (1, "postseason"))
check("a regular week is unchanged", cfbd_query_for(7), (7, "regular"))
check("week 0 still asks for CFBD week 1", cfbd_query_for(0), (1, "regular"))
check("week 1 without the split", cfbd_query_for(1, False), (1, "regular"))

raw = [game(1, "Texas", "Boise State", "2026-12-19T20:30:00.000Z"),
       game(2, "Texas", "Ohio State", "2027-01-01T21:00:00.000Z"),
       game(3, "Texas", "Georgia", "2027-01-09T00:30:00.000Z")]
stamped = as_bowl_week(raw)
check("postseason games are re-stamped with the bowl week",
      [g["week"] for g in stamped], [BOWL_WEEK] * 3)
check("re-stamping copies, never edits CFBD's rows", raw[0]["week"], 1)
check("a regular game is left alone",
      as_bowl_week([game(9, "A", "B", "2026-10-03T16:00:00.000Z",
                         "regular")])[0]["week"], 1)

lines = [line(1, -18), line(2, -3), line(3, 1.5)]
check("a playoff team's every game stays on the slate (no team de-dupe)",
      [g["id"] for g in build_slate(stamped, lines)], ["1", "2", "3"])
regular = [game(4, "Texas", "A", "2026-10-03T16:00:00.000Z", "regular"),
           game(5, "Texas", "B", "2026-10-03T20:00:00.000Z", "regular")]
check("the regular season still de-dupes",
      [g["id"] for g in build_slate(regular, [line(4, -3), line(5, -3)])],
      ["4"])

slate = build_slate(stamped, lines)
check("an empty bowl slot is charged only from the LAST kickoff",
      blank_slot_deadline(slate),
      dt.datetime(2027, 1, 9, 0, 30, tzinfo=dt.timezone.utc))
check("…from raw games too",
      blank_slot_deadline(stamped),
      dt.datetime(2027, 1, 9, 0, 30, tzinfo=dt.timezone.utc))

# Dec 19, the first playoff Saturday: nobody has picked yet, nothing charged.
dec19 = dt.datetime(2026, 12, 19, 22, 0, tzinfo=dt.timezone.utc)
check("no-show on the first bowl Saturday costs nothing yet",
      weekly_lost({}, slate, now=dec19), 0)
after = dt.datetime(2027, 1, 10, tzinfo=dt.timezone.utc)
check("a no-show is charged all 28 once the last game kicks off",
      weekly_lost({}, slate, now=after), 28)

print("\n" + ("all passed" if not failed else f"{failed} FAILED"))
sys.exit(1 if failed else 0)
