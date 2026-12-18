#!/usr/bin/env python3
"""Self-contained score-cache updater for a GitHub Actions runner.

Fetches the current week's games + lines from CFBD once and writes them to
Firestore `cache/slate_{season}_{week}`, so every app user reads from
Firestore instead of hitting CFBD directly. Runs on GitHub's servers (see
update-cache.yml), which sidesteps the local machine's network limits.

Reads two secrets from the environment (set as GitHub Actions secrets):
  FIREBASE_SERVICE_ACCOUNT  — the full service-account JSON (as a string)
  CFBD_API_KEY              — your CollegeFootballData API key

No third-party packages needed — pure standard library.
"""

import base64
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

# Module level, NOT a local import inside main(). It was missing entirely
# from Aug 2 to Aug 16, and because the notification pass is wrapped in a
# try/except the only symptom was one line — "notifications skipped: name
# 'build_slate' is not defined" — in a log nobody reads. Every standalone
# run of this script silently sent nothing for two weeks.
#
# Up here it fails at import instead of at the moment of sending, and
# test_notification_flags.py asserts it is present.
from scoring import (BOWL_WEEK, SLOT_POINTS, apply_scoreboard,  # noqa: E402
                     as_bowl_week, blank_slot_deadline, build_slate,
                     carry_live_forward, cfbd_query_for, cfbd_week_for,
                     fbs_only, games_in_app_week, week_zero_ends_at)
# Module level too, for the same reason (Dec 18 2026).
import futures_settle  # noqa: E402

PROJECT = "saturday-lineup"
CFBD = "https://api.collegefootballdata.com"
FS = "https://firestore.googleapis.com/v1"
PARENT = f"projects/{PROJECT}/databases/(default)/documents"

# ─── DRY_RUN: do everything except change the world ──────────────────────
#
# Built Aug 16 2026 so the emergency plan for opening weekend could be
# REHEARSED. If GitHub Actions dies mid-Saturday the fallback is to run this
# script on Logan's Mac — but that fallback was unproven, because the only
# way to try it was to write real documents and push real notifications to
# nineteen people. A plan you cannot rehearse is a hope.
#
# With DRY_RUN=1 the script still authenticates, still calls CFBD, still
# builds the slate, still decides every notification — and then writes
# nothing and sends nothing. So it exercises the parts that actually break
# (credentials, network, quota, parsing) and stops at the door.
#
#     DRY_RUN=1 FORCE_REFRESH=1 python3 update_cache.py
#
# FORCE_REFRESH matters: without it the throttle may skip the whole run and
# the rehearsal proves nothing.
#
# **Reads are deliberately NOT faked.** It reads the real Firestore and the
# real CFBD, because a dry run against invented data tests the invention.
# The ~4 CFBD calls are the price, against a 30,000/month allowance.
DRY_RUN = os.environ.get("DRY_RUN") == "1"

# ─── SPLIT_OPENING_WEEK: the Week 0 split, off until everyone has updated ─
#
# CFBD folds two weekends into its week 1. The app now splits them — see
# week_zero_ends_at in scoring.py — but the split cannot simply be deployed,
# because THE SLATE IS SHARED WITH EVERY BUILD ANYONE HAS INSTALLED.
#
# Turn it on and `slate_2026_1` becomes Sep-only. Anybody still on a build
# that predates Opening Week watches the Aug 29 games vanish from their
# slate, with no way to reach week 0 at all, and their picks on those games
# stop scoring. That is not a rollback-able mistake on a Saturday.
#
# So the code ships dark. With the switch OFF this file behaves exactly as
# it did before the split existed: one CFBD week, one slate doc, weeks
# numbered the way CFBD numbers them.
#
# TO TURN IT ON: uncomment the line in BOTH update-cache.yml and
# live-refresh.yml — both jobs write slates, and a flag set in one place
# only works on the days that job runs. Do it once most testers are on the
# Opening Week build, and not before.
#
# Anything vague — `true`, `0`, empty, `'1 '` — reads as OFF, the same rule
# the notification flags use. A half-set flag should fail towards the old
# behaviour, which is the one that is known to work.
SPLIT_OPENING_WEEK = os.environ.get("SPLIT_OPENING_WEEK") == "1"

# ─── What happens while the switch is OFF ─────────────────────────────────
#
# Not "nothing". Off means TRANSITIONAL: the scheduler keeps `slate_{s}_1`
# exactly as it was — both weekends, which is what every installed build
# expects — and ALSO writes `slate_{s}_0` with the preseason games.
#
# That combination is safe in both directions, and it is worth writing down
# why, because it looks like it should conflict:
#
#   • Builds without the split read `slate_{s}_1` and are untouched.
#   • Builds WITH the split are on week 0 right now, so they read
#     `slate_{s}_0` — from cache instead of calling CFBD themselves. That
#     fallback was burning roughly twenty CFBD calls an hour off Logan's
#     phone alone, and it scales with every tester who auto-updates.
#   • A split build cannot even LOOK at week 1 yet: the week stepper only
#     goes backwards from the current week, and the current week is 0 until
#     Sep 1. So `slate_{s}_1` being the old combined slate is invisible to
#     them until the day the switch gets flipped anyway.
#
# The boards follow the same rule — both weeks get written, because a
# board costs Firestore writes and no CFBD calls at all, and a preseason
# pick that never reveals at kickoff would be a real bug on Aug 29.

# Logged ONCE per process, not once per call: a switch nobody can see in
# the log is indistinguishable from a bug, which is the shape of the July
# outage.
_split_logged = False


def opening_week_split_on():
    global _split_logged
    if not _split_logged:
        _split_logged = True
        print("  Opening Week split "
              + ("ON" if SPLIT_OPENING_WEEK
                 else "OFF (SPLIT_OPENING_WEEK is not '1')"))
    return SPLIT_OPENING_WEEK

# What a dry run would have done, printed as a summary at the end.
_dry_writes = []
_dry_sends = []


def _send_write(req):
    """The ONE door every Firestore write goes through.

    A single choke point rather than a DRY_RUN check at each call site, so
    a write added later is covered by default instead of silently escaping
    the guard — which is the shape of bug this project keeps re-finding.
    """
    if DRY_RUN:
        path = req.full_url.split("/documents/", 1)[-1].split("?")[0]
        _dry_writes.append(path)
        print(f"    DRY RUN — would write {path}")
        return b""
    out = urllib.request.urlopen(req, timeout=20).read()
    if "/documents/" in req.full_url:
        written(req.full_url.split("/documents/", 1)[-1].split("?")[0])
    return out


def dry_run_summary():
    """Printed at the end of a dry run so the rehearsal has a verdict."""
    if not DRY_RUN:
        return
    import collections
    print()
    print("─" * 60)
    print("DRY RUN SUMMARY — nothing was written and nothing was sent")
    print(f"  Firestore writes suppressed: {len(_dry_writes)}")
    for path, n in collections.Counter(
            p.split("/")[0] + "/…" if "/" in p else p
            for p in _dry_writes).most_common():
        print(f"    {n:>4}  {path}")
    print(f"  Notifications suppressed: {len(_dry_sends)}")
    for kind, n in collections.Counter(_dry_sends).most_common():
        print(f"    {n:>4}  {kind}")
    print()
    print("  If the numbers above look right, the same command without")
    print("  DRY_RUN=1 will do exactly this for real.")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# Firestore to read and write, plus messaging to send a notification.
# Both on one token because the alternative is minting two and keeping
# them in step; nothing here needs the narrower one on its own.
SCOPES = " ".join([
    "https://www.googleapis.com/auth/datastore",
    "https://www.googleapis.com/auth/firebase.messaging",
])


def access_token(key: dict, scope: str = SCOPES) -> str:
    now = int(dt.datetime.now().timestamp())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({
        "iss": key["client_email"],
        "scope": scope,
        "aud": key["token_uri"],
        "iat": now,
        "exp": now + 3600,
    }).encode())
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as pem:
        pem.write(key["private_key"])
        pem.flush()
        sig = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", pem.name],
            input=f"{header}.{payload}".encode(),
            capture_output=True, check=True).stdout
    jwt = f"{header}.{payload}.{_b64url(sig)}"
    body = (
        "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer"
        f"&assertion={jwt}"
    ).encode()
    req = urllib.request.Request(
        key["token_uri"], data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)["access_token"]


def cfbd_get(path, key, **params):
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    req = urllib.request.Request(f"{CFBD}{path}?{qs}")
    req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def current_season():
    now = dt.datetime.now()
    return now.year - 1 if now.month <= 2 else now.year


