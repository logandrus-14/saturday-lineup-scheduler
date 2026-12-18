#!/usr/bin/env python3
"""Settle Fumbling futures by themselves — Logan, Dec 18 2026: "Yes,
automate it", after finding no future had ever settled: they were settled
only by hand (scripts/settle_future.py) and nobody had run it.

ESPN stops LISTING a market once it is decided, without saying who won.
So, two steps:

1. NOTICE. When futures.py's fresh copy of a league is missing a market
   the last copy had, that market goes on a waiting list — `pending` in
   cache/futures_results, beside the results themselves (`json`), which is
   all the app and fumble_alerts read.

2. FIND THE WINNER, each run, for whatever is waiting:
   * a TITLE (a conference, the national title, the Super Bowl, AFC/NFC,
     the NBA Finals, East/West): the finished game ESPN's scoreboard names
     that way ("Edward Jones Big 12 Championship", "Super Bowl LX", "NBA
     Finals - Game 6" with the series won) in the last few days;
   * an AWARD (Heisman, NFL MVP, NBA MVP, Rookie of the Year): ESPN's
     award listing for the season.
   Exactly one winner, or nothing is written. A result already there —
   put in by hand — is never replaced. Divisions and "Reach the Playoff
   Semifinals" are not automatic; they wait LIMIT days, are dropped from
   the list with a line in the log, and stay a job for settle_future.py.

Option ids are ESPN's own team and athlete ids ("t254", "a5079720"), the
same ones the futures board uses, so a winner's id matches its bets.
"""
import datetime as dt
import json
import re
import urllib.request

SITE = "https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard?dates={day}{extra}"
CORE = "https://sports.core.api.espn.com/v2/sports/{path}/seasons/{season}/awards?limit=100"
PATHS = {"ncaaf": "football/college-football", "nfl": "football/nfl",
         "nba": "basketball/nba"}
CORE_PATHS = {"ncaaf": "football/leagues/college-football",
              "nfl": "football/leagues/nfl",
              "nba": "basketball/leagues/nba"}

# Market name (futures.market_name) -> ESPN's award name, exactly.
AWARDS = {
    ("ncaaf", "Heisman Trophy"): "Heisman Memorial Trophy",
    ("nfl", "NFL MVP"): "NFL MVP",
    ("nba", "NBA MVP"): "MVP",
    ("nba", "Rookie of the Year"): "Rookie of the Year",
}

# How far back a title game is looked for, from the run that looks.
DAYS_BACK = 5
# How long something no rule can settle stays on the list.
LIMIT = dt.timedelta(days=14)


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "saturday-lineup"})
    return json.load(urllib.request.urlopen(req, timeout=20))


def title_pattern(league, name):
    """The scoreboard note that names [name]'s deciding game, or None when
    no single game decides it."""
    if league == "ncaaf":
        if name == "National Champion":
            return r"\bNational Championship\b"
        m = re.fullmatch(r"(.+) Champion", name)
        return rf"(^|\s){re.escape(m.group(1))} Championship\b" if m else None
    if league == "nfl":
        return {"Super Bowl Champion": r"\bSuper Bowl\b",
                "AFC Champion": r"\bAFC Championship\b",
                "NFC Champion": r"\bNFC Championship\b"}.get(name)
    if league == "nba":
        return {"NBA Champion": r"^NBA Finals\b",
                "East Champion": r"^East Finals\b",
                "West Champion": r"^West Finals\b"}.get(name)
    return None


def title_winner(events, pattern, series):
    """'t{id}' of the one team that won a finished game matching
    [pattern] — for a [series], the game that won the series. None if
    there is no such game, or more than one winner."""
    winners = set()
    for e in events:
        if not ((e.get("status") or {}).get("type") or {}).get("completed"):
            continue
        for c in e.get("competitions") or []:
            notes = [n.get("headline") or "" for n in c.get("notes") or []]
            if not any(re.search(pattern, n) for n in notes):
                continue
            if series and not (c.get("series") or {}).get("completed"):
                continue
            for t in c.get("competitors") or []:
                if t.get("winner") is True:
                    winners.add(f"t{t['team']['id']}")
    return winners.pop() if len(winners) == 1 else None


def award_winner(awards, espn_name):
    """'a{id}' of the one athlete ESPN lists as winning [espn_name]."""
    for a in awards:
        if a.get("name") != espn_name:
            continue
        ids = {m.group(1) for w in a.get("winners") or []
               if (m := re.search(r"/athletes/(\d+)",
                                  (w.get("athlete") or {}).get("$ref", "")))}
        return f"a{ids.pop()}" if len(ids) == 1 else None
    return None


def dropped(prior, fresh):
    """Markets the last copy listed and the fresh one doesn't: id -> name."""
    now = {m["id"] for m in (fresh or {}).get("markets", [])}
    return {m["id"]: m["name"] for m in (prior or {}).get("markets", [])
            if m["id"] not in now}


def find_winner(league, name, season, today, get=_get):
    """Who won one waiting market, or None (not yet, or not automatic)."""
    if (league, name) in AWARDS:
        listing = get(CORE.format(path=CORE_PATHS[league], season=season))
        awards = [get(i["$ref"]) for i in listing.get("items", [])]
        return award_winner(awards, AWARDS[(league, name)])
    pattern = title_pattern(league, name)
    if pattern is None:
        return None
    extra = "&groups=80" if league == "ncaaf" else ""  # FBS
    events = []
    for back in range(DAYS_BACK + 1):
        day = (today - dt.timedelta(days=back)).strftime("%Y%m%d")
        events += get(SITE.format(path=PATHS[league], day=day,
                                  extra=extra)).get("events", [])
    return title_winner(events, pattern, series=league == "nba")


def settle(results, pending, now, get=_get, log=print):
    """One pass over the waiting list. Returns (results, pending, changed)
    — new dicts; the inputs are left alone."""
    results, pending = dict(results), dict(pending)
    changed = False
    for key, p in list(pending.items()):
        if key in results:  # settled by hand meanwhile
            del pending[key]
            changed = True
            continue
        league = key.split(":", 1)[0]
        try:
            winner = find_winner(league, p["name"], p["season"],
                                 now.date(), get=get)
        except Exception as e:  # ESPN hiccup: try next run
            log(f"futures settle {key} ({p['name']}): skipped, {e}")
            continue
        if winner:
            results[key] = winner
            del pending[key]
            changed = True
            log(f"futures settled {key} ({p['name']}) -> {winner}")
            continue
        since = dt.datetime.fromisoformat(p["since"].replace("Z", "+00:00"))
        if now - since > LIMIT:
            del pending[key]
            changed = True
            log(f"futures {key} ({p['name']}): no winner found in "
                f"{LIMIT.days} days — settle it by hand "
                "(scripts/settle_future.py)")
    return results, pending, changed
