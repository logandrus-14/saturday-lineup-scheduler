#!/usr/bin/env python3
"""Keeps the NFL games fresh every minute while they are being played.

Logan, Oct 4 2026, choosing Fumbling's live win chance: yes to "NFL scores
during games". Until this, the NFL cache was only written by
update_cache.py, whose cron GitHub honours every hour or two — so on a
Sunday an NFL slip's percentage would have sat still for an hour at a time.

**A SEPARATE SHIFT, NOT A PART OF live_refresh.py, AND THAT IS DELIBERATE.**
The college loop is what Saturdays depend on and has been hardened by a
season of failures (see its comments). NFL games exist in the app only as
pretend bets, and ESPN's scoreboard is unofficial. Nothing that goes wrong
here may cost the college scores anything, and the surest way to promise
that is to not share a process with them.

Same shape as the college shift: one GitHub job that stays awake and ticks
from the inside, because a running job is not subject to cron delays. It
ticks every minute while a game is on, every five in the hour before a
kickoff, sleeps through gaps it will outlive (1pm → 4pm → 8:20pm ET on a
Sunday), and ends when nothing is left within reach. ESPN is free and
keyless, so a tick costs one request and two Firestore writes.

**THE NBA RIDES ALONG (Oct 5 2026).** Logan: "can we add the NBA?
Preseason just started". Its games are pretend bets too, from the same ESPN
family, so each tick also refreshes today's (and yesterday's, for games past
midnight) NBA games, and the shift stays awake while either league has
something on. The workflow gained nightly starts for the NBA.

**SO DO THE NHL, COLLEGE BASKETBALL, SOCCER AND MLB (Oct 18 2026).** Logan:
"as many more sports as we can for free right now to always have something
to bet on" — daily.py, the same ESPN family, the same ride.

**SHIFTS HAND OVER TO EACH OTHER (Oct 8 2026).** GitHub's timer could not
be trusted: the evening start was run four hours late on Oct 5, and on Oct 8
all ten evening starts were skipped — Logan: "bets arent working". So a
shift no longer ends when nothing is on. It idles (re-checking every half
hour) until its time is up, then tells the workflow to start the next shift
(`chain=yes` in $GITHUB_OUTPUT → `gh workflow run`), which GitHub runs at
once. In season that is one unbroken watch; the timed starts remain only to
restart the chain if it ever breaks. (Until Oct 18 2026 it let the chain
go in July; with baseball and MLS on the board there is no off month.)

    FIREBASE_SERVICE_ACCOUNT=... python3 nfl_live.py
"""

import datetime as dt
import json
import os
import time

from fumble_alerts import is_late  # noqa: E402
from update_cache import (  # noqa: E402
    READS, access_token, new_slip_games, notify_cards, notify_slips,
    send_weekly_recaps,
    update_fumbling_activities, write_daily_cache,
    write_nba_cache, write_nfl_cache)

MAX_SHIFT = dt.timedelta(hours=5, minutes=30)
LIVE_INTERVAL = 60
IDLE_INTERVAL = 5 * 60
WARMUP = dt.timedelta(hours=1)
KICKOFF_COVER = dt.timedelta(minutes=30)
TOKEN_EVERY = dt.timedelta(minutes=45)  # tokens last an hour
# How often the shift also re-caches NEXT week. Oct 4 2026: a shift running
# older code rewrote nfl_current without the next week a minute after the
# scheduled job added it, and the board lost every upcoming game. Doing it
# from here too means one stale writer can't hide them for long.
NEXT_EVERY = dt.timedelta(minutes=30)
# How often the shift looks for Fumbling slips that have cashed or fumbled
# (fumble_alerts.py) — any league's, college included. Oct 8 2026, and every
# five minutes until Nov 2 2026, when that alone used up the free day's
# 50,000 reads by mid-afternoon. A slip can only settle when one of its games
# ends, so now a pass runs when a game with a slip on it goes final, and
# otherwise on a slow clock for what this shift can't see finish: college
# games (live_refresh.py's), and slips placed since the last pass.
SLIPS_EVERY = dt.timedelta(hours=1)
SLIPS_EVERY_SATURDAY = dt.timedelta(minutes=30)  # for those college games
SLIPS_SOONEST = dt.timedelta(minutes=3)
# Slips placed since the last pass (new_slip_games, Dec 12 2026): looked for
# this often while a game is on, so a live bet's game is watched too and
# its push goes out minutes after the final, not on the hourly clock.
NEW_SLIPS_EVERY = dt.timedelta(minutes=2)
SWEAT_EVERY = dt.timedelta(minutes=10)  # Pro's sweat alerts, late in a game
# Cards played on you need no slips read, so they keep their own clock.
CARDS_EVERY = dt.timedelta(minutes=10)
# The Sunday-morning weekly recap (weekly_recap.py): looked for this often;
# outside Sunday it costs nothing.
RECAP_EVERY = dt.timedelta(minutes=15)
MAX_MISSES = 5  # consecutive ticks that wrote nothing


def _start(g):
    s = g.get("startDate")
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def next_delay(games, now, deadline):
    """Seconds until the next tick, or None to end the shift.

    Live (or kicked off and not yet showing as live) → a minute. A kickoff
    within the hour → five minutes. A later kickoff this shift will still
    be awake for → sleep until its warm-up. Otherwise → done; a later
    scheduled run covers it.
    """
    if not games:
        return None
    pending = [g for g in games if g.get("status") != "final"]
    if not pending:
        return None
    for g in pending:
        start = _start(g)
        if g.get("status") == "live" or (start and start <= now):
            return LIVE_INTERVAL
    upcoming = sorted(s for s in (_start(g) for g in pending) if s and s > now)
    if not upcoming:
        return None
    first = upcoming[0]
    if first - now <= WARMUP:
        return IDLE_INTERVAL
    if first + KICKOFF_COVER > deadline:
        return None
    return int((first - WARMUP - now).total_seconds())