def current_week(key, season):
    try:
        cal = cfbd_get("/calendar", key, year=season)
        now = dt.datetime.now(dt.timezone.utc)
        regular = [w for w in cal if w.get("seasonType") == "regular"]
        for w in regular:
            end = w.get("endDate") or w.get("lastGameStart")
            if end and now < dt.datetime.fromisoformat(
                    end.replace("Z", "+00:00")):
                cfbd_wk = int(w["week"])
                # CFBD's week 1 is TWO of this app's weeks — the openers
                # and Labor Day weekend, ten days in one bucket. See
                # week_zero_ends_at in scoring.py. Until the split is
                # switched on, CFBD's numbering is ours.
                if cfbd_wk != 1 or not opening_week_split_on():
                    return cfbd_wk
                return 0 if now < week_zero_ends_at(season) else 1
        # Past every regular week: bowl season, ONE week until next season
        # (scoring.BOWL_WEEK). Only once CFBD lists the postseason, so a
        # calendar fetched before it is published still reads the last
        # regular week, as it always has.
        if any(w.get("seasonType") == "postseason" for w in cal):
            return BOWL_WEEK
        if regular:
            return int(regular[-1]["week"])
    except Exception:
        pass
    if (SPLIT_OPENING_WEEK
            and dt.datetime.now(dt.timezone.utc) < week_zero_ends_at(season)):
        return 0
    return min(max(1, (dt.datetime.now() - dt.datetime(season, 8, 24)).days
                   // 7 + (0 if SPLIT_OPENING_WEEK else 1)), 15)


# ── How often to actually hit CFBD ───────────────────────────────────────
#
# The workflow wakes every 5 minutes (GitHub's minimum), but each real run
# costs THREE CFBD calls (/calendar, /games, /lines). Refreshing on every
# wake-up would burn ~26,000 calls a month — enough to exhaust the plan on
# its own, which is exactly how the quota ran out in July.
#
# So the run rate follows the football calendar: minutes apart on a
# Saturday when scores actually move, an hour apart on a Tuesday when
# nothing changes. Skipping is free — it costs one Firestore read and no
# CFBD calls at all.
MAX_AGE_BY_WEEKDAY = {
    5: 5,    # Saturday — scores moving, refresh hard
    3: 10,   # Thursday — weeknight games
    4: 10,   # Friday
    6: 10,   # Sunday — late finals settling
    0: 60,   # Monday
    1: 60,   # Tuesday
    2: 60,   # Wednesday
}

# ...but the weekday only matters once there is football. Between seasons,
# and in the weeks before kickoff, a Saturday is just a Saturday: nothing
# is being played, so nothing can change, and refreshing every five minutes
# spends the monthly allowance on data that is already correct.
#
# **The story this comment used to tell was wrong, and the correction is
# the point.** It said the app burned ~29,500 of 30,000 calls in two days
# with the season 26 days away. It did not. Remaining read 451 against a
# stated tier of 30,000, and the inference from that number was false: the
# key in use was a FREE-TIER key with a 1,000 limit. Swapping in the
# Patreon account's key took remaining from 451 to 29,999. The measured
# rate was ~170/day, 85x below the inferred one. See the CFBD QUOTA
# section in HANDOFF.md, which had it right all along.
#
# The throttle is still worth having — it is cheap, and two real bugs were
# found on the way (the app re-fetching scores that could not have changed,
# and the scheduler refreshing for games weeks away). But it was designed
# under a panic that turned out to be a billing misconfiguration, so if
# QUIET_MAX_AGE ever gets in the way, loosening it is a smaller decision
# than this comment used to imply.
QUIET_MAX_AGE = 12 * 60          # refresh twice a day when nothing is close
QUIET_IF_KICKOFF_BEYOND = 24     # hours

STATE_DOC = "scheduler_state"


def read_state(token: str):
    """(minutes since last run, hours until the next kickoff).

    Both may be None. Costs ONE Firestore read and no CFBD calls, which is
    the point — the throttle has to be cheaper than the thing it guards, or
    it would be spending calls to decide whether to spend calls.

    `nextKickoffAt` is written by the run that last fetched a slate, so the
    throttle knows how close football is without asking CFBD.
    """
    req = urllib.request.Request(
        f"{FS}/{PARENT}/cache/{STATE_DOC}",
        headers={"Authorization": f"Bearer {token}"})
    try:
        doc = json.loads(urllib.request.urlopen(req, timeout=20).read())
    except Exception:
        return None, None

    fields = doc.get("fields", {})
    now = dt.datetime.now(dt.timezone.utc)

    mins = None
    stamp = fields.get("lastRun", {}).get("timestampValue")
    if stamp:
        last = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        mins = (now - last).total_seconds() / 60

    hours = None
    kick = fields.get("nextKickoffAt", {}).get("timestampValue")
    if kick:
        k = dt.datetime.fromisoformat(kick.replace("Z", "+00:00"))
        hours = (k - now).total_seconds() / 3600

    return mins, hours


def minutes_since_last_run(token: str):
    """Back-compat shim — live_refresh imports this."""
    return read_state(token)[0]


def record_next_kickoff(token: str, games) -> None:
    """Remember when football next happens, so the throttle can be lazy.

    Cheap, and it is what lets a run in the off-season skip CFBD entirely
    rather than spending three calls to rediscover that the season has not
    started.
    """
    now = dt.datetime.now(dt.timezone.utc)
    upcoming = []
    for g in games or []:
        raw = g.get("startDate")
        if not raw:
            continue
        try:
            start = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if start > now:
            upcoming.append(start)
    if not upcoming:
        return
    # MASKED, or record_run's write on the next run deletes this again.
    # That is what had been happening: this marker exists so a run can skip
    # CFBD entirely when football is weeks away, and it never survived long
    # enough to be read. cache/scheduler_state held `lastRun` and nothing
    # else, measured Aug 29 2026.
    _fs_patch(token, f"cache/{STATE_DOC}", {
        "nextKickoffAt": {"timestampValue":
                          min(upcoming).isoformat().replace("+00:00", "Z")},
    }, mask=["nextKickoffAt"])


def record_run(token: str) -> None:
    """Mark that we are about to spend CFBD calls.

    Called BEFORE the calls, not after they succeed. It used to be the last
    line of a successful run, which deadlocked: a 429 raised before it, so
    the marker was never written, so minutes_since_last_run stayed None, so
    the throttle never engaged, so every 5-minute wake-up spent three more
    CFBD calls — roughly 26,000 a month, which is what exhausted the quota
    that caused the 429. The failure kept causing itself, silently, and the
    cache sat 9 days stale in July 2026.

    Recording the attempt instead means a bad run costs one throttle
    interval rather than an endless retry loop.
    """
    # Masked for the same reason as record_next_kickoff: these two write
    # different fields of the same document, and unmasked each one deleted
    # the other's.
    _fs_patch(token, f"cache/{STATE_DOC}", {
        "lastRun": {"timestampValue": dt.datetime.now(
            dt.timezone.utc).isoformat().replace("+00:00", "Z")},
    }, mask=["lastRun"])


class QuotaExhausted(Exception):
    """CFBD's monthly call allowance is spent."""


def write_json_cache(token, doc_id, payload):
    """One CFBD response cached as a JSON blob under cache/<doc_id>."""
    body = {"fields": {
        "json": {"stringValue": json.dumps(payload)},
        "updatedAt": {"timestampValue": dt.datetime.now(dt.timezone.utc)
                      .isoformat().replace("+00:00", "Z")},
    }}
    req = urllib.request.Request(
        f"{FS}/{PARENT}/cache/{doc_id}",
        data=json.dumps(body).encode(), method="PATCH",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    _send_write(req)


# ─── Per-game reveal ─────────────────────────────────────────────────────
#
# Picks lock and reveal one game at a time, like a fantasy lineup. Firestore
# rules are per-DOCUMENT, so there is no way to hand a groupmate half of
# someone's lineup — "show my Thursday pick but not my Saturday picks"
# cannot be expressed there.
#
# So the reveal is published here instead. With admin rights, this reads
# every member's lineup, keeps only the picks whose games have already
# kicked off, and writes one board per group per week that the group may
# read. Lineups stay private to their owner. Clients can never write a
# board, so nobody can reveal or fake a pick that has not started.
#
# The board also carries a per-member COUNT of filled slots. The count is
# not reveal-gated, because a number is not a pick: it lets the group see
# who still has a lineup to finish, and lets the app show an honest "picks
# made" before kickoff — which reading the board alone cannot, since the
# board holds only picks whose games have started.
#
# It needs no CFBD data at all — every pick carries its own kickoff — which
# is why main() writes boards BEFORE touching CFBD. A quota outage must
# never stop picks revealing.


# ─── Read memory: the free plan's 50,000 reads a day ─────────────────────
#
# Oct 12 2026. Saturdays were reading the database 75,000–87,000 times a
# day, and on the free plan Firestore STOPS ANSWERING at 50,000 until
# midnight Pacific — the app would go dark mid-afternoon on the one day it
# matters. Logan cannot be charged, so staying under it is not optional.
#
# Almost all of it was this process re-reading the same documents. One
# live tick listed every group about six times (once per notification
# pass), re-read every board and every member's lineup two or three times,
# and did the same again sixty seconds later. Measured on Oct 12: one
# update_cache run was 200–400 reads.
#
# So reads are remembered, by path:
#
#   * EVERYTHING for TICK_MEMORY seconds — shorter than the 60-second tick,
#     so each tick still sees fresh data, but the six passes inside one
#     tick share one read.
#   * Slow-moving things for longer (SLOW_MEMORY): the group list, profiles,
#     and device tokens.
#   * A member's LINEUP for SLOW_MEMORY too, but never across a kickoff:
#     once any game kicks off after it was read, it is read again, so the
#     board reveals the pick as it stood at kickoff and not ten minutes
#     earlier. Picks lock at kickoff, so between kickoffs only the count of
#     filled slots can change, and that can be a few minutes behind.
#   * A sent notification forever: sent stays sent. An UNSENT one is never
#     remembered — another process may send it any second, and remembering
#     "not sent" is how a push goes out twice.
#
# Every write this process makes forgets that document (and its
# collection's list) on the way out — see written(). So nothing here can
# serve this process its own stale data.
#
# Nov 2 2026: the cap was hit by 3 PM on a Monday with no game until night,
# and Bears–Seahawks fell off the Board (Logan: "bears seahawks game tonight
# is not showing up"). The alerts pass was reading every slip and card play
# ever made, every five minutes, so its cost grew with every bet. Hence
# LIST_MEMORY, OWN_WRITE_MEMORY, fs_where, and the separate cadences in
# nfl_live.py.
TICK_MEMORY = 45
SLOW_MEMORY = 10 * 60
LIST_MEMORY = 30 * 60   # who plays and who's in a crew: a late joiner can wait
# Longer than a live tick, so a shift reads its own last write from here
# instead of Firestore. Shorter than an idle gap, so it never outlives one.
OWN_WRITE_MEMORY = 150
_memory = {}            # path -> (read at, value)
_own_writes = set()     # paths whose memory is this process's own last write
_kickoffs = []          # every kickoff on the current slate
READS = {"made": 0, "saved": 0}


def note_kickoffs(times):
    """The slate's kickoffs, so a lineup read before one is read again
    after it. The live shifts call this every tick."""
    global _kickoffs
    _kickoffs = sorted(t for t in times if t is not None)


def _memory_life(path):
    parts = path.split("/")
    if path in ("groups", "users"):
        return SLOW_MEMORY
    if path in ("fumbling", "crews", "chaos"):
        return LIST_MEMORY
    if path in _own_writes:
        return OWN_WRITE_MEMORY
    if parts[0] == "users" and (len(parts) == 2 or parts[2:3] == ["devices"]):
        return SLOW_MEMORY
    if parts[0] == "users" and parts[2:3] == ["lineups"]:
        # Only when the kickoffs are known — without them nothing would
        # tell a remembered lineup that a game had started.
        return SLOW_MEMORY if _kickoffs else TICK_MEMORY
    return TICK_MEMORY


def _remembered(path):
    hit = _memory.get(path)
    if hit is None:
        return None
    at, value = hit
    now = dt.datetime.now(dt.timezone.utc)
    if path.startswith("notifications/"):
        return hit  # only ever stored when sent
    if (now - at).total_seconds() >= _memory_life(path):
        return None
    if "/lineups/" in path and any(at < k <= now for k in _kickoffs
                                   + _own_kickoffs(value)):
        return None
    return hit


def _own_kickoffs(lineup_doc):
    """The kickoffs a lineup's own picks carry — in case one isn't on the
    slate the shift knows about."""
    out = []
    for v in slots_of(lineup_doc).values():
        stamped = v.get("mapValue", {}).get("fields", {}).get(
            "kickoffAt", {}).get("timestampValue")
        if stamped:
            out.append(dt.datetime.fromisoformat(
                stamped.replace("Z", "+00:00")))
    return out


def _remember(path, value):
    if path.startswith("notifications/") and value is None:
        return
    _memory[path] = (dt.datetime.now(dt.timezone.utc), value)


def written(path):
    """This process just wrote [path]: forget it and its collection's list.
    A notification record is the exception — writing one means it's sent."""
    _memory.pop(path, None)
    _memory.pop(path.rsplit("/", 1)[0], None)
    if path.startswith("notifications/"):
        _remember(path, {"fields": {}})


def remember_own_write(path, fields):
    """This process just wrote [fields] to [path], and will want them again
    next tick: keep them, so the next tick costs no read."""
    _own_writes.add(path)
    _remember(path, {"fields": fields})


def forget_reads():
    """Start clean — for tests, and for a shift whose token was renewed."""
    _memory.clear()
    _own_writes.clear()


def fs_get(token, path):
    hit = _remembered(path)
    if hit is not None:
        READS["saved"] += 1
        return hit[1]
    READS["made"] += 1
    req = urllib.request.Request(f"{FS}/{PARENT}/{path}",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        doc = json.load(urllib.request.urlopen(req, timeout=20))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            _remember(path, None)
            return None
        raise
    _remember(path, doc)
    return doc


def fs_list(token, collection):
    hit = _remembered(collection)
    if hit is not None:
        READS["saved"] += max(1, len(hit[1]))
        return list(hit[1])
    docs, page = [], None
    while True:
        url = f"{FS}/{PARENT}/{collection}?pageSize=300"
        if page:
            url += f"&pageToken={page}"
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {token}"})
        body = json.load(urllib.request.urlopen(req, timeout=20))
        docs.extend(body.get("documents", []))
        page = body.get("nextPageToken")
        if not page:
            # A list costs a read per document, and one even when empty.
            READS["made"] += max(1, len(docs))
            _remember(collection, docs)
            return list(docs)


def fs_where(token, parent, collection_id, field, op, value):
    """The documents of one collection that pass one filter. [parent] is the
    document it sits under, "" for a top-level collection; [value] is a
    Firestore value. Costs a read per match, and one when nothing matches,
    so it is how a growing collection stays cheap to look through."""
    url = f"{FS}/{PARENT}" + (f"/{parent}" if parent else "") + ":runQuery"
    body = {"structuredQuery": {
        "from": [{"collectionId": collection_id}],
        "where": {"fieldFilter": {
            "field": {"fieldPath": field}, "op": op, "value": value}}}}
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    rows = json.load(urllib.request.urlopen(req, timeout=20))
    docs = [r["document"] for r in rows if "document" in r]
    READS["made"] += max(1, len(docs))
    return docs


def new_slip_games(token, since):
    """The game ids on every Fumbling slip placed after [since] (the app's
    ISO form), whoever placed it — one collection-group query, a read per
    new slip and one when there are none. None if it fails (the index it
    needs, firestore.indexes.json, isn't deployed yet): then the live shift
    goes on as before.

    Dec 12 2026, Logan: "Lets do the faster slip settling". A pass only
    knew the games on slips that were open when it last ran, so a slip
    placed after that (a live bet) waited for the hourly clock — up to an
    hour after its game ended for its push. This tells the shift about
    those games for a few reads, without the whole pass."""
    url = f"{FS}/{PARENT}:runQuery"
    body = {"structuredQuery": {
        "from": [{"collectionId": "slips", "allDescendants": True}],
        "select": {"fields": [{"fieldPath": "legs"}]},
        "where": {"fieldFilter": {
            "field": {"fieldPath": "createdAt"}, "op": "GREATER_THAN",
            "value": {"stringValue": since}}}}}
    try:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        rows = json.load(urllib.request.urlopen(req, timeout=20))
    except Exception as e:
        print(f"  new slips: skipped ({e})")
        return None
    docs = [r["document"] for r in rows if "document" in r]
    READS["made"] += max(1, len(docs))
    return slip_game_ids(docs)


def slip_game_ids(docs):
    """Every leg's gameId on these slip documents (Firestore REST form)."""
    out = set()
    for d in docs:
        legs = d.get("fields", {}).get("legs", {}).get(
            "arrayValue", {}).get("values", [])
        for leg in legs:
            gid = leg.get("mapValue", {}).get("fields", {}).get(
                "gameId", {}).get("stringValue")
            if gid:
                out.add(gid)
    return out


def slots_of(lineup_doc):
    """The raw slot map off a lineup document, or {} if there isn't one."""
    return (lineup_doc or {}).get("fields", {}).get(
        "slots", {}).get("mapValue", {}).get("fields", {})


def filled_count(lineup_doc):
    """How many of the seven slots this member has filled.

    A COUNT, never content — it says someone has picked five games, not
    which five. That distinction is the whole reason it can be published:
    it tells a group who still has a lineup to finish without revealing
    anything a pick reveal would.
    """
    return len(slots_of(lineup_doc))


def empty_points(lineup_doc):
    """The points riding on this member's UNFILLED slots.

    Published on the board once the week's blank-slot deadline has passed
    (see scoring.blank_slot_deadline), so a phone can charge an empty slot
    exactly as the season standings do without being able to read anybody
    else's lineup. The board already publishes HOW MANY slots are filled;
    this says what those empty slots were worth, and only once they are
    already costing points — at which point the season score reveals the
    same number anyway.
    """
    filled = set(slots_of(lineup_doc))
    return sum(pts for slot, pts in SLOT_POINTS.items() if slot not in filled)


def started_picks(lineup_doc, now):
    """Only the picks whose games have kicked off, as plain values."""
    slots = slots_of(lineup_doc)
    out = {}
    for name, value in slots.items():
        fields = value.get("mapValue", {}).get("fields", {})
        stamped = fields.get("kickoffAt", {}).get("timestampValue")
        if not stamped:
            continue  # no kickoff recorded — stays private, the safe way
        kickoff = dt.datetime.fromisoformat(stamped.replace("Z", "+00:00"))
        if now < kickoff:
            continue
        out[name] = {
            "gameId": fields.get("gameId", {}).get("stringValue", ""),
            "team": fields.get("team", {}).get("stringValue", ""),
            "kickoffAt": kickoff.isoformat().replace("+00:00", "Z"),
        }
    return out


def write_boards(token, season, week):
    now = dt.datetime.now(dt.timezone.utc)
    lineups = {}  # uid -> doc, so someone in two groups is read once
    written = 0

    # Whether empty slots are costing points yet. One cached-slate read per
    # call, and a failure to read it means "not yet" — the safe direction,
    # since a missing charge corrects itself on the next tick and a wrong
    # one would show somebody a loss they have not had.
    try:
        deadline = blank_slot_deadline(cached_games(token, season, [week]))
    except Exception as e:
        print(f"  blank-slot deadline unreadable: {e}")
        deadline = None
    charging_blanks = deadline is not None and now >= deadline

    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        members = [
            v.get("stringValue")
            for v in group.get("fields", {}).get("memberUids", {})
            .get("arrayValue", {}).get("values", [])
        ]

        board = {}
        counts = {}
        empties = {}
        for uid in members:
            if not uid:
                continue
            if uid not in lineups:
                lineups[uid] = fs_get(
                    token, f"users/{uid}/lineups/{season}_{week}")
            picks = started_picks(lineups[uid], now)
            if picks:
                board[uid] = picks
            counts[uid] = filled_count(lineups[uid])
            if charging_blanks:
                empties[uid] = empty_points(lineups[uid])

        body = {"fields": {
            "json": {"stringValue": json.dumps(board)},
            # Written for EVERY member, including those with an empty
            # lineup, so a missing uid means "not in this group that week"
            # rather than "hasn't picked". The screens tell those apart.
            "counts": {"stringValue": json.dumps(counts)},
            # Only once blanks are being charged, and absent before — so a
            # phone reading an older board, or a board from before the
            # deadline, charges nothing, which is correct for both.
            **({"emptyPoints": {"stringValue": json.dumps(empties)}}
               if charging_blanks else {}),
            "season": {"integerValue": str(season)},
            "week": {"integerValue": str(week)},
            "updatedAt": {"timestampValue":
                          now.isoformat().replace("+00:00", "Z")},
        }}
        req = urllib.request.Request(
            f"{FS}/{PARENT}/groups/{gid}/board/{season}_{week}",
            data=json.dumps(body).encode(), method="PATCH",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        _send_write(req)
        written += 1

    return written, len(lineups)


# ─── Notifications ───────────────────────────────────────────────────────
#
# Sent from here rather than a Cloud Function: this already runs every 60s
# during games, already holds admin credentials, and already knows kickoffs
# and finals. See notify.py for the reasoning and the de-dupe scheme.
#
# The rule every send obeys: this loop runs ~300 times a shift, so anything
# phrased as "send while X is true" sends 300 times. Each notification is
# recorded under a key naming the EVENT, and the record is checked first.


def _fs_patch(token, path, fields, mask=None):
    """PATCH a document.

    **WITHOUT [mask] THIS REPLACES THE WHOLE DOCUMENT.** That is the
    Firestore REST contract, and it is not what "patch" suggests: a PATCH
    carrying one field and no `updateMask` deletes every other field on
    the document. Three writes in this file were quietly doing that.

    Pass [mask] — the field names being written — whenever the document
    has anything on it worth keeping. Leave it off only when the fields
    given ARE the whole document.
    """
    url = f"{FS}/{PARENT}/{path}"
    if mask:
        url += "?" + "&".join(f"updateMask.fieldPaths={m}" for m in mask)
    req = urllib.request.Request(
        url,
        data=json.dumps({"fields": fields}).encode(), method="PATCH",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    _send_write(req)


def notify_finals(token, project, season, week, slate):
    """"Your pick is final" — once per person per game, ever.

    [slate] is build_slate output, NOT raw CFBD games: it carries the
    spread, and without the spread there is no telling whether the pick
    covered. Saying "final" when you mean "you won" is the sort of thing
    that gets a notification muted forever.

    Fires off the board rather than off lineups, so it can only ever
    mention a pick that has already been revealed to the group. A
    notification is a side channel; it must not say anything the app
    itself would not show you yet.
    """
    import notify

    final_ids = {g["id"] for g in slate if g["status"] == "final"}
    if not final_ids:
        return 0

    by_id = {g["id"]: g for g in slate}
    sent = 0

    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        doc = fs_get(token, f"groups/{gid}/board/{season}_{week}")
        raw = (doc or {}).get("fields", {}).get("json", {}).get("stringValue")
        if not raw:
            continue

        for uid, picks in json.loads(raw).items():
            for slot, pick in picks.items():
                gid_ = str(pick.get("gameId"))
                if gid_ not in final_ids:
                    continue

                key = notify.dedupe_key("final", uid, gid_)
                if notify.already_sent(
                        lambda p: fs_get(token, p), key):
                    continue

                from scoring import pick_result
                game = by_id[gid_]
                team = pick.get("team", "your pick")
                result = pick_result(game, team)
                # A push lands exactly on the number: worth zero, not a
                # miss (Nov 14 2026).
                title = {"covered": f"{team} covered ✅",
                         "missed": f"{team} missed ❌",
                         "push": f"{team} pushed: +0"}.get(result, "Final")
                body = (f"{game['awayTeam']} {game['awayScore']} — "
                        f"{game['homeTeam']} {game['homeScore']}")

                for dev, _ in notify.devices_for(
                        lambda p: fs_list(token, p), uid):
                    notify.send_to_token(token, project, dev, title, body,
                                         route="/gameday")
                notify.record_sent(
                    lambda p, f: _fs_patch(token, p, f), key, "final", uid)
                sent += 1
    return sent


def notify_lineup_reminders(token, project, season, week, slate, now):
    """"Your lineup isn't finished" — once per person per week.

    Only in the last few hours before the week's first kickoff. Earlier is
    nagging; afterwards it is pointless, because the games they still have
    to fill are the ones already under way.
    """
    import notify

    kickoffs = [g["startDate"] for g in slate if g.get("startDate")]
    if not kickoffs:
        return 0
    first = dt.datetime.fromisoformat(min(kickoffs).replace("Z", "+00:00"))
    hours_out = (first - now).total_seconds() / 3600
    if not (0 < hours_out <= REMINDER_HOURS):
        return 0

    sent = 0
    reminded = set()
    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        doc = fs_get(token, f"groups/{gid}/board/{season}_{week}")
        raw = (doc or {}).get("fields", {}).get("counts", {}) \
                         .get("stringValue")
        if not raw:
            continue

        for uid, made in json.loads(raw).items():
            if made >= 7 or uid in reminded:
                continue
            reminded.add(uid)

            key = notify.dedupe_key("reminder", uid, f"{season}_{week}")
            if notify.already_sent(lambda p: fs_get(token, p), key):
                continue

            left = 7 - int(made)
            body = (f"{left} slot{'s' if left != 1 else ''} still empty, and "
                    f"the first game kicks off soon.")
            for dev, _ in notify.devices_for(
                    lambda p: fs_list(token, p), uid):
                notify.send_to_token(token, project, dev,
                                     "Finish your lineup", body,
                                     route="/lineup")
            notify.record_sent(
                lambda p, f: _fs_patch(token, p, f), key, "reminder", uid)
            sent += 1
    return sent


def notify_last_chance(token, project, season, week, slate, now):
    """"Your first pick locks in 25 minutes" — once per person per week.

    The highest-intent notification this app can send. The existing reminder
    only fires for UNFINISHED lineups, so somebody who filled all seven days
    ago hears nothing at all — yet the last half hour before their earliest
    pick freezes is exactly when a person wants to change their mind, and
    after it they cannot.

    Their deadline is the earliest kickoff among their OWN picks, not the
    slate's first game. Since locking went per-game those are frequently
    different, and a Thursday night game somebody did not pick takes nothing
    away from them. This is `nextPickLockAt` in lib/features/home/domain/
    next_lock.dart, in Python — if you change how that moment is chosen,
    change it here too.

    DEDUPED BY EVENT KEY, per person per week. The live loop runs ~300 times
    a shift, so anything phrased as "send while X is true" sends 300 times.
    """
    import notify

    # Cheap gate first. A person's first lock is always AT some game's
    # kickoff, so if nothing on the slate starts inside the window then
    # nobody's window is open and there is no reason to read any lineups.
    window = dt.timedelta(minutes=LAST_CHANCE_MINUTES)
    starting_soon = False
    for game in slate:
        raw = game.get("startDate")
        if not raw:
            continue
        start = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if now < start <= now + window:
            starting_soon = True
            break
    if not starting_soon:
        return 0

    sent = 0
    seen = set()
    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        doc = fs_get(token, f"groups/{gid}/board/{season}_{week}")
        raw = (doc or {}).get("fields", {}).get("counts", {}) \
                         .get("stringValue")
        if not raw:
            continue

        for uid in json.loads(raw):
            if uid in seen:
                continue
            seen.add(uid)

            key = notify.dedupe_key("lastchance", uid, f"{season}_{week}")
            if notify.already_sent(lambda p: fs_get(token, p), key):
                continue

            lock_at = _first_pick_lock(
                slots_of(fs_get(token, f"users/{uid}/lineups/{season}_{week}")),
                now,
            )
            if lock_at is None or not (now < lock_at <= now + window):
                continue

            minutes = max(1, int((lock_at - now).total_seconds() // 60))
            body = (f"Your first pick locks in {minutes} "
                    f"minute{'s' if minutes != 1 else ''}. Last chance to "
                    f"change it.")
            for dev, _ in notify.devices_for(
                    lambda p: fs_list(token, p), uid):
                notify.send_to_token(token, project, dev,
                                     "Last chance", body, route="/lineup")
            notify.record_sent(
                lambda p, f: _fs_patch(token, p, f), key, "lastchance", uid)
            sent += 1
    return sent


def _first_pick_lock(slots, now):
    """Earliest kickoff among picks that have not started, or None.

    Mirrors nextPickLockAt in Dart. A slot with no recorded kickoff is
    skipped rather than guessed at — backfill_kickoffs.py exists for those,
    and inventing a deadline is worse than staying quiet about one.
    """
    soonest = None
    for value in (slots or {}).values():
        fields = value.get("mapValue", {}).get("fields", {})
        raw = fields.get("kickoffAt", {}).get("timestampValue")
        if not raw:
            continue
        kickoff = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if kickoff <= now:
            continue
        if soonest is None or kickoff < soonest:
            soonest = kickoff
    return soonest


def notify_reactions(token, project, season, week, now):
    """"Eric reacted to your picks" — batched, and deliberately vague.

    **It never says WHAT was said.** That is the point, not an oversight: the
    whole value of the reaction is being talked about, and a notification that
    quotes the joke is a notification nobody needs to act on. Withholding it
    turns the message into a reason to open the app, which is the only place
    the jokes live.

    **Batched per person, not per tap.** Seven picks times three groupmates is
    potentially twenty-one notifications about jokes on one Saturday, which is
    how an app gets muted. One message per person per REACTION_BATCH_MINUTES,
    naming who reacted and nothing else.

    **Only NEW reactors count.** Everything already announced is remembered in
    groups/{gid}/reactionNotify/{season}_{week}, so a reaction that has been
    reported once never counts again — including one that is taken back and
    put on a second time.
    """
    import notify

    sent = 0
    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        doc = fs_get(token, f"groups/{gid}/reactions/{season}_{week}")
        if not doc:
            continue

        # targetUid -> set of "reactor|gameId" currently on their picks.
        current = {}
        for key, value in (doc.get("fields") or {}).items():
            if "_" not in key:
                continue
            target_uid, _, game_id = key.partition("_")
            for reactor in (value.get("mapValue", {})
                                 .get("fields", {}) or {}):
                if reactor == target_uid:
                    continue  # cannot happen through the app; belt and braces
                current.setdefault(target_uid, set()).add(f"{reactor}|{game_id}")
        if not current:
            continue

        state_path = f"groups/{gid}/reactionNotify/{season}_{week}"
        state = (fs_get(token, state_path) or {}).get("fields", {})

        # STARTS FROM WHAT IS ALREADY THERE. This was an empty dict, and
        # the write below is an unmasked PATCH — so each pass replaced the
        # whole document with just the people notified in THAT pass, and
        # everybody else's `announced` list vanished. Their next reaction
        # then read as new again. In a group where two people get reactions
        # during the same game, that is a notification loop, and it would
        # only ever have shown up on a live Saturday.
        updates = dict(state)
        for target_uid, seen_now in current.items():
            prior = state.get(target_uid, {}).get("mapValue", {}) \
                         .get("fields", {})
            announced = {
                v.get("stringValue")
                for v in (prior.get("announced", {}).get("arrayValue", {})
                               .get("values") or [])
            }
            fresh = seen_now - announced
            if not fresh:
                continue

            # Hold off until the batch window has passed, so a flurry during
            # one game becomes one message rather than five.
            last_raw = prior.get("lastSentAt", {}).get("timestampValue")
            if last_raw:
                last = dt.datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
                if (now - last).total_seconds() < REACTION_BATCH_MINUTES * 60:
                    continue

            reactors = sorted({item.split("|")[0] for item in fresh})
            body = _reaction_body(token, reactors)
            for dev, _ in notify.devices_for(
                    lambda p: fs_list(token, p), target_uid):
                notify.send_to_token(token, project, dev,
                                     "Someone's talking", body,
                                     route="/gameday")
            sent += 1

            updates[target_uid] = {"mapValue": {"fields": {
                "announced": {"arrayValue": {"values": [
                    {"stringValue": item} for item in sorted(seen_now)
                ]}},
                "lastSentAt": {"timestampValue":
                               now.isoformat().replace("+00:00", "Z")},
            }}}

        if updates:
            _fs_patch(token, state_path, updates)
    return sent


def _reaction_body(token, reactor_uids):
    """Looks up first names, then hands off to the pure wording below."""
    names = []
    for uid in reactor_uids[:2]:
        doc = fs_get(token, f"users/{uid}")
        fields = (doc or {}).get("fields", {})
        name = (fields.get("username", {}).get("stringValue")
                or fields.get("displayName", {}).get("stringValue")
                or "Someone")
        names.append(name.split(" ")[0])
    return reaction_body(names, len(reactor_uids))


def reaction_body(names, total):
    """"Eric and Kade reacted to your picks" - and never what they said.

    Pure, so the plural is covered by a test. "1 others" is exactly the sort
    of thing that survives a visual check and reads as broken.

    [names] is at most the first two; [total] is how many people actually
    reacted, so the overflow is counted without looking up every name.

    NEVER names the reaction itself. The only way to find out what was said
    is to open the app - see notify_reactions.
    """
    shown = list(names[:2])
    extra = total - len(shown)

    if not shown:
        who = "Someone"
    elif extra > 0:
        who = f"{', '.join(shown)} and {extra} other{'s' if extra > 1 else ''}"
    elif len(shown) == 2:
        who = f"{shown[0]} and {shown[1]}"
    else:
        who = shown[0]

    return f"{who} reacted to your picks. Open Game Day to see what they said."


def notify_line_moves(token, project, season, week, slate, now):
    """"The line on BYU moved to -8.5" - the midweek reason to open the app.

    This app has a dead zone between Sunday and Thursday: nothing happens, so
    nobody looks. A line moving on a pick somebody already made is the one
    genuinely useful thing that happens in that window, and it is specific to
    betting against a spread rather than picking winners.

    Reads lineSnapshots, which the app writes on every save - a deduplicated
    history of the line each pick was made against. See savePicks in
    lineup_repository.dart for why it is an arrayUnion.

    ONLY BEFORE KICKOFF. Once a game starts the pick is frozen and the line is
    academic; telling somebody their number moved when they can do nothing
    about it is noise dressed as information.

    Deduped per person per game per line value, so a line that moves twice
    sends twice but a tick that sees the same move again sends nothing.
    """
    import notify

    by_id = {g["id"]: g for g in slate}
    sent = 0

    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        doc = fs_get(token, f"groups/{gid}/board/{season}_{week}")
        raw = (doc or {}).get("fields", {}).get("counts", {}) \
                         .get("stringValue")
        if not raw:
            continue

        for uid in json.loads(raw):
            lineup = fs_get(token, f"users/{uid}/lineups/{season}_{week}")
            snaps = (lineup or {}).get("fields", {}).get("lineSnapshots", {}) \
                                  .get("arrayValue", {}).get("values", [])
            if not snaps:
                continue

            # Last line this person actually saw for each game.
            seen = {}
            for entry in snaps:
                f = entry.get("mapValue", {}).get("fields", {})
                game_id = f.get("gameId", {}).get("stringValue")
                team = f.get("team", {}).get("stringValue")
                spread = f.get("spread", {}).get("doubleValue")
                if spread is None:
                    spread = f.get("spread", {}).get("integerValue")
                if game_id is None or spread is None:
                    continue
                seen[game_id] = (team, float(spread))

            for game_id, (team, old_line) in seen.items():
                game = by_id.get(game_id)
                if not game or game.get("spread") is None:
                    continue

                # Frozen picks cannot be changed, so the move is academic.
                start = game.get("startDate")
                if start:
                    kickoff = dt.datetime.fromisoformat(
                        start.replace("Z", "+00:00"))
                    if kickoff <= now:
                        continue

                new_line = float(game["spread"])
                if abs(new_line - old_line) < LINE_MOVE_MIN:
                    continue

                key = notify.dedupe_key(
                    "linemove", uid, f"{season}_{week}_{game_id}_{new_line}")
                if notify.already_sent(lambda p: fs_get(token, p), key):
                    continue

                body = (f"The line on {team} moved from "
                        f"{_line_str(old_line)} to {_line_str(new_line)}. "
                        f"Still happy with it?")
                for dev, _ in notify.devices_for(
                        lambda p: fs_list(token, p), uid):
                    notify.send_to_token(token, project, dev,
                                         "Line moved", body, route="/lineup")
                notify.record_sent(
                    lambda p, f: _fs_patch(token, p, f), key, "linemove", uid)
                sent += 1
    return sent


def _line_str(value):
    """-7.5 rather than -7.5000001, +3 rather than 3, and PK rather than +0.

    PK is what a zero spread is actually called; "+0" reads like a bug.
    """
    if abs(value) < 0.05:
        return "PK"
    return f"{value:+.1f}".rstrip("0").rstrip(".")


def notify_kickoffs(token, project, season, week, slate, now):
    """"Kickoff - You, Eric and Zane took Colorado."

    The moment this app is built around, pushed rather than only shown. Every
    other pick'em freezes a whole week at once; here each pick reveals at its
    own kickoff, and that has always happened silently.

    ONE MESSAGE PER GROUP PER GAME, not per person per pick. A game with four
    pickers in a group is one event, not four - and the same game across two
    groups is two different splits, so those are two messages.

    Sent only to people IN that group who picked that game: a reveal is only
    interesting if you have something riding on it.

    Deduped by group and game, so the 60-second loop cannot repeat it.
    Mirrors kickoffReveals in lib/features/leaderboard/domain/kickoff_reveal.
    dart - change how the split is described and change it in both.
    """
    import notify

    window = dt.timedelta(minutes=KICKOFF_WINDOW_MINUTES)
    just_started = []
    for game in slate:
        raw = game.get("startDate")
        if not raw:
            continue
        start = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if now - window <= start <= now and game.get("status") != "final":
            just_started.append((game, start))
    if not just_started:
        return 0

    sent = 0
    first_names = {}
    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        board = fs_get(token, f"groups/{gid}/board/{season}_{week}")
        # The revealed picks live under "json", NOT "picksJson" — checked
        # against write_boards rather than assumed. A wrong field name here
        # would fail silently and send nothing, forever.
        raw = (board or {}).get("fields", {}).get("json", {}) \
                           .get("stringValue")
        if not raw:
            continue
        try:
            # uid -> {slotName: {gameId, team, kickoffAt}} — see started_picks.
            picks = json.loads(raw)
        except ValueError:
            continue

        for game, _ in just_started:
            game_id = str(game.get("id"))

            # uid -> team, for everyone in this group who took this game.
            took = {}
            for uid, slots in picks.items():
                for entry in (slots or {}).values():
                    if str(entry.get("gameId")) == game_id:
                        took[uid] = entry.get("team")
            if not took:
                continue

            key = notify.dedupe_key("kickoff", gid, f"{season}_{week}_{game_id}")
            if notify.already_sent(lambda p: fs_get(token, p), key):
                continue

            # First names, so the push can say who — see kickoff_body.
            for uid in took:
                if uid not in first_names:
                    doc = fs_get(token, f"users/{uid}")
                    first_names[uid] = display_name_from(
                        (doc or {}).get("fields", {})).split(" ")[0]

            title = f"{game.get('awayTeam')} @ {game.get('homeTeam')}"
            for uid in took:
                # ⚠️ ONE KICKOFF PUSH PER PERSON PER GAME, ACROSS ALL THEIR
                # GROUPS. The de-dupe above names the GROUP and the game,
                # which is right for the event — each group is a different
                # split and a separate thing to say. It is wrong for the
                # phone.
                #
                # Logan and Ty are in four groups each. Without this, one
                # kickoff of one pick they share sends them four
                # near-identical pushes with the same title, and a seven-pick
                # Saturday is twenty-eight. The people most invested in the
                # app would be the ones it spammed, which is how an app gets
                # muted — and a muted phone is worth less than no
                # notification at all.
                #
                # Found by reading this before switching KICKOFF alerts on
                # for the first time, rather than by shipping it and hearing
                # about it on a Saturday.
                ukey = notify.dedupe_key(
                    "kickoff-user", uid, f"{season}_{week}_{game_id}")
                if notify.already_sent(lambda p: fs_get(token, p), ukey):
                    continue
                body = kickoff_body(took, first_names, uid)
                for dev, _ in notify.devices_for(
                        lambda p: fs_list(token, p), uid):
                    notify.send_to_token(token, project, dev, title, body,
                                         route="/gameday")
                notify.record_sent(
                    lambda p, f: _fs_patch(token, p, f), ukey, "kickoff", uid)
            notify.record_sent(
                lambda p, f: _fs_patch(token, p, f), key, "kickoff", gid)
            sent += 1
    return sent


def kickoff_body(took, names, me):
    """Who took which side, by name, for one person: "You, Eric and Zane took
    Colorado." / "You took Colorado. Eric and Zane took Miami."

    Logan, Oct 8 2026: "if you say all 3 of you to a group of 13 people it
    doesn't make any sense and you wouldn't know which 3 of you it was
    unless you dig for it". So: names, "you" for the reader, the reader's
    side first, then the bigger side. More than four on a side folds into
    "and N others".

    [took] uid -> team; [names] uid -> first name; [me] the reader's uid.
    Pure, so the wording is covered by test_kickoff_body.py.
    """
    if not took:
        return "Kickoff."
    by_team = {}
    for uid, team in took.items():
        by_team.setdefault(team, []).append(uid)
    order = sorted(by_team.items(),
                   key=lambda kv: (me not in kv[1], -len(kv[1]), kv[0]))
    sentences = []
    for team, uids in order:
        people = (["you"] if me in uids else []) + sorted(
            names.get(u) or "Someone" for u in uids if u != me)
        sentences.append(f"{_people(people)} took {team}.")
    return " ".join(sentences)


def _people(people):
    """"You", "You and Eric", "You, Eric and Zane", "You, Eric, Zane and 4
    others" — capitalised for the start of a sentence."""
    if len(people) > 4:
        people = people[:3] + [f"{len(people) - 3} others"]
    text = (people[0] if len(people) == 1
            else ", ".join(people[:-1]) + " and " + people[-1])
    return text[0].upper() + text[1:]


# How soon after a game starts the kickoff notification is still worth
# sending. Short: this is a moment, and a push about a game that started half
# an hour ago is just noise.
KICKOFF_WINDOW_MINUTES = 6


# How far a line has to move before it is worth a notification. Half a point
# is noise; a full point can change whether a pick is worth keeping.
LINE_MOVE_MIN = 1.0


# One message per person per this many minutes. Long enough that a flurry
# during one game is a single notification; short enough that it still feels
# like it happened just now.
REACTION_BATCH_MINUTES = 15


# How close to somebody's OWN first kickoff the last-chance nudge fires.
# Short on purpose: it exists to catch a change of mind, and a warning two
# hours out is just another reminder.
LAST_CHANCE_MINUTES = 30


# How long before the week's first kickoff a "finish your lineup" nudge is
# still useful rather than nagging.
REMINDER_HOURS = 6


def _ranks(totals):
    """uid -> standings position, ties sharing a place.

    COMPETITION ranking (1, 1, 3 — not 1, 1, 2), matching `rankAt` in
    lib/core/utils/ranking.dart. This has to agree with the app exactly:
    a notification saying "now 2nd" against a screen saying "3rd" is worse
    than sending nothing at all.

    Ties matter for a second reason here — two people level on points have
    not overtaken each other, so neither should be told they moved.
    """
    return {
        uid: 1 + sum(1 for other in totals.values()
                     if other["points"] > t["points"])
        for uid, t in totals.items()
    }


def notify_rank_changes(token, project, season, week, gid, old, new,
                        group_name):
    """"You moved in the standings" — once per person per group per week.

    Only sent to people who CHANGED POSITION. Points moving is not news;
    everyone's points move every Saturday. Overtaking somebody is.
    """
    import notify

    shared = set(old) & set(new)
    if len(shared) < 2:
        return 0                      # a group of one has no standings

    before = _ranks({u: old[u] for u in shared})
    after = _ranks({u: new[u] for u in shared})

    sent = 0
    for uid in shared:
        moved = before[uid] - after[uid]      # positive = moved up
        if moved == 0:
            continue

        # Keyed on the week, not the position, so the same week's shuffling
        # can't notify somebody twice as later games land.
        key = notify.dedupe_key("rank", uid, f"{gid}_{season}_{week}")
        if notify.already_sent(lambda p: fs_get(token, p), key):
            continue

        title = ("You moved up 📈" if moved > 0 else "You slipped 📉")
        body = (f"{abs(moved)} place{'s' if abs(moved) != 1 else ''} "
                f"{'up' if moved > 0 else 'down'} in {group_name} — "
                f"now {after[uid]} of {len(shared)}.")
        for dev, _ in notify.devices_for(lambda p: fs_list(token, p), uid):
            notify.send_to_token(token, project, dev, title, body,
                                 route="/leaderboard")
        notify.record_sent(
            lambda p, f: _fs_patch(token, p, f), key, "rank", uid)
        sent += 1
    return sent


# How long a fresh nudge is left to nudge_function before this steps in.
# The function answers in seconds; five minutes is not a delay anybody
# waits through, it is proof the function did not run.
NUDGE_FUNCTION_GRACE = dt.timedelta(minutes=5)

# How long a CLAIMED nudge is left alone. A claim with no `sentAt` after this
# long means the function died halfway through sending, and delivering again
# is better than a nudge that silently never arrives — even though a few
# people who already got it will get it twice.
NUDGE_CLAIM_EXPIRY = dt.timedelta(minutes=15)


def nudge_waiting_on_function(fields, now):
    """Whether to leave this request to nudge_function for now.

    **WHY THE SCHEDULER DOES NOT JUST SEND IT TOO.** Both would deliver,
    and everybody in the group would be nudged twice. The function claims
    a request by stamping `claimedAt` in a transaction before it sends, so
    this has two things to respect: a request too new for the function to
    have had its go, and a claim too recent to be a crash.
    """
    def stamp(name):
        raw = fields.get(name, {}).get("timestampValue")
        return (dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if raw else None)

    requested = stamp("requestedAt")
    if requested and now - requested < NUDGE_FUNCTION_GRACE:
        return True
    claimed = stamp("claimedAt")
    if claimed and now - claimed < NUDGE_CLAIM_EXPIRY:
        return True
    return False


def deliver_nudges(token, project, season, week):
    """Send the reminders a COMMISSIONER asked for.

    The app cannot send a push itself -- that needs a server key, and a key
    inside an app binary is a key anybody can extract. So a commissioner's
    tap writes groups/{gid}/nudges/{season}_{week}, and since Sep 11 2026
    nudge_function delivers it within seconds. This is the BACKUP: it only
    delivers a request the function has not, once it has had its chance.

    `sentAt` on the request is the de-dupe, in the same spirit as the rest
    of this file -- the marker names the EVENT, not the moment. The security
    rules let a client CREATE that document and never update or delete it,
    so a nudge cannot be replayed by anybody but this function.
    """
    # Every other sender in this file imports notify locally; this one did
    # not, so the whole function died on `name 'notify' is not defined` the
    # moment a commissioner actually used the button. It failed inside
    # send_notifications' per-label try, so the only trace was one quiet
    # line in a log nobody reads.
    import notify

    sent = 0
    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        doc = fs_get(token, f"groups/{gid}/nudges/{season}_{week}")
        if doc is None:
            continue
        fields = doc.get("fields", {})
        # Checked every run, and this loop runs every 60 seconds during a
        # shift -- without it one nudge would be re-sent three hundred times.
        if fields.get("sentAt", {}).get("timestampValue"):
            continue
        # THE BACKUP, NOT THE SENDER, since Sep 11 2026. nudge_function
        # delivers a request the moment it is written; this only picks up
        # what that missed. See nudge_waiting_on_function for the two
        # windows it respects.
        if nudge_waiting_on_function(fields, dt.datetime.now(dt.timezone.utc)):
            continue

        uids = [v.get("stringValue") for v in
                fields.get("uids", {}).get("arrayValue", {}).get("values", [])]
        name = group.get("fields", {}).get("name", {}) \
                    .get("stringValue", "your group")

        for uid in uids:
            if not uid:
                continue
            for dev, _ in notify.devices_for(lambda p: fs_list(token, p), uid):
                notify.send_to_token(
                    token, project, dev,
                    "Your lineup isn't finished",
                    f"The commissioner of {name} is waiting on your picks.",
                    route="/lineup")
            sent += 1

        # Stamped even when nobody was reachable. The request HAS been
        # handled, and leaving it pending would retry the same empty send on
        # every tick for the rest of the week.
        # Masked so the request itself survives being answered. Unmasked,
        # stamping the delivery deleted `uids` and `requestedBy`, leaving a
        # document that says a nudge went out and cannot say to whom.
        _fs_patch(token, f"groups/{gid}/nudges/{season}_{week}", {
            "sentAt": {"timestampValue": dt.datetime.now(dt.timezone.utc)
                       .isoformat().replace("+00:00", "Z")},
        }, mask=["sentAt"])
    return sent


# ─── Which notifications are switched on ─────────────────────────────────
#
# A notification path that has never delivered to a human is not a feature,
# it is a hypothesis. Line moves and kickoffs were built on Aug 16 and both
# would otherwise debut on opening Saturday alongside two other first-time
# push paths, on a scheduler that is mid-migration.
#
# **They cannot be held by simply not pushing this file.** Every notifier
# lives in one list that live_refresh.py drives through send_notifications,
# so pushing update_cache.py at all — for reactions, or for anything else —
# used to turn these two on with it. That is what this switch is for: it
# decouples "the scheduler is current" from "these two are live".
#
# OFF unless the environment says otherwise, and named per path so they can
# be turned on one at a time, on different weekends. Set in the workflow's
# env block (or Cloud Run's) to enable:
#
#     NOTIFY_LINE_MOVES: '1'
#     NOTIFY_KICKOFFS: '1'
#
# Nothing else is gated. Finals, reminders, last chance, reactions, nudges
# and Live Activities are all either proven against real people or already
# running, and adding switches to those would only create a way to turn off
# something that works.
GATED_NOTIFICATIONS = {
    "line moves": "NOTIFY_LINE_MOVES",
    "kickoffs": "NOTIFY_KICKOFFS",
    # OFF until build 58 — the first app that can SHOW a matchup — is the
    # one people have. An alert about a feature your app cannot display is
    # just confusing. Turn on in update-cache.yml once 58 is approved.
    "matchups": "NOTIFY_MATCHUPS",
}

# Which switches this process has already reported. A live shift calls
# send_notifications ~300 times, so an unconditional line would print 600
# times a Saturday and teach everyone to skim the log — and the log is where
# you look when a notification did not arrive.
_reported_flags = set()


def notification_enabled(label, env=None):
    """Whether a gated notifier should run. Ungated ones always do.

    Split out and given an [env] seam so the rule is testable without
    setting process environment variables.
    """
    flag = GATED_NOTIFICATIONS.get(label)
    if flag is None:
        return True
    source = os.environ if env is None else env
    return source.get(flag) == "1"


def send_notifications(token, season, week, slate):
    """Every notification for this tick. Never raises.

    Wrapped whole, because notifications are the least important thing this
    job does. Scores being fresh is what people actually depend on; a
    failed send must not cost them that.
    """
    total = 0
    now = dt.datetime.now(dt.timezone.utc)
    for label, fn in (
        ("finals", lambda: notify_finals(token, PROJECT, season, week, slate)),
        ("reminders", lambda: notify_lineup_reminders(
            token, PROJECT, season, week, slate, now)),
        ("last chance", lambda: notify_last_chance(
            token, PROJECT, season, week, slate, now)),
        ("reactions", lambda: notify_reactions(
            token, PROJECT, season, week, now)),
        ("line moves", lambda: notify_line_moves(
            token, PROJECT, season, week, slate, now)),
        ("kickoffs", lambda: notify_kickoffs(
            token, PROJECT, season, week, slate, now)),
        ("nudges", lambda: deliver_nudges(token, PROJECT, season, week)),
        # Last, and inside the same wrapper: a lock-screen decoration must
        # never be able to cost the scores their refresh.
        ("live activities", lambda: push_live_activities(
            token, season, week, slate, now)),
    ):
        if not notification_enabled(label):
            # Said once per process, not once per tick. A switch nobody can
            # see is indistinguishable from a bug, which is the shape of the
            # July outage: something exited 0 and stayed quiet for nine days.
            if label not in _reported_flags:
                _reported_flags.add(label)
                print(f"  {label} notifications OFF "
                      f"({GATED_NOTIFICATIONS[label]} is not '1')")
            continue
        try:
            total += fn()
        except Exception as e:
            print(f"  {label} notifications skipped: {e}")
    return total


# ─── Season standings ────────────────────────────────────────────────────
#
# Clients used to total the season themselves: for every week played, for
# every member, fetch that lineup and score it. weeks × members reads per
# view, and the Home screen did it for every group you belong to. Cheap in
# week 1, ~180 reads per Home open by November, and it got worse every week.
#
# This does the arithmetic once and writes the answer, so a client reads one
# document. Same shape as the reveal board.
#
# Scoring lives in scoring.py, which is a SECOND COPY of rules that also
# exist in Dart — see the warning at the top of that file, and the parity
# fixture that keeps the two honest.
#
# Deliberately NOT called from live_refresh.py's per-tick loop: totals move
# only when a game goes final, so recomputing every 60 seconds would cost
# members × weeks reads a minute to produce the same answer.


def fs_query_group(token, collection_id):
    """Every document in a collection, wherever it sits under a user.

    One request instead of a document read per user per tick. Finding the
    handful of live activity tokens the naive way would be ~9,000 reads
    across a 5.5 hour Saturday at 28 users.
    """
    body = {"structuredQuery": {
        "from": [{"collectionId": collection_id, "allDescendants": True}]}}
    req = urllib.request.Request(
        f"{FS}/{PARENT}:runQuery", data=json.dumps(body).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    rows = json.load(urllib.request.urlopen(req, timeout=20))
    return [r["document"] for r in rows if "document" in r]


def fs_delete(token, path):
    req = urllib.request.Request(
        f"{FS}/{PARENT}/{path}", method="DELETE",
        headers={"Authorization": f"Bearer {token}"})
    try:
        urllib.request.urlopen(req, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    written(path)


def _kickoff_label(start_date):
    """"7:30 PM" in Eastern, which is how the app prints a kickoff.

    The card is one person's, but the scheduler has no idea where they are.
    Eastern is the league's clock and the one every broadcast uses, and a
    time that is an hour out is still recognisably the right game; a time
    computed in UTC is not.
    """
    if not start_date:
        return ""
    try:
        when = dt.datetime.fromisoformat(str(start_date).replace("Z", "+00:00"))
    except ValueError:
        return ""
    eastern = when + dt.timedelta(hours=-4)
    hour = eastern.hour % 12 or 12
    return f"{hour}:{eastern.minute:02d} {'AM' if eastern.hour < 12 else 'PM'}"


def _game_clock(game):
    """"Q2 8:14" while a game is being played, else empty."""
    period = game.get("period")
    clock = game.get("clock")
    parts = []
    if period:
        parts.append(f"Q{period}")
    if clock:
        parts.append(str(clock))
    return " ".join(parts)


def push_live_activities(token, season, week, slate, now):
    """Drive everyone's lock-screen card. Returns how many were pushed.

    THIS IS WHAT MAKES THE FEATURE WORTH HAVING. Without it a Live Activity
    only moves while the app is open, which is exactly when nobody needs
    one — the whole value is a lock screen that keeps up while the game is
    on television and the phone is face down.

    Reads LINEUPS rather than the group board, which is the opposite of
    every other notification here and is correct: a card is only ever shown
    to its own owner, so there is nothing to reveal. The board deliberately
    withholds picks that have not kicked off, and a score built from it
    would be missing the very games still to come.

    Never raises. A lock-screen decoration must not be able to cost the
    scores their refresh — the same wrapper the other notifications get.
    """
    import live_activity
    from scoring import SLOT_POINTS, did_cover, is_covering, pick_result

    p8 = os.environ.get("APNS_KEY_P8", "").replace("\\n", "\n").strip()
    if not p8:
        return 0  # not configured yet — see HANDOFF.md

    try:
        rows = fs_query_group(token, "liveActivities")
    except Exception as e:
        print(f"live activities: could not list tokens ({e})")
        return 0

    by_id = {g["id"]: g for g in slate}
    pushed = 0

    for doc in rows:
        try:
            fields = doc.get("fields", {})
            if int(fields.get("season", {}).get("integerValue", 0)) != season:
                continue
            if int(fields.get("week", {}).get("integerValue", 0)) != week:
                continue
            device = fields.get("token", {}).get("stringValue")
            if not device:
                continue

            # .../documents/users/{uid}/liveActivities/{weekId}
            parts = doc["name"].split("/")
            uid = parts[parts.index("users") + 1]

            slots = slots_of(fs_get(token, f"users/{uid}/lineups/{season}_{week}"))
            if not slots:
                continue

            won = lost = playing = to_come = 0
            # YOUR SEVEN, in the card's own words — biggest call first, the
            # same order the app builds them in. The push has to carry
            # these: an update replaces the whole content state, so a state
            # without them empties the strip the reader chose.
            card_picks = []
            for slot, value in sorted(
                    slots.items(),
                    key=lambda kv: SLOT_POINTS.get(kv[0], 0), reverse=True):
                points = SLOT_POINTS.get(slot)
                f = value.get("mapValue", {}).get("fields", {})
                game = by_id.get(f.get("gameId", {}).get("stringValue", ""))
                if points is None or game is None:
                    continue
                team = f.get("team", {}).get("stringValue")
                covered = did_cover(game, team)
                # What the CARD shows for a live game is where it stands now
                # — did_cover is None until final, so every live pick used
                # to go out as short. The won/lost sums below still score
                # from did_cover: those are points actually banked.
                showing = is_covering(game, team)
                result = pick_result(game, team)
                if game["status"] == "final":
                    if covered:
                        won += points
                    elif result == "missed":
                        # A push is worth zero, not lost — the app's own
                        # tally reads it the same way (Nov 14 2026).
                        lost += points
                elif game["status"] == "in_progress":
                    playing += 1
                else:
                    to_come += 1

                card_picks.append(live_activity.build_pick(
                    slot=slot.upper(),
                    team=team or "",
                    away_team=game.get("awayTeam") or "",
                    home_team=game.get("homeTeam") or "",
                    away_score=game.get("awayScore"),
                    home_score=game.get("homeScore"),
                    status=("final" if game["status"] == "final"
                            else "live" if game["status"] == "in_progress"
                            else "scheduled"),
                    covered=showing,
                    push=result == "push",
                    kickoff=_kickoff_label(game.get("startDate")),
                    clock=_game_clock(game),
                ))

            # The group the app pinned onto this card. Read from the same doc
            # as the token so the two can never disagree about which card is
            # which.
            group_id = fields.get("groupId", {}).get("stringValue")
            rank, size = _season_placing(token, season, uid, group_id)
            state = live_activity.build_content_state(
                won_points=won, lost_points=lost,
                picks_playing=playing, picks_to_come=to_come,
                # The scheduler cannot know the reader's chosen style, and
                # the app redraws the card whenever it is open. Plus/minus
                # is the default and the shape the card was designed for.
                style="plusMinus",
                rank=rank, group_size=size, now=now,
                picks=card_picks,
            )

            status, body = live_activity.send_update(device, state, p8)
            if live_activity.is_dead_token(status, body):
                # Swiped away, or the week ended. Retrying forever against a
                # dead address wastes an afternoon of pushes on nobody.
                fs_delete(token, f"users/{uid}/liveActivities/{season}_{week}")
            elif status == 200:
                pushed += 1
            else:
                print(f"live activity {uid}: {status} {body[:120]}")
        except Exception as e:
            print(f"live activity skipped for one user: {e}")

    return pushed


def _season_placing(token, season, uid, group_id=None):
    """(rank, group size) from the published standings, or (None, None).

    ALWAYS the group the app pinned when it started the card — never
    "whichever one they lead right now". A Live Activity's name is fixed for
    the card's entire life (ActivityKit attributes cannot be updated) while
    this rank is pushed afresh every minute, so picking the best-ranked group
    here would put "Andrus Crew" beside a rank in SF Substation half way
    through an afternoon. One lineup is shared across every group, so the
    points are identical everywhere and it is OTHER people's scores that
    reorder them: that drift is ordinary, not a corner case.

    pinnedOrBest on the Dart side is the other half of this agreement. If you
    change how a group is chosen, change it in both languages — the card is
    assembled from both and neither can see the other.

    No recorded group means NO placing. A gap is honest; a rank belonging to
    a league the card is not naming is not.

    Cheap: this is one document, written by the scheduler itself.
    """
    if not group_id:
        return (None, None)

    doc = fs_get(token, f"groups/{group_id}/standings/{season}")
    raw = (doc or {}).get("fields", {}).get("json", {}).get("stringValue")
    if not raw:
        return (None, None)
    try:
        rows = json.loads(raw)
    except ValueError:
        return (None, None)

    # THE DOCUMENT IS A MAP KEYED BY UID, not a list of rows. This read it
    # as a list — `for r in rows` over a dict yields its KEYS, so the very
    # first `r.get("points")` raised `'str' object has no attribute 'get'`
    # and the whole push for that person died inside the per-user `try`,
    # printing one line and moving on. Every Live Activity card belonging
    # to somebody in a group was failing this way, silently, and the
    # feature exists precisely for the hours when nobody is looking at the
    # app to notice.
    #
    # The list form is still accepted, because write_season_standings is
    # not the only thing that has ever written this and a shape assumption
    # is what caused this in the first place.
    if isinstance(rows, dict):
        points = {u: (r or {}).get("points", 0) for u, r in rows.items()}
    elif isinstance(rows, list):
        points = {
            r.get("uid"): r.get("points", 0)
            for r in rows if isinstance(r, dict)
        }
    else:
        return (None, None)

    if uid not in points:
        return (None, None)

    mine = points[uid]
    # Tie-aware, like ranksFor in Dart: level on points means level in the
    # standings, not ordered by whoever loaded first.
    ahead = sum(1 for p in points.values() if p > mine)
    return (ahead + 1, len(points))


def cached_games(token, season, weeks):
    """Every game row already published for these app weeks, flattened.

    Read before writing so a run can never publish a live field emptier
    than the one it is replacing — see scoring.carry_live_forward. Costs
    one Firestore read per week and buys the whole board its floor.
    """
    out = []
    for week in weeks:
        try:
            doc = fs_get(token, f"cache/slate_{season}_{week}")
        except Exception as e:
            print(f"  prior slate_{season}_{week} unreadable: {e}")
            continue
        if not doc:
            continue
        raw = doc.get("fields", {}).get("gamesJson", {}).get("stringValue")
        if raw:
            out.extend(json.loads(raw))
    return out


def write_season_standings(token, season, through_week):
    from scoring import build_slate, weekly_lost, weekly_points

    # One slate per week, shared across every group.
    slates = {}
    # FROM ONE, and that is deliberate rather than left over. Week 0 —
    # the PRESEASON — is never charged to the season:
    # eight games, seven picks, so it is decided by stacking order and most
    # teams are not even on it. It is played for real and then not counted.
    # Mirrors countsTowardSeason in lib/core/utils/season_weeks.dart.
    for week in range(1, through_week + 1):
        doc = fs_get(token, f"cache/slate_{season}_{week}")
        if not doc:
            continue
        fields = doc.get("fields", {})
        games_raw = fields.get("gamesJson", {}).get("stringValue")
        lines_raw = fields.get("linesJson", {}).get("stringValue")
        if not games_raw:
            continue
        slates[week] = build_slate(
            json.loads(games_raw), json.loads(lines_raw or "[]"))

    if not slates:
        # NOTHING SCORED YET, but the global board still gets written —
        # with everybody on zero. An empty document and a missing one look
        # identical to a client, and "the season has not started" is a
        # different thing from "this feature is broken". It also means the
        # board can be looked at before Sep 3 rather than shipping
        # unverified into the first week that counts.
        write_global_standings(token, season, through_week, {}, {})
        return 0, 0

    lineups = {}  # (uid, week) -> picks, so shared members are read once
    written = 0
    matchup_sent = 0
    opponent_alerts = {}  # uid -> [(group, opp, mine, theirs)], sent at end

    for group in fs_list(token, "groups"):
        gid = group["name"].rsplit("/", 1)[-1]
        members = [
            v.get("stringValue")
            for v in group.get("fields", {}).get("memberUids", {})
            .get("arrayValue", {}).get("values", [])
        ]

        totals = {}
        week_scores = {}  # week -> uid -> won − lost
        for uid in members:
            if not uid:
                continue
            points = lost = picks_made = 0
            prior_points = prior_lost = 0
            for week, games in slates.items():
                if (uid, week) not in lineups:
                    doc = fs_get(token, f"users/{uid}/lineups/{season}_{week}")
                    slots = (doc or {}).get("fields", {}).get(
                        "slots", {}).get("mapValue", {}).get("fields", {})
                    lineups[(uid, week)] = {
                        name: {
                            "gameId": v.get("mapValue", {}).get("fields", {})
                                       .get("gameId", {}).get("stringValue"),
                            "team": v.get("mapValue", {}).get("fields", {})
                                     .get("team", {}).get("stringValue"),
                        }
                        for name, v in slots.items()
                    }
                picks = lineups[(uid, week)]
                won_w = weekly_points(picks, games)
                lost_w = weekly_lost(picks, games)
                # The week score for matchups — won − lost, the number the
                # app's weekly tab prints. See notify_matchups.
                week_scores.setdefault(week, {})[uid] = won_w - lost_w
                points += won_w
                lost += lost_w
                picks_made += len(picks)
                if week < through_week:
                    prior_points += won_w
                    prior_lost += lost_w
            # `lost` is what makes a HALF-PLAYED week readable. See
            # scoring.weekly_lost: a season score of `won - lost` charges
            # only what has actually been decided, and still equals
            # `2 x won - 28 x weeks` once every game is final.
            #
            # `prior*` is where each member STARTED this week — every week
            # before the current one. Game Day adds its own live week on top
            # of it, on the phone, every minute. Logan, Sep 11 2026:
            # "everyone should show the points they ended with last week not
            # 0 again ... If someone had -7 they would show -7 and then
            # update as the new games go in." Published rather than derived
            # on the phone, because the phone cannot read other members'
            # past lineups and the live week must not wait on this job.
            totals[uid] = {"points": points, "pointsLost": lost,
                           "priorPoints": prior_points,
                           "priorLost": prior_lost,
                           "picksMade": picks_made}

        # Read the standings we're about to replace, so we can tell who
        # actually moved. Done before the write, obviously, and treated as
        # optional — never let a notification stop the standings updating.
        try:
            previous = fs_get(token, f"groups/{gid}/standings/{season}")
            old_raw = (previous or {}).get("fields", {}) \
                .get("json", {}).get("stringValue")
            if old_raw:
                notify_rank_changes(
                    token, PROJECT, season, through_week, gid,
                    json.loads(old_raw), totals,
                    (group.get("fields", {}).get("name", {})
                     .get("stringValue") or "your group"))
        except Exception as e:
            print(f"  rank notifications skipped: {e}")

        # Matchup alerts, for groups whose commissioner turned them on.
        # Same rule as the rank alerts: never let them stop the standings.
        gfields = group.get("fields", {})
        if (gfields.get("matchups", {}).get("booleanValue") is True
                and notification_enabled("matchups")):
            try:
                matchup_sent += notify_matchups(
                    token, PROJECT, season, through_week, gid,
                    gfields.get("name", {}).get("stringValue") or "your group",
                    [m for m in members if m], week_scores,
                    slates.get(through_week, []), opponent_alerts)
            except Exception as e:
                print(f"  matchup alerts skipped: {e}")

        body = {"fields": {
            "json": {"stringValue": json.dumps(totals)},
            "season": {"integerValue": str(season)},
            "throughWeek": {"integerValue": str(through_week)},
            "updatedAt": {"timestampValue": dt.datetime.now(dt.timezone.utc)
                          .isoformat().replace("+00:00", "Z")},
        }}
        req = urllib.request.Request(
            f"{FS}/{PARENT}/groups/{gid}/standings/{season}",
            data=json.dumps(body).encode(), method="PATCH",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        _send_write(req)
        written += 1

    try:
        matchup_sent += send_opponent_alerts(
            token, PROJECT, season, through_week, opponent_alerts)
        if matchup_sent:
            print(f"  sent {matchup_sent} matchup alert(s)")
    except Exception as e:
        print(f"  opponent alerts skipped: {e}")

    write_global_standings(token, season, through_week, slates, lineups)
    return written, len(slates)


# ─── Matchup alerts ───────────────────────────────────────────────────────
#
# Logan, Oct 4 2026: "Add the matchup alerts". Two, both once per person
# per week: who you play (Wednesday), and how it went (when the week is
# over). Pairings come from matchups.py, the scheduler's copy of the app's
# rules, pinned to it by matchup_cases.json. Wording and timing live in
# matchup_alerts.py, where they are tested.

_names_cache = {}


def _name_of(token, uid):
    if uid not in _names_cache:
        doc = fs_get(token, f"users/{uid}") or {}
        _names_cache[uid] = display_name_from(doc.get("fields", {}))
    return _names_cache[uid]


def notify_matchups(token, project, season, week, gid, group_name, members,
                    week_scores, games, opponent_alerts):
    """Queue this group's Wednesday alerts and send its results.

    Returns how many RESULT alerts went out; the Wednesday ones are queued
    in [opponent_alerts] so somebody in two matchup groups gets one alert
    naming both opponents, not two.
    """
    import matchups
    import matchup_alerts
    import notify

    now = dt.datetime.now(dt.timezone.utc)
    current = week_scores.get(week, {})
    # Records count FINISHED weeks only — every week before this one, as in
    # the app (weekIsFinished).
    finished = {w: sc for w, sc in week_scores.items() if w < week}
    records = matchups.records_from(members, gid, finished)
    seeds = matchups.standings_order(records)
    semis = finished.get(matchups.SEMIFINAL_WEEK)
    pairings = matchups.schedule_for(members, gid, week, seeds, semis)
    if not pairings:
        return 0

    # Wednesday: queue who-you-play.
    kickoffs = [g["startDate"] for g in games if g.get("startDate")]
    first = (dt.datetime.fromisoformat(min(kickoffs).replace("Z", "+00:00"))
             if kickoffs else None)
    if matchup_alerts.opponent_window(now, first):
        for uid in members:
            p = matchups.pairing_of(pairings, uid)
            if p is None:
                continue
            opp = matchups.opponent_in(p, uid)
            opponent_alerts.setdefault(uid, []).append((
                group_name,
                None if opp is None else _name_of(token, opp),
                matchups.record_label(records.get(uid, [0, 0, 0, 0])),
                None if opp is None
                else matchups.record_label(records.get(opp, [0, 0, 0, 0])),
            ))

    # The week is over: send each result, once.
    if not matchup_alerts.week_over(games) or not current:
        return 0
    with_this_week = dict(finished)
    with_this_week[week] = current
    after = matchups.records_from(members, gid, with_this_week)
    avg = matchups.average_of(current)
    sent = 0
    for uid in members:
        p = matchups.pairing_of(pairings, uid)
        if p is None or uid not in current:
            continue
        key = notify.dedupe_key("matchup_result", uid,
                                f"{gid}_{season}_{week}")
        if notify.already_sent(lambda q: fs_get(token, q), key):
            continue
        opp = matchups.opponent_in(p, uid)
        theirs = avg if opp is None else current.get(opp)
        if theirs is None:
            continue
        title, body = matchup_alerts.result_message(
            group_name, None if opp is None else _name_of(token, opp),
            current[uid], theirs,
            matchups.record_label(after.get(uid, [0, 0, 0, 0])))
        for dev, _ in notify.devices_for(lambda q: fs_list(token, q), uid):
            notify.send_to_token(token, project, dev, title, body,
                                 route="/home")
        notify.record_sent(lambda q, f: _fs_patch(token, q, f), key,
                           "matchup_result", uid)
        sent += 1
    return sent


def send_opponent_alerts(token, project, season, week, opponent_alerts):
    """The Wednesday alert — one per person, naming every opponent."""
    import matchup_alerts
    import notify

    sent = 0
    for uid, entries in opponent_alerts.items():
        key = notify.dedupe_key("matchup_opponent", uid, f"{season}_{week}")
        if notify.already_sent(lambda q: fs_get(token, q), key):
            continue
        title, body = matchup_alerts.opponent_message(entries, week)
        for dev, _ in notify.devices_for(lambda q: fs_list(token, q), uid):
            notify.send_to_token(token, project, dev, title, body,
                                 route="/home")
        notify.record_sent(lambda q, f: _fs_patch(token, q, f), key,
                           "matchup_opponent", uid)
        sent += 1
    return sent


def display_name_from(fields):
    """What the app calls this person.

    **MIRRORS `displayNameFrom` in profile_setup.dart, and the ORDER is the
    whole content of it: username first, THEN displayName.** Getting it
    backwards was the first version of this function, and it put the
    Google/Apple name on the global board while every other screen in the
    app showed the chosen one — Logan's dad appeared as "jandrus12" where
    he had set "Gramps", and five other people were wrong the same way.

    A name is not cosmetic on a leaderboard. It is how somebody finds
    themselves.
    """
    username = fields.get("username", {}).get("stringValue")
    if username and username.strip():
        return username.strip()
    display = fields.get("displayName", {}).get("stringValue")
    if display and display.strip():
        return display.strip()
    # A missing name is not a reason to drop somebody from a board they
    # are playing on.
    return "Player"


def write_global_standings(token, season, through_week, slates, lineups):
    """One document holding every player's season total.

    **It walks PEOPLE, not groups, and that is the whole correction.** The
    first version totalled the group walk, which quietly meant "everyone in
    a group" — on Aug 20 that was 11 of 23 accounts, and four of the twelve
    it missed had lineups with real picks in them. A GLOBAL board that
    silently omits people who are playing is worse than no board, because
    nobody can tell it is doing it.

    **Who counts as playing:** anybody with a lineup document for this
    season, or anybody in a group. An account that has done neither is
    somebody who signed in once, and listing them would be a column of
    strangers on nothing.

    `cache/{doc}` is readable by anybody signed in and writable by nobody
    (firestore.rules), so this needs no rules change and no per-user
    fan-out. Names are baked in because the client cannot list `users/` —
    profiles carry names and emails, and that listing is the owner's admin
    screen alone.

    [lineups] is the cache the season walk already filled, so a member of a
    group costs no extra reads here; only the people outside every group
    are new.
    """
    from scoring import weekly_lost, weekly_points

    in_group = set()
    for group in fs_list(token, "groups"):
        for v in (group.get("fields", {}).get("memberUids", {})
                  .get("arrayValue", {}).get("values", [])):
            if v.get("stringValue"):
                in_group.add(v["stringValue"])

    # LISTING `users/` IS NOT THE SAME AS LISTING PEOPLE, and that gap is
    # what kept new players off this board. A Firestore collection listing
    # returns DOCUMENTS; an account whose `users/{uid}` profile has never
    # been written has subcollections (its lineups) and no document, so it
    # is simply absent from the listing. On Aug 28 2026 that was 5 of 34
    # accounts, and one of them — Cooper Hall, who had joined a group that
    # same day — was the report: "the global leaderboard hasn't added new
    # users that have joined the app."
    #
    # So the walk is the UNION of the profile listing and everybody in a
    # group. Group membership is already gathered above and costs nothing
    # extra, and it is the right second source: somebody in a group is
    # unambiguously playing.
    #
    # Deliberately NOT every Auth account. Four of the five missing here
    # were abandoned DUPLICATE accounts, in no group, last opened in June
    # or July, still holding a lineup from the old combined week 1. Listing
    # those would put the same person on the board twice, which is a worse
    # board than one that is merely late.
    profiles = {u["name"].rsplit("/", 1)[-1]: u.get("fields", {})
                for u in fs_list(token, "users")}
    walk = list(profiles) + [u for u in sorted(in_group) if u not in profiles]

    rows = {}
    for uid in walk:
        fields = profiles.get(uid, {})

        points = lost = picks_made = 0
        has_lineup = False
        # BEFORE ANYTHING IS SCORED there are no slates to walk, and
        # falling back to group membership here was the original bug in
        # miniature: it excluded four people who had lineups with real
        # picks in them. So probe the weeks people can currently have
        # picks in — the preseason and week 1 — and score the ones that
        # have a slate.
        probe = dict(slates) if slates else {0: None, 1: None}
        for week, games in probe.items():
            if (uid, week) not in lineups:
                doc = fs_get(token, f"users/{uid}/lineups/{season}_{week}")
                # THE DOCUMENT EXISTING IS THE SIGNAL, not what is in it.
                # An empty lineup means somebody opened the screen and
                # started — and after the Week 1 wipe on Aug 20 it also
                # means somebody whose picks this project deleted. Judging
                # presence by picks would have quietly dropped both.
                if doc is not None:
                    has_lineup = True
                slots = (doc or {}).get("fields", {}).get(
                    "slots", {}).get("mapValue", {}).get("fields", {})
                lineups[(uid, week)] = {
                    name: {
                        "gameId": v.get("mapValue", {}).get("fields", {})
                                   .get("gameId", {}).get("stringValue"),
                        "team": v.get("mapValue", {}).get("fields", {})
                                 .get("team", {}).get("stringValue"),
                    }
                    for name, v in slots.items()
                }
            picks = lineups[(uid, week)]
            if picks:
                has_lineup = True
            if games is None:
                continue  # no slate for this week yet — presence only
            points += weekly_points(picks, games)
            lost += weekly_lost(picks, games)
            picks_made += len(picks)

        if not has_lineup and uid not in in_group:
            continue

        rows[uid] = {
            "points": points,
            # See scoring.weekly_lost. Without this the board charges a
            # full 28 for a week still being played, which is how Oakley
            # read +16 here and +21 on Game Day on Sep 5 2026.
            "pointsLost": lost,
            "picksMade": picks_made,
            "name": display_name_from(fields),
        }

    body = {"fields": {
        "json": {"stringValue": json.dumps(rows)},
        "season": {"integerValue": str(season)},
        "throughWeek": {"integerValue": str(through_week)},
        "updatedAt": {"timestampValue": dt.datetime.now(dt.timezone.utc)
                      .isoformat().replace("+00:00", "Z")},
    }}
    req = urllib.request.Request(
        f"{FS}/{PARENT}/cache/global_standings_{season}",
        data=json.dumps(body).encode(), method="PATCH",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    _send_write(req)
    print(f"wrote global standings for {len(rows)} player(s)")

    # Trophies ride on the walk that just read every lineup. Last, and
    # wrapped: a trophy is decoration, the board is not.
    try:
        award_trophies(token, season, through_week, slates, lineups,
                       profiles, list(rows))
    except Exception as e:
        print(f"  trophies skipped: {e}")


def _stored_trophies(fields):
    return [v.get("stringValue")
            for v in fields.get("trophies", {}).get("arrayValue", {})
            .get("values", [])
            if v.get("stringValue")]


def award_trophies(token, season, through_week, slates, lineups, profiles,
                   players):
    """Writes `users/{uid}.trophies` for everybody playing, when it changed.

    **THE SERVER AWARDS TROPHIES FROM BUILD 55 (Sep 18 2026).** Before, the
    phone worked them out and wrote them onto its own profile — so a
    groupmate only saw your trophy once you happened to open your trophy
    case, and a modified app could claim anything. The rules in
    firestore.rules now refuse a phone writing `trophies`; this is the only
    writer. The phone still draws its OWN case from the same rules
    (trophies.dart), and test_trophy_parity.py keeps the two agreeing.

    [slates] and [lineups] are what the standings walk already read, so
    this costs NO extra reads — one write for anybody whose case actually
    changed, and nobody else is written to. (The preseason is not in them,
    and is not a trophy week either: see countsTowardSeason.)

    Also where a PERFECT WEEK is noticed, because this is the one place that
    sees everybody's finished picks at once — see announce_perfect_weeks.
    """
    from trophies import (earned_trophies, perfect_weeks, scored_picks_for,
                          unfinished_weeks, weeks_in_season)

    if not slates:
        return

    weeks_in = weeks_in_season(through_week, slates.get(through_week))
    written = 0
    perfect_now = {}  # uid -> covered count, for this week's clean sheets

    for uid in players:
        mine = {}
        for week in slates:
            if lineups.get((uid, week)):
                mine[week] = lineups[(uid, week)]

        picks = []
        for week, week_picks in mine.items():
            picks += scored_picks_for(week, week_picks, slates[week])
        unfinished = unfinished_weeks(mine, slates)

        earned = earned_trophies(picks, weeks_in, unfinished)
        if through_week in perfect_weeks(picks, unfinished):
            perfect_now[uid] = sum(1 for p in picks
                                   if p["week"] == through_week)

        # A profile document is the person's; one that does not exist yet
        # is left for the app to create, rather than conjured into being
        # holding nothing but a trophy list.
        fields = profiles.get(uid)
        if fields is None or _stored_trophies(fields) == earned:
            continue
        _fs_patch(token, f"users/{uid}", {
            "trophies": {"arrayValue": {
                "values": [{"stringValue": t} for t in earned]}},
        }, mask=["trophies"])
        written += 1

    if written:
        print(f"  trophies updated for {written} player(s)")

    if perfect_now:
        try:
            n = announce_perfect_weeks(token, PROJECT, season, through_week,
                                       perfect_now, profiles)
            if n:
                print(f"  told groupmates about {n} perfect week(s)")
        except Exception as e:
            print(f"  perfect week notifications skipped: {e}")


def week_label(week):
    """Mirrors weekLabel in season_weeks.dart."""
    return {0: "the Preseason", 1: "Opening Week"}.get(week, f"Week {week}")


def perfect_week_body(name, covered, week):
    return f"{name} covered all {covered} picks in {week_label(week)}."


def perfect_week_recipients(uid, groups):
    """Everybody who shares a group with [uid], once each, never [uid].

    [groups] is the `groups` listing. Somebody in two groups with you is
    told once — a perfect week is one event, however many boards it is on.
    """
    mates = set()
    for group in groups:
        members = [
            v.get("stringValue")
            for v in group.get("fields", {}).get("memberUids", {})
            .get("arrayValue", {}).get("values", [])
        ]
        if uid in members:
            mates.update(m for m in members if m)
    mates.discard(uid)
    return sorted(mates)


def announce_perfect_weeks(token, project, season, week, perfect_now,
                           profiles):
    """"Logan covered all 7 picks in Week 3." — to his groupmates, once.

    Logan, Sep 17 2026, on the perfect week: it is semi-rare, so it should
    feel significant. The person who did it gets the celebration in the app;
    this is the other half — the people who would want to know.

    **Only the week in play, never an old one.** [perfect_now] holds only
    clean sheets from [week], and only once every pick in them is final (a
    perfect week has to be over for the person — see trophies.py). So the
    first run after this ships cannot dig up a perfect week from a fortnight
    ago and announce it as news.

    De-duped on the person and the week, not on each recipient: one event,
    one announcement, however many times the loop sees it.
    """
    import notify

    groups = fs_list(token, "groups")
    sent = 0
    for uid, covered in perfect_now.items():
        key = notify.dedupe_key("perfect_week", uid, f"{season}_{week}")
        if notify.already_sent(lambda p: fs_get(token, p), key):
            continue
        name = display_name_from(profiles.get(uid, {}))
        body = perfect_week_body(name, covered, week)
        for mate in perfect_week_recipients(uid, groups):
            for dev, _ in notify.devices_for(
                    lambda p: fs_list(token, p), mate):
                notify.send_to_token(token, project, dev, "Perfect week 🏆",
                                     body, route="/leaderboard")
        notify.record_sent(
            lambda p, f: _fs_patch(token, p, f), key, "perfect_week", uid)
        sent += 1
    return sent


def write_nfl_cache(token, include_next=False):
    """This NFL week, for Fumbling — see nfl.py. Never raises.

    [include_next] also caches NEXT week, so the board can list upcoming
    games under their dates once this week's are under way. Logan, Oct 4
    2026: "I also would like upcoming NFL games so we could have a todays
    games label, tomorrows games label (if applicable), and then upcoming
    with dates". Only the scheduled job asks — the every-minute NFL shift
    has no use for a week nobody is playing.

    Returns the games it wrote, or None when it wrote nothing — nfl_live.py
    reads them to decide how soon to look again.

    Before everything else in main(), and outside the freshness bail-out:
    it is one free request to ESPN, NFL games fall on days the college
    cache considers quiet, and a failure here must cost the college scores
    nothing.
    """
    import nfl

    try:
        data = nfl.fetch()
        season, stype, week = nfl.week_of(data)
        if not (season and stype and week):
            return None
        doc_id = f"nfl_{season}_{stype}_{week}"
        prior_doc = fs_get(token, f"cache/{doc_id}") or {}
        prior_raw = prior_doc.get("fields", {}).get("gamesJson", {}) \
                             .get("stringValue")
        games = nfl.parse(data, json.loads(prior_raw) if prior_raw else None)
        now = (dt.datetime.now(dt.timezone.utc)
               .isoformat().replace("+00:00", "Z"))
        current = {
            "season": {"integerValue": str(season)},
            "seasonType": {"integerValue": str(stype)},
            "week": {"integerValue": str(week)},
            "updatedAt": {"timestampValue": now},
        }
        writes = [(f"cache/{doc_id}", {
            "gamesJson": {"stringValue": json.dumps(games)},
            "updatedAt": {"timestampValue": now},
        })]
        nxt = nfl.next_week(stype, week) if include_next else None
        if nxt:
            try:
                ndata = nfl.fetch(week=nxt[1], season_type=nxt[0])
                ngames = nfl.parse(ndata)
                if ngames:
                    writes.append((f"cache/nfl_{season}_{nxt[0]}_{nxt[1]}", {
                        "gamesJson": {"stringValue": json.dumps(ngames)},
                        "updatedAt": {"timestampValue": now},
                    }))
                    current["nextSeasonType"] = {"integerValue": str(nxt[0])}
                    current["nextWeek"] = {"integerValue": str(nxt[1])}
            except Exception as e:
                print(f"NFL next week skipped: {e}")
        elif not include_next:
            # The live shift writes nfl_current too; keep the next week the
            # scheduled job found rather than wiping it every minute.
            prior_cur = (fs_get(token, "cache/nfl_current") or {}).get("fields", {})
            for k in ("nextSeasonType", "nextWeek"):
                if k in prior_cur:
                    current[k] = prior_cur[k]
        writes.append(("cache/nfl_current", current))
        for path, fields in writes:
            req = urllib.request.Request(
                f"{FS}/{PARENT}/{path}",
                data=json.dumps({"fields": fields}).encode(), method="PATCH",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"})
            _send_write(req)
            remember_own_write(path, fields)
        print(f"cached NFL {season} type {stype} week {week}: "
              f"{len(games)} games")
        return games
    except Exception as e:
        print(f"NFL cache skipped: {e}")
        return None


def write_nba_cache(token, live=False):
    """NBA games for Fumbling — see nba.py. Never raises.

    One doc per US Eastern day, cache/nba_<YYYYMMDD>, for yesterday through
    six days on, and cache/nba_current naming the season and those days.
    [live] (the every-minute shift) refreshes only yesterday and today and
    leaves nba_current's list of days alone.

    Returns the games of the days it wrote, or None when it wrote nothing.
    """
    import nba

    try:
        now_utc = dt.datetime.now(dt.timezone.utc)
        days = nba.window(now_utc)
        if live:
            days = days[:2]
        stamp = now_utc.isoformat().replace("+00:00", "Z")
        season = None
        written = []
        for day in days:
            try:
                data = nba.fetch(day)
            except Exception as e:
                print(f"NBA {day} skipped: {e}")
                continue
            season = season or nba.season_of(data)
            prior_doc = fs_get(token, f"cache/nba_{day}") or {}
            prior_raw = prior_doc.get("fields", {}).get("gamesJson", {}) \
                                 .get("stringValue")
            games = nba.parse(data, json.loads(prior_raw) if prior_raw else None)
            if not games and not prior_raw:
                continue  # an empty night: nothing to write
            fields = {
                "gamesJson": {"stringValue": json.dumps(games)},
                "season": {"integerValue": str(season or 0)},
                "updatedAt": {"timestampValue": stamp},
            }
            req = urllib.request.Request(
                f"{FS}/{PARENT}/cache/nba_{day}",
                data=json.dumps({"fields": fields}).encode(), method="PATCH",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"})
            _send_write(req)
            remember_own_write(f"cache/nba_{day}", fields)
            written.extend(games)
        if not live and season:
            req = urllib.request.Request(
                f"{FS}/{PARENT}/cache/nba_current",
                data=json.dumps({"fields": {
                    "season": {"integerValue": str(season)},
                    "days": {"arrayValue": {"values": [
                        {"stringValue": d} for d in days]}},
                    "updatedAt": {"timestampValue": stamp},
                }}).encode(), method="PATCH",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"})
            _send_write(req)
        print(f"cached NBA {days[0]}–{days[-1]}: {len(written)} games")
        return written if season else None
    except Exception as e:
        print(f"NBA cache skipped: {e}")
        return None


# What this process last wrote for each league's day, (key, day) -> games,
# so the every-minute shift needn't read its own writes back (and can skip
# a day with nothing on — see daily.needs_refresh).
_daily_last = {}


def write_daily_cache(token, live=False):
    """The NHL, college basketball, soccer and MLB for Fumbling — see
    daily.py. Never raises; each league is its own failure.

    The same docs as the NBA's — cache/<key>_<YYYYMMDD> for yesterday
    through six days on, cache/<key>_current naming the season and days.
    [live] refreshes only yesterday and today, and only a day with a game
    on or within the hour (once it has been read this shift).

    Returns the games of the days it looked at, or None when every league
    failed.
    """
    import daily
    import nba

    now_utc = dt.datetime.now(dt.timezone.utc)
    stamp = now_utc.isoformat().replace("+00:00", "Z")
    out, any_ok = [], False
    for key in daily.LEAGUES:
        try:
            days = nba.window(now_utc)
            if live:
                days = days[:2]
            season = None
            written = 0
            for day in days:
                last = _daily_last.get((key, day))
                if live and last is not None and \
                        not daily.needs_refresh(last, now_utc):
                    out.extend(last)
                    continue
                try:
                    boards = daily.fetch_day(key, day)
                except Exception as e:
                    print(f"{key.upper()} {day} skipped: {e}")
                    continue
                season = season or daily.season_of(boards, day)
                if last is None:
                    prior_doc = fs_get(token, f"cache/{key}_{day}") or {}
                    prior_raw = prior_doc.get("fields", {}).get(
                        "gamesJson", {}).get("stringValue")
                    last = json.loads(prior_raw) if prior_raw else None
                games = daily.parse(key, boards, last)
                if not games and not last:
                    _daily_last[(key, day)] = []
                    continue  # an empty day: nothing to write
                req = urllib.request.Request(
                    f"{FS}/{PARENT}/cache/{key}_{day}",
                    data=json.dumps({"fields": {
                        "gamesJson": {"stringValue": json.dumps(games)},
                        "season": {"integerValue": str(season or 0)},
                        "updatedAt": {"timestampValue": stamp},
                    }}).encode(), method="PATCH",
                    headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json"})
                _send_write(req)
                _daily_last[(key, day)] = games
                written += len(games)
                out.extend(games)
            if not live and season:
                req = urllib.request.Request(
                    f"{FS}/{PARENT}/cache/{key}_current",
                    data=json.dumps({"fields": {
                        "season": {"integerValue": str(season)},
                        "days": {"arrayValue": {"values": [
                            {"stringValue": d} for d in days]}},
                        "updatedAt": {"timestampValue": stamp},
                    }}).encode(), method="PATCH",
                    headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json"})
                _send_write(req)
            if not live:
                print(f"cached {key.upper()} {days[0]}–{days[-1]}: "
                      f"{written} games")
            any_ok = True
        except Exception as e:
            print(f"{key.upper()} cache skipped: {e}")
    return out if any_ok else None


def clean_up_deleted_accounts(key, token):
    """Erase the Fumbling data of accounts deleted in the app — see
    account_cleanup.py. Never raises."""
    import account_cleanup

    def delete(path):
        req = urllib.request.Request(
            f"{FS}/{PARENT}/{path}", method="DELETE",
            headers={"Authorization": f"Bearer {token}"})
        try:
            _send_write(req)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        written(path)

    def commit(writes):
        _send_write(urllib.request.Request(
            f"{FS}/{PARENT}:commit", method="POST",
            data=json.dumps({"writes": writes}).encode(),
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"}))

    def query(coll, field, op, value):
        body = {"structuredQuery": {
            "from": [{"collectionId": coll}],
            "where": {"fieldFilter": {
                "field": {"fieldPath": field}, "op": op,
                "value": {"stringValue": value}}}}}
        req = urllib.request.Request(
            f"{FS}/{PARENT}:runQuery", data=json.dumps(body).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        rows = json.load(urllib.request.urlopen(req, timeout=20))
        READS["made"] += max(1, len(rows))
        return [r["document"] for r in rows if "document" in r]

    auth = {}

    def account_gone(uid):
        # The sign-in list needs the wider scope; asked for only when
        # there's a marker to check.
        if "token" not in auth:
            auth["token"] = access_token(
                key, "https://www.googleapis.com/auth/cloud-platform")
        req = urllib.request.Request(
            "https://identitytoolkit.googleapis.com/v1/projects/"
            f"{PROJECT}/accounts:lookup",
            data=json.dumps({"localId": [uid]}).encode(), method="POST",
            headers={"Authorization": f"Bearer {auth['token']}",
                     "Content-Type": "application/json"})
        found = json.load(urllib.request.urlopen(req, timeout=20))
        return not found.get("users")

    try:
        if not fs_list(token, "deletions"):
            return
        n = account_cleanup.run(lambda c: fs_list(token, c), query, delete,
                                commit, account_gone)
        if n:
            print(f"account cleanup: {n} deleted account(s) erased")
    except Exception as e:
        print(f"account cleanup skipped: {e}")


def update_fumbling_activities(token):
    """Fumbling's Live Activities for live slips — see fumble_live.py. Run
    every live tick (nfl_live.py). Never raises."""
    import fumble_live
    import live_activity

    p8 = os.environ.get("APNS_KEY_P8", "").replace("\\n", "\n").strip()
    if not p8:
        return 0
    try:
        rows = [r for r in fs_query_group(token, "live")
                if "/fumbling/" in r.get("name", "")]
        if not rows:
            return 0

        def push(device, state):
            sandbox = any(
                (r.get("fields", {}).get("sandbox") or {}).get("booleanValue")
                for r in rows
                if (r.get("fields", {}).get("token") or {}).get("stringValue")
                == device)
            if state is None:
                status, body = live_activity.send_update(
                    device, {}, p8, event="end", dismiss_after=0,
                    sandbox=sandbox, topic=fumble_live.TOPIC)
            else:
                status, body = live_activity.send_update(
                    device, state, p8, sandbox=sandbox,
                    topic=fumble_live.TOPIC)
            if status != 200:
                print(f"  fumbling activity push {status}: {body[:160]}")
            return not live_activity.is_dead_token(status, body)

        n = fumble_live.run(rows, lambda p: fs_get(token, p),
                            lambda p: fs_list(token, p),
                            lambda p: fs_delete(token, p), push,
                            time.time())
        if n:
            print(f"fumbling activities: {n} updated")
        return n
    except Exception as e:
        print(f"fumbling activities skipped: {e}")
        return 0


# How far back the alerts look. A slip can wait on next week's NFL game, so
# about two weeks; older ones are only ever futures, caught by the daily
# sweep. A card play is told within minutes, so two days covers a broken
# shift chain. Both exist because these collections only ever grow.
RECENT_SLIPS = dt.timedelta(days=16)
RECENT_PLAYS = dt.timedelta(days=2)
PLAYS_OVERLAP = dt.timedelta(minutes=15)
_plays_looked_at = None  # when this process last looked through card plays


def _since(age):
    """A cutoff [age] ago, in the app's ISO form. Those sort as strings."""
    return (dt.datetime.now(dt.timezone.utc) - age
            ).isoformat().replace("+00:00", "Z")


def _push_to_player(token, data=None):
    """How a Fumbling alert reaches one person. [data]: more for the app
    (the weekly recap's {"open": "recap"} opens its story)."""
    import notify

    def send(uid, title, body):
        # The Fumbling app when they have it, else Saturday Lineup's tab.
        for dev, _ in notify.fumbling_devices_for(
                lambda p: fs_list(token, p), uid):
            notify.send_to_token(token, PROJECT, dev, title, body,
                                 route="/fumbling", data=data)
    return send


_recaps_done = set()  # de-dupe keys this process has already settled


def send_weekly_recaps(token, now=None):
    """Sunday 9am where each player is: their week, in one push — see
    weekly_recap.py. Costs nothing outside Sunday morning-to-evening
    somewhere; then a list of players, each one's devices (for where they
    are), and for anyone due, the week's slips and ledger. Never raises."""
    import fumble_alerts as fa
    import notify
    import weekly_recap as wr

    now = now or dt.datetime.now(dt.timezone.utc)
    if not wr.could_be_due(now):
        return 0
    sent = 0
    try:
        uids = [d["name"].rsplit("/", 1)[-1] for d in fs_list(token, "fumbling")]
        due = {}
        for uid in uids:
            offset = wr.DEFAULT_OFFSET
            for dev in fs_list(token, f"users/{uid}/devices"):
                f = dev.get("fields", {})
                if f.get("app", {}).get("stringValue") == "fumbling" and \
                        "utcOffset" in f:
                    offset = int(f["utcOffset"].get("integerValue", offset))
            week = wr.week_due(now, offset)
            if week is None:
                continue
            key = notify.dedupe_key("recap", uid, wr.iso(week[0])[:10])
            if key in _recaps_done:
                continue
            if notify.already_sent(lambda p: fs_get(token, p), key):
                _recaps_done.add(key)
                continue
            due[uid] = (week, key)
        if not due:
            return 0

        cache = {}

        def game_of(leg):
            doc_id = fa.cache_doc_for(leg)
            if doc_id not in cache:
                fields = (fs_get(token, f"cache/{doc_id}") or {}).get(
                    "fields", {})
                cache[doc_id] = fa.games_in(doc_id, fields)
            if doc_id == "futures_results":
                return fa.future_game(leg, cache[doc_id]["__results__"])
            return cache[doc_id].get(leg["gameId"])

        def start_of(leg):
            return (game_of(leg) or {}).get("start")

        # Everyone's week, for the crew tables: slips placed up to ten days
        # before the week began can still count in it (slipDay).
        earliest = min(w[0] for w, _ in due.values())
        slips_of, ledger_of = {}, {}
        since = wr.iso(earliest - dt.timedelta(days=10))
        for uid in uids:
            slips_of[uid] = [fa.parse_slip(d) for d in fs_where(
                token, f"fumbling/{uid}", "slips", "createdAt",
                "GREATER_THAN_OR_EQUAL", {"stringValue": since})]
            ledger_of[uid] = [
                {k: fa._value(v) for k, v in d.get("fields", {}).items()}
                for d in fs_where(token, f"fumbling/{uid}", "ledger", "at",
                                  "GREATER_THAN_OR_EQUAL",
                                  {"stringValue": wr.iso(earliest)})]
        crews = []
        for d in fs_list(token, "crews"):
            f = {k: fa._value(v) for k, v in d.get("fields", {}).items()}
            members = f.get("members") or []
            names = f.get("names") or {}
            crews.append((f.get("name") or "your crew",
                          {m: names.get(m) or "Player" for m in members}))

        send = _push_to_player(token, data={"open": "recap"})
        for uid, ((frm, to), key) in due.items():
            def numbers(u):
                return wr.week_numbers(slips_of.get(u, []),
                                       ledger_of.get(u, []), frm, to,
                                       game_of, start_of)
            net, won, lost, settled = numbers(uid)
            _recaps_done.add(key)
            if settled == 0:
                # Nothing settled last week: nothing to recap. Marked, so
                # the next look doesn't read it all again.
                notify.record_sent(lambda p, f: _fs_patch(token, p, f), key,
                                   "recap", uid)
                continue
            crew = wr.pick_crew(uid, crews)
            table = None
            if crew:
                nets = {m: numbers(m)[0] for m in crew[1]}
                table = wr.crew_place(uid, crew, nets)
            title, body = wr.recap_text(net, won, lost, table)
            send(uid, title, body)
            sent += 1
            notify.record_sent(lambda p, f: _fs_patch(token, p, f), key,
                               "recap", uid)
        if sent:
            print(f"weekly recaps: {sent} sent")
    except Exception as e:
        print(f"weekly recaps skipped: {e}")
    return sent


def _sweep_due(token):
    """Whether today's look through every slip ever made is still to do."""
    doc = fs_get(token, "cache/fumble_sweep") or {}
    day = doc.get("fields", {}).get("day", {}).get("stringValue")
    return day != dt.datetime.now(dt.timezone.utc).date().isoformat()


_refereed_at = None  # when this process's referee last looked


def referee_slips(token, seen, whole, send):
    """Flag slips, card hands and ledgers that can't be real — see
    referee.py. [seen]: uid → the slip docs the alerts pass already read.
    Hands on the daily sweep; ledgers on Monday's. Never raises."""
    global _refereed_at
    import fumble_alerts
    import referee

    started = dt.datetime.now(dt.timezone.utc)
    since = (_refereed_at - dt.timedelta(minutes=10)
             if _refereed_at else None)
    starts = {}

    def start_of(leg):
        doc_id = fumble_alerts.cache_doc_for(leg)
        if doc_id == "futures_results":
            return None
        if doc_id not in starts:
            fields = (fs_get(token, f"cache/{doc_id}") or {}).get(
                "fields", {})
            raw = fields.get("gamesJson", {}).get("stringValue")
            starts[doc_id] = {str(g.get("id")): g.get("startDate")
                              for g in (json.loads(raw) if raw else [])}
        return referee._ts(starts[doc_id].get(leg["gameId"]))

    def create_flag(fid, fields):
        body = {"fields": {
            **{k: {"stringValue": str(v)} for k, v in fields.items()},
            "at": {"timestampValue": started.isoformat().replace(
                "+00:00", "Z")}}}
        req = urllib.request.Request(
            f"{FS}/{PARENT}/refereeFlags?documentId={fid}",
            data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        try:
            _send_write(req)
            return True
        except urllib.error.HTTPError as e:
            if e.code == 409:  # flagged before: no second push
                return False
            raise

    names = {}

    def name_of(uid):
        if uid not in names:
            doc = fs_get(token, f"fumbling/{uid}") or {}
            names[uid] = doc.get("fields", {}).get("name", {}).get(
                "stringValue") or "Someone"
        return names[uid]

    monday = started.weekday() == 0
    try:
        n = referee.run(
            list(seen), lambda uid: seen.get(uid, []), start_of,
            (lambda uid: (fs_get(token, f"chaos/{uid}") or {}).get("fields"))
            if whole else None,
            create_flag, send, since=since, name_of=name_of,
            ledger_of=(lambda uid: [
                (d["name"].rsplit("/", 1)[-1], d.get("fields", {}))
                for d in fs_list(token, f"fumbling/{uid}/ledger")])
            if whole and monday else None)
        _refereed_at = started
        if n:
            print(f"referee: {n} new flag(s)")
    except Exception as e:
        print(f"referee skipped: {e}")


def strip_profile_emails(token):
    """Take emails off public profiles (Nov 21 2026): users/{uid} is
    readable by anyone who knows the uid, and builds before Fumbling 21 /
    Saturday Lineup's next still write one there at sign-in. Firebase Auth
    keeps the real one. Reads only the profiles that have an email (an
    orderBy on it skips the rest). Never raises."""
    try:
        body = {"structuredQuery": {
            "from": [{"collectionId": "users"}],
            "orderBy": [{"field": {"fieldPath": "email"}}],
            "limit": 200}}
        req = urllib.request.Request(
            f"{FS}/{PARENT}:runQuery", data=json.dumps(body).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        rows = json.load(urllib.request.urlopen(req, timeout=20))
        READS["made"] += max(1, len(rows))
        docs = [r["document"] for r in rows if "document" in r]
        for d in docs:
            path = d["name"].split("/documents/", 1)[1]
            _send_write(urllib.request.Request(
                f"{FS}/{PARENT}/{path}?updateMask.fieldPaths=email",
                data=json.dumps({"fields": {}}).encode(), method="PATCH",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"}))
        if docs:
            print(f"profile emails: {len(docs)} taken off")
    except Exception as e:
        print(f"profile emails skipped: {e}")


def notify_slips(token):
    """Slips that cashed, fumbled or need a Pro alert — see fumble_alerts.py
    — and bets on someone's slip, which come from the same reads. Returns
    what the pass saw (fumble_alerts.run's [watch]), for nfl_live.py to
    decide when it is next worth doing. Never raises."""
    import chaos_alerts
    import fumble_alerts

    watch, seen = {}, {}
    send = _push_to_player(token)
    get = lambda p: fs_get(token, p)
    listed = lambda p: fs_list(token, p)
    patch = lambda p, f: _fs_patch(token, p, f)
    try:
        whole = _sweep_due(token)
        since = _since(RECENT_SLIPS)

        def slips_of(uid):
            if uid not in seen:
                seen[uid] = (
                    listed(f"fumbling/{uid}/slips") if whole else
                    fs_where(token, f"fumbling/{uid}", "slips", "createdAt",
                             "GREATER_THAN_OR_EQUAL", {"stringValue": since}))
            return seen[uid]

        n = fumble_alerts.run(get, listed, patch, send, slips_of=slips_of,
                              watch=watch)
        if n:
            print(f"fumble alerts: {n} sent")
        # The referee looks at the same slips — no reads of its own
        # beyond game starts for the newly written ones (referee.py).
        referee_slips(token, seen, whole, send)
        if whole:
            strip_profile_emails(token)
        c = chaos_alerts.run_props(get, listed, patch, send, slips_of)
        if c:
            print(f"slip bet alerts: {c} sent")
        if whole:
            _fs_patch(token, "cache/fumble_sweep", {"day": {
                "stringValue":
                    dt.datetime.now(dt.timezone.utc).date().isoformat()}})
    except Exception as e:
        print(f"fumble alerts skipped: {e}")
    return watch


def notify_cards(token):
    """Cards played on you, duel challenges, your shield and free card, and
    the Commissioner's Monday report — see chaos_alerts.py. Only plays newer
    than the last look are read, once this process has made one. Never
    raises."""
    import chaos_alerts

    global _plays_looked_at
    now = dt.datetime.now(dt.timezone.utc)
    looked = _plays_looked_at
    since = _since(now - looked + PLAYS_OVERLAP if looked else RECENT_PLAYS)
    week = _since(dt.timedelta(days=8))

    def plays_after(cutoff):
        return lambda cid: fs_where(
            token, f"crews/{cid}", "plays", "at", "GREATER_THAN_OR_EQUAL",
            {"stringValue": cutoff})

    try:
        c = chaos_alerts.run(
            lambda p: fs_get(token, p), lambda p: fs_list(token, p),
            lambda p, f: _fs_patch(token, p, f), _push_to_player(token),
            plays_of=plays_after(since), week_plays_of=plays_after(week),
            duels_of=lambda: fs_where(
                token, "", "duels", "status", "IN",
                {"arrayValue": {"values": [{"stringValue": "pending"},
                                           {"stringValue": "accepted"}]}}),
            props=False,
            # Crew invites still waiting for an answer (build 19).
            invites_of=lambda: fs_where(
                token, "", "crewInvites", "status", "EQUAL",
                {"stringValue": "pending"}),
            # Feedback since the last look (reports among it go to Logan).
            # One field, so no index; feedback is a few docs a week.
            reports_of=lambda: fs_where(
                token, "", "feedback", "createdAt", "GREATER_THAN_OR_EQUAL",
                {"timestampValue": since}),
            # Trash talk since the last look, like the plays; a slip's whole
            # thread only when its owner answers.
            talk_of=lambda cid: fs_where(
                token, f"crews/{cid}", "talk", "at", "GREATER_THAN_OR_EQUAL",
                {"stringValue": since}),
            thread_of=lambda cid, sid: fs_where(
                token, f"crews/{cid}", "talk", "slipId", "EQUAL",
                {"stringValue": sid or ""}))
        if c:
            print(f"chaos alerts: {c} sent")
        _plays_looked_at = now
        return c
    except Exception as e:
        print(f"chaos alerts skipped: {e}")
        return 0


def notify_fumble_slips(token):
    """Both passes, for a run that happens a few times a day."""
    notify_slips(token)
    notify_cards(token)


def write_futures_cache(token, season):
    """Fumbling's futures — see futures.py. Never raises.

    Refreshed at most every FUTURES_EVERY: futures prices move over days,
    not minutes, and the first build of a league fetches dozens of athlete
    names. Each league is its own document and its own failure.
    """
    import futures

    # Markets that just vanished from ESPN, i.e. were decided:
    # futures_settle.py finds who won them.
    gone = {}
    for league in ("ncaaf", "nfl", "nba"):
        try:
            doc = fs_get(token, f"cache/futures_{league}") or {}
            fields = doc.get("fields", {})
            stamp = fields.get("updatedAt", {}).get("timestampValue")
            if stamp:
                age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(
                    stamp.replace("Z", "+00:00"))
                if age < FUTURES_EVERY:
                    continue
            raw = fields.get("json", {}).get("stringValue")
            lseason = (nba_season(dt.datetime.now(dt.timezone.utc))
                       if league == "nba" else season)
            data = futures.fetch(league, lseason, json.loads(raw) if raw else None)
            if not data["markets"]:
                print(f"futures {league}: none listed — kept the last copy")
                continue
            for mid, name in futures_settle.dropped(
                    json.loads(raw) if raw else None, data).items():
                gone[f"{league}:{mid}"] = {"name": name, "season": lseason}
            now = (dt.datetime.now(dt.timezone.utc)
                   .isoformat().replace("+00:00", "Z"))
            req = urllib.request.Request(
                f"{FS}/{PARENT}/cache/futures_{league}",
                data=json.dumps({"fields": {
                    "json": {"stringValue": json.dumps(data)},
                    "updatedAt": {"timestampValue": now},
                }}).encode(), method="PATCH",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"})
            _send_write(req)
            print(f"cached futures {league}: {len(data['markets'])} markets")
        except Exception as e:
            print(f"futures {league} skipped: {e}")
    settle_futures(token, gone)


def settle_futures(token, gone, now=None, get=None):
    """Put [gone] on the waiting list and settle what can be — see
    futures_settle.py. Never raises. Reads cache/futures_results once,
    writes it only when something changed, and only its two fields.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        fields = (fs_get(token, "cache/futures_results") or {}).get(
            "fields", {})
        results = json.loads(fields.get("json", {}).get("stringValue") or "{}")
        pending = json.loads(
            fields.get("pending", {}).get("stringValue") or "{}")
        added = False
        stamp = now.isoformat().replace("+00:00", "Z")
        for key, p in gone.items():
            if key not in results and key not in pending:
                pending[key] = {**p, "since": stamp}
                added = True
                print(f"futures {key} ({p['name']}) decided — waiting to settle")
        if not pending and not added:
            return
        results, pending, changed = futures_settle.settle(
            results, pending, now, **({"get": get} if get else {}))
        if changed or added:
            _fs_patch(token, "cache/futures_results", {
                "json": {"stringValue": json.dumps(results)},
                "pending": {"stringValue": json.dumps(pending)},
            }, mask=["json", "pending"])
    except Exception as e:
        print(f"futures settle skipped: {e}")


FUTURES_EVERY = dt.timedelta(hours=6)


def nba_season(now):
    """ESPN names an NBA season by the year it ENDS — 2026-27 is 2027 — and
    it runs October to June, so from July on it is next year's."""
    return now.year + 1 if now.month >= 7 else now.year


def futures_season(now):
    """The season whose futures are on the board. Both leagues finish in
    the NEXT calendar year — the title game in January, the Super Bowl in
    February — so until March it is still last year's season."""
    return now.year if now.month >= 3 else now.year - 1


def main():
    key = json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])
    cfbd = os.environ["CFBD_API_KEY"]
    token = access_token(key)

    write_nfl_cache(token, include_next=True)
    write_nba_cache(token)
    write_daily_cache(token)  # NHL, college hoops, soccer, MLB
    notify_fumble_slips(token)
    clean_up_deleted_accounts(key, token)
    write_futures_cache(token, futures_season(dt.datetime.now(dt.timezone.utc)))

    # Bail out before spending a single CFBD call if the cache is already
    # fresh enough for what day it is. FORCE_REFRESH=1 overrides, so a
    # manual run from the Actions tab always does something.
    age, kickoff_in = read_state(token)

    # How close is football? Between seasons the weekday means nothing —
    # a Saturday in July is not a game day, and refreshing every 5 minutes
    # for games three weeks out is how the August quota disappeared.
    if kickoff_in is not None and kickoff_in > QUIET_IF_KICKOFF_BEYOND:
        max_age = QUIET_MAX_AGE
        why = f"next kickoff is {kickoff_in / 24:.1f} days away"
    else:
        weekday = dt.datetime.now(dt.timezone.utc).weekday()
        max_age = MAX_AGE_BY_WEEKDAY[weekday]
        why = "football is close"

    if (os.environ.get("FORCE_REFRESH") != "1"
            and age is not None and age < max_age):
        print(f"cache refreshed {age:.1f} min ago; threshold is "
              f"{max_age} min ({why}) — skipping, no CFBD calls")
        return

    # Claim the slot before spending ANYTHING. current_week hits /calendar,
    # so this has to come first or that one call escapes the throttle. If
    # anything below fails — quota, network — the next wake-up still waits a
    # full interval instead of hammering CFBD every five minutes.
    record_run(token)

    season = current_season()
    week = current_week(cfbd, season)

    # Boards before the remaining CFBD calls: revealing a pick needs no
    # CFBD data, so running out of quota must never stop picks revealing
    # at kickoff.
    # Boards for every week people can currently have picks in. While the
    # split is off that is both 0 and 1: builds with the split save
    # preseason picks under week 0, and a pick that never reveals at
    # kickoff is a real bug rather than a cosmetic one. Boards cost
    # Firestore writes and no CFBD calls.
    board_weeks = [week] if opening_week_split_on() else sorted({0, week})
    for board_week in board_weeks:
        try:
            boards, read = write_boards(token, season, board_week)
            print(f"wrote {boards} group board(s) for week {board_week} "
                  f"from {read} lineup(s)")
        except Exception as e:
            print(f"group boards for week {board_week} skipped: {e}")

    # ASK CFBD FOR ITS WEEK, NOT OURS. Weeks 0 and 1 are both cut out of
    # CFBD's week 1, so both are fetched with one pair of calls and split
    # afterwards — the split costs no extra quota.
    # Bowl season is CFBD's postseason week 1 — see scoring.BOWL_WEEK.
    cfbd_wk, season_type = cfbd_query_for(week, SPLIT_OPENING_WEEK)
    try:
        # BOTH filter names, then filter again on what came back. CFBD
        # renamed `division` to `classification` and ignored the old one
        # silently — see scoring.fbs_only for what that cost.
        games = as_bowl_week(fbs_only(cfbd_get(
            "/games", cfbd, year=season, week=cfbd_wk,
            seasonType=season_type, division="fbs", classification="fbs")))
        # Live scores live on /scoreboard, not /games — see
        # scoring.apply_scoreboard for what that cost on opening day.
        scoreboard_ok = True
        try:
            games = apply_scoreboard(
                games, cfbd_get("/scoreboard", cfbd, classification="fbs"))
        except Exception as e:
            scoreboard_ok = False
            print(f"  ⚠️  SCOREBOARD SKIPPED — live scores come from the "
                  f"previous cache this run: {e}")
        # ALWAYS, not just when the scoreboard failed. `/games` carries
        # nulls for anything in progress, so any row it did not improve
        # would otherwise regress whatever is already published — which is
        # how seventeen live games went blank at once on Sep 5 2026. See
        # scoring.carry_live_forward.
        games = carry_live_forward(games, cached_games(
            token, season,
            [0, 1] if (cfbd_wk == 1 and season_type == "regular")
            else [week]))
        if not scoreboard_ok:
            print("  live scores held at their last known values")
        lines = cfbd_get("/lines", cfbd, year=season, week=cfbd_wk,
                         seasonType=season_type)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise QuotaExhausted() from e
        raise

    # Tell the next run how close football is, so it can skip CFBD entirely
    # when the answer is "weeks away". Costs one Firestore write.
    try:
        record_next_kickoff(token, games)
    except Exception as e:
        print(f"  next-kickoff marker skipped: {e}")

    # BOTH SLATES GET WRITTEN WHILE CFBD IS ON WEEK 1, not just the
    # current one. Week 0 finishes on a Monday night and week 1 begins
    # hours later; if only the current week were written, week 0's final
    # scores would depend on the last run landing inside that gap. Two
    # Firestore writes are cheaper than that risk, and cost no CFBD calls.
    split = opening_week_split_on()
    if cfbd_wk == 1 and season_type == "regular":
        # Both slates either way. What differs is what week 1 CONTAINS:
        # split, it is Labor Day only; transitional, it stays the combined
        # slate every installed build is already reading.
        app_weeks = [0, 1]
    else:
        app_weeks = [week]
    for app_week in app_weeks:
        slice_games = (games_in_app_week(season, app_week, games)
                       if (split or app_week == 0) else games)
        body = {"fields": {
            "gamesJson": {"stringValue": json.dumps(slice_games)},
            "linesJson": {"stringValue": json.dumps(lines)},
            "season": {"integerValue": str(season)},
            "week": {"integerValue": str(app_week)},
            "updatedAt": {"timestampValue": dt.datetime.now(dt.timezone.utc)
                          .isoformat().replace("+00:00", "Z")},
        }}
        req = urllib.request.Request(
            f"{FS}/{PARENT}/cache/slate_{season}_{app_week}",
            data=json.dumps(body).encode(), method="PATCH",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        _send_write(req)
        if len(app_weeks) > 1:
            print(f"  slate_{season}_{app_week}: {len(slice_games)} games")

    # The calendar (which week is it) and the AP poll used to be called
    # straight from every phone, on every session, which quietly made CFBD
    # usage scale with the number of players — the thing this cache exists
    # to prevent. Neither is worth failing the run over.
    try:
        write_json_cache(token, f"calendar_{season}",
                         cfbd_get("/calendar", cfbd, year=season))
        print(f"cached calendar_{season}")
    except Exception as e:
        print(f"calendar cache skipped: {e}")

    try:
        # Bowl season shows the last poll before the bowls: CFBD's
        # postseason poll only arrives after the title game.
        polls = (cfbd_get("/rankings", cfbd, year=season,
                          seasonType="regular")
                 if week == BOWL_WEEK else
                 cfbd_get("/rankings", cfbd, year=season, week=cfbd_wk,
                          seasonType="regular"))
        if week == BOWL_WEEK and polls:
            polls = [max(polls, key=lambda r: int(r.get("week") or 0))]
        write_json_cache(token, f"rankings_{season}_{week}", polls)
        print(f"cached rankings_{season}_{week}")
    except Exception as e:
        print(f"rankings cache skipped: {e}")

    # Notifications before the expensive season totals, so a slow or
    # failing standings pass can't delay a "your game is final" by an hour.
    try:
        n = send_notifications(token, season, week,
                               build_slate(games, lines))
        if n:
            print(f"sent {n} notification(s)")
    except Exception as e:
        print(f"notifications skipped: {e}")

    # Season totals last: they read every member's lineup for every week
    # played, so they are the most expensive thing here and the least
    # urgent. Never let them sink a run that already refreshed the scores.
    try:
        groups, weeks = write_season_standings(token, season, week)
        print(f"wrote {groups} season standings doc(s) over {weeks} week(s)")
    except Exception as e:
        print(f"season standings skipped: {e}")

    print(f"cached {season} week {week}: {len(games)} games, {len(lines)} lines")
    dry_run_summary()


if __name__ == "__main__":
    try:
        main()
        # The free plan's 50,000 a day — see "Read memory" (Oct 12 2026).
        print(f"database reads this run: {READS['made']} "
              f"({READS['saved']} remembered)")
    except QuotaExhausted:
        # Exit 0 on purpose. Running out of monthly calls is expected and
        # self-correcting, and a red X every five minutes until the plan
        # resets would bury a real failure in noise. The app keeps serving
        # the cached slate meanwhile.
        print("CFBD monthly quota exhausted — leaving the existing cache in "
              "place. This clears when the plan resets; the app serves the "
              "cached slate until then.")
        sys.exit(0)
