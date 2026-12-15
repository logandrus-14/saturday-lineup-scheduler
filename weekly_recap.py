#!/usr/bin/env python3
"""Fumbling's weekly recap push, Sunday morning.

Logan, Dec 12 2026, of the preview (https://claude.ai/artifact/H9cSei6ggnaM6DiJ5KPPbq):
"Weekly recap is perfect", then "Do sunday morning for the recap". At 9am
where each player is, on Sunday, one push about the week just finished
(Sunday to Saturday, as Home's This week now runs): what they made, their
record, and where they finished in their crew. Tapping it opens the recap
story in the app (lib/features/fumbling/presentation/week_recap.dart),
which works the same numbers out from the same slips.

The week is counted as the app counts it (weekNet in crew_games.dart): a
settled slip counts on the day its last game started (slipDay), a free bet
that missed costs nothing, and the ledger (duels, heists, cuts) counts on
its own date.

Where a player is: the `utcOffset` (minutes) their Fumbling app writes on
its device document (device_token_repository.dart); Mountain time without
one. Once per player per week (the de-dupe key names the week).
"""
import datetime as dt

import fumble_alerts as fa

RECAP_HOUR = 9
LAST_HOUR = 21  # a shift that was down at 9 still sends by evening
DEFAULT_OFFSET = -7 * 60  # Mountain (Logan's crews)


def iso(t):
    return t.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_time(s):
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def week_due(now, offset):
    """(from, to) in UTC — last Sunday 00:00 to this Sunday 00:00, the
    player's own clock — when it's Sunday between 9am and 9pm where they
    are; otherwise None."""
    tz = dt.timezone(dt.timedelta(minutes=offset))
    local = now.astimezone(tz)
    if local.weekday() != 6 or not RECAP_HOUR <= local.hour < LAST_HOUR:
        return None
    end = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return end - dt.timedelta(days=7), end


def could_be_due(now):
    """Cheap first look, no reads: is it Sunday 9am–9pm anywhere a player
    could be (UTC−10 to UTC+3)? Sunday 06:00Z to Monday 07:00Z."""
    start = now.replace(hour=6, minute=0, second=0, microsecond=0)
    if now.weekday() == 6:
        return now >= start
    return now.weekday() == 0 and now.hour < 7


def slip_net(slip, status, payout):
    """Mirrors slipNet: None while open."""
    if slip.get("cashOut") is not None:
        return float(slip["cashOut"]) - slip["stake"]
    if status == "won":
        return payout - slip["stake"]
    if status == "lost":
        return 0.0 if slip.get("free") else -slip["stake"]
    if status == "push":
        return 0.0
    return None


def slip_day(slip, start_of):
    """Mirrors slipDay: when its last game started, else when placed."""
    last = None
    for leg in slip["legs"]:
        t = parse_time(start_of(leg))
        if t and (last is None or t > last):
            last = t
    return last or parse_time(slip.get("createdAt"))


def week_numbers(slips, ledger, frm, to, game_of, start_of):
    """(net, won, lost, settled) for [frm, to) — weekNet's counting."""
    net, won, lost, settled = 0.0, 0, 0, 0
    for s in slips:
        if not s["legs"]:
            continue
        day = slip_day(s, start_of)
        if day is None or not frm <= day < to:
            continue
        by_id = {l["gameId"]: l for l in s["legs"]}
        status, payout = fa.slip_result(s, lambda gid: game_of(by_id[gid]))
        n = slip_net(s, status, payout)
        if n is None:
            continue
        settled += 1
        net += n
        if s.get("cashOut") is None:
            won += status == "won"
            lost += status == "lost"
    for e in ledger:
        at = parse_time(e.get("at"))
        if at and frm <= at < to:
            net += float(e.get("amount") or 0)
    return net, won, lost, settled


def ordinal(n):
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def recap_text(net, won, lost, crew=None):
    """(title, body). [crew]: (crew name, my place, [(name, net)] best
    first) or None."""
    sign = "+" if net > 0 else "−" if net < 0 else ""
    money = f"{sign}{fa.cash(abs(round(net)))}" if net else "even"
    title = f"Your week: {money} " + ("📈" if net > 0 else "📉" if net < 0
                                     else "🤝")
    record = f"{won}–{lost}"
    if crew is None:
        where = ""
    else:
        name, place, table = crew
        if place == 1:
            where = f", and you won {name}"
        elif place == 2:
            where = (f", and you beat everyone in {name} but "
                     f"{table[0][0].split(' ')[0]}" if len(table) > 2
                     else f", 2nd in {name}")
        else:
            where = f", {ordinal(place)} in {name}"
    return title, f"{record}{where}. Tap for your best hit."


def pick_crew(uid, crews):
    """The biggest crew this player is in (ties: by name), or None. Crews
    are (name, {uid: display name})."""
    mine = [c for c in crews if uid in c[1] and len(c[1]) > 1]
    if not mine:
        return None
    return sorted(mine, key=lambda c: (-len(c[1]), c[0]))[0]


def crew_place(uid, crew, nets):
    """(crew name, my place, [(name, net)] best first)."""
    name, members = crew
    table = sorted(((members[m] if m != uid else "You", nets.get(m, 0.0), m)
                    for m in members), key=lambda r: (-r[1], r[2]))
    place = next(i for i, r in enumerate(table, 1) if r[2] == uid)
    return name, place, [(r[0], r[1]) for r in table]