# How often an idle shift looks again when nothing is within reach.
IDLE_RECHECK = 30 * 60


def chain_on(now):
    """Whether this shift should start the next one. Always: July used to be
    the one month with neither an NFL nor an NBA game, but baseball and MLS
    play all summer (Oct 18 2026, daily.py)."""
    return True


def idle_delay(now, deadline):
    """Nothing within reach, but the chain will carry on: wait, at most
    IDLE_RECHECK, and no later than the deadline — a game added meanwhile
    (tomorrow's night of NBA, once it is tomorrow) is then caught."""
    left = int((deadline - now).total_seconds())
    return max(1, min(IDLE_RECHECK, left))


def finals(games):
    return {g.get("id") for g in games if g.get("status") == "final"}


def slips_due(games, watch, passed_finals, now, last):
    """Whether the slip pass is worth its reads this tick. [watch] is what
    the last pass saw (fumble_alerts.run), [passed_finals] the games already
    final by then, [last] when it ran."""
    since = now - last
    # Saturday where the players are, for college football's long day.
    saturday = (now - dt.timedelta(hours=7)).weekday() == 5
    if since >= (SLIPS_EVERY_SATURDAY if saturday else SLIPS_EVERY):
        return True
    if since < SLIPS_SOONEST:
        return False
    # The games on slips the last pass saw open, and on slips placed since
    # ("late", new_slip_games).
    watched = set(watch.get("open") or ()) | set(watch.get("late") or ())
    if (finals(games) - passed_finals) & watched:
        return True
    if since < SWEAT_EVERY:
        return False
    return any(
        g.get("id") in (watch.get("pro") or ()) and is_late(g.get("id"), {
            "live": g.get("status") == "live",
            "period": g.get("period"), "clock": g.get("clock")})
        for g in games)


def _hand_over(chain):
    """Tell the workflow whether to start the next shift."""
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"chain={'yes' if chain else 'no'}\n")
    print(f"  next shift: {'starting' if chain else 'not started'}")


def main():
    now = dt.datetime.now(dt.timezone.utc)
    try:
        _shift()
    finally:
        _hand_over(chain_on(now))


def _shift():
    key = json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])
    token = access_token(key)
    started = dt.datetime.now(dt.timezone.utc)
    deadline = started + MAX_SHIFT
    minted = started
    next_cached = dt.datetime.fromtimestamp(0, dt.timezone.utc)
    slips_checked = cards_checked = next_cached
    watch, passed_finals = {}, set()
    new_checked = None  # when slips placed since were last looked for
    recap_checked = next_cached
    misses = 0
    print(f"NFL/NBA shift start {started:%Y-%m-%d %H:%M}Z")

    while dt.datetime.now(dt.timezone.utc) < deadline:
        now = dt.datetime.now(dt.timezone.utc)
        if now - minted >= TOKEN_EVERY:
            try:
                token = access_token(key)
                minted = now
            except Exception as e:  # network blip — retry next tick
                print(f"  token renewal failed: {e}")
                misses += 1
                if misses >= MAX_MISSES:
                    return
                time.sleep(LIVE_INTERVAL)
                continue

        with_next = now - next_cached >= NEXT_EVERY
        nfl_games = write_nfl_cache(token, include_next=with_next)  # never raises
        if with_next and nfl_games is not None:
            next_cached = now
        nba_games = write_nba_cache(token, live=True)  # never raises
        # The NHL, college hoops, soccer and MLB ride along too (Oct 18
        # 2026) — only a day with something on is fetched each minute.
        more = write_daily_cache(token, live=True)  # never raises
        games = None if nfl_games is None and nba_games is None \
            and more is None \
            else (nfl_games or []) + (nba_games or []) + (more or [])
        if games is None:
            misses += 1
            print(f"  tick wrote nothing ({misses}/{MAX_MISSES})")
            if misses >= MAX_MISSES:
                print("  ending the shift; the next one starts clean")
                return
            time.sleep(LIVE_INTERVAL)
            continue
        misses = 0
        # Fumbling's Live Activities move with every tick (never raises).
        update_fumbling_activities(token)
        if slips_due(games, watch, passed_finals, now, slips_checked):
            watch = notify_slips(token)  # never raises
            passed_finals = finals(games)
            slips_checked = now
        # After the pass, so the first tick of a shift (whose pass reads
        # everything anyway) never asks for every slip ever placed.
        if any(g.get("status") == "live" for g in games) and (
                new_checked is None or now - new_checked >= NEW_SLIPS_EVERY):
            since = (new_checked or slips_checked)
            late = new_slip_games(
                token, since.isoformat().replace("+00:00", "Z"))
            if late is not None:
                watch.setdefault("late", set()).update(late)
                new_checked = now
        if now - recap_checked >= RECAP_EVERY:
            send_weekly_recaps(token, now)  # never raises
            recap_checked = now
        if now - cards_checked >= CARDS_EVERY:
            notify_cards(token)  # never raises
            cards_checked = now

        delay = next_delay(games, now, deadline)
        if delay is None:
            if not chain_on(now):
                print("  nothing live or within reach — shift over")
                return
            delay = idle_delay(now, deadline)
            print(f"  nothing within reach — looking again in {delay}s",
                  flush=True)
            time.sleep(delay)
            continue
        live = sum(1 for g in games if g.get("status") == "live")
        # Running totals, for the free plan's 50,000 a day (Oct 12 2026).
        print(f"  {live} live — {READS['made']} reads so far "
              f"({READS['saved']} remembered) — next in {delay}s", flush=True)
        time.sleep(delay)


if __name__ == "__main__":
    main()
