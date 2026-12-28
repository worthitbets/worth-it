#!/usr/bin/env python3
"""Worth It? live server. Runs all day on Railway and answers one question for games being played:
is Kalshi's price right now better than what the sportsbooks think?

It only looks. It never places a bet. It needs ODDS_API_KEY set in Railway's Variables.
Optional: LIVE_SPORTS (default "NBA,NFL"), SITE (the website allowed to read it).
"""
import json, os, threading, time, urllib.error, urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from statistics import median
from pathlib import Path
import website as W

KEY = os.environ.get("ODDS_API_KEY", "").strip()
SITE = os.environ.get("SITE", "https://worthitbets.github.io")
SPORTS = [s for s in W.SPORTS if s[0] in [x.strip() for x in os.environ.get("LIVE_SPORTS", "NBA,NFL").split(",")]]
KALSHI_EVERY = 10       # seconds between Kalshi checks, which are free
QUICK, SLOW, SLOWEST = 40, 180, 600   # seconds between sportsbook checks: something happened, quiet game, saving credits
JUMP, HOT = 4.0, 240    # a Kalshi move this big (cents) means something happened, so check often for this many seconds
OTHER_USE = 200         # credits a day left alone for the main website
FRESH = 100             # seconds before live sportsbook odds are too old to use
SETTLE = 75             # seconds to wait after a score changes
GOOD, TOO_GOOD = 2.0, 8.0   # live needs a bigger edge than before a game

# Private storage on Railway (a Volume). Our own score history lives here, never in the public GitHub files.
DISK = Path(os.environ["RAILWAY_VOLUME_MOUNT_PATH"]) if os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") else None

lock = threading.Lock()
games = {}              # game id -> everything we know about it
calls = []              # every live Worth it call, for the scoreboard
state = dict(day="", budget=0.0, start=0.0, left=None, note="Starting up", events=0.0, odds={}, kalshi={}, lines={})
now = time.time


def ask(path):
    data, h = W.get(f"{W.ODDS}{path}", {"x-api-key": KEY})
    try: state["left"] = float(h.get("x-requests-remaining"))
    except (TypeError, ValueError): pass
    return data


def is_live(g): return g["start"] <= now() < g["start"] + 4.5 * 3600 and not g["over"]


def schedule():
    """Today's games. The schedule is free, so it uses no credits."""
    W.NOW = datetime.now(timezone.utc)
    for sport, okey, series in SPORTS:
        try: found = ask(f"{okey}/events?dateFormat=iso")
        except (OSError, ValueError) as e: print("schedule", sport, type(e).__name__); continue
        need = []
        for e in found:
            start = W.when(e["commence_time"]).timestamp()
            if not now() - 4.5 * 3600 < start < now() + 12 * 3600: continue
            g = games.setdefault(e["id"], dict(id=e["id"], sport=sport, okey=okey, home=e["home_team"], away=e["away_team"], tick={},
                over=False, score={}, scored=0.0, odds=0.0, fair=None, hist=[], ask={}, bid={}, khist=[], good={}, last={}, seen=now(), hot=0.0, moved=0.0, gap=SLOW))
            g["start"] = start
            if not g["tick"]: need.append((g, e))
        if need:
            try: events = W.kalshi_games(series)
            except (OSError, ValueError): continue
            for g, e in need:
                k = W.match(e, events)
                if k: g["tick"] = {team: m["ticker"] for team, m in k.items()}
    for i in [i for i, g in games.items() if g["start"] < now() - 8 * 3600]: del games[i]


def save_scores():
    """Once a day, add the last few days of final scores to our own history. Costs 2 credits a sport."""
    if not DISK or (state["left"] or 0) < 1000: return
    f = DISK / "scores.json"
    try: book = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError: book = dict(saved=0, games={})
    state["scores"] = len(book["games"])
    if now() - book["saved"] < 20 * 3600: return
    for sport, okey, _ in W.SPORTS:
        for e in ask(f"{okey}/scores?daysFrom=3&dateFormat=iso"):
            if e.get("completed") and len(e.get("scores") or []) == 2:
                book["games"][e["id"]] = [sport, e["commence_time"], e["home_team"], e["away_team"], {x["name"]: x["score"] for x in e["scores"]}]
    book["saved"] = now()
    new = f.with_suffix(".new"); new.write_text(json.dumps(book), encoding="utf-8"); new.replace(f)
    state["scores"] = len(book["games"])


def pace():
    """Seconds between checks if today's credits were spread evenly over the games left today. None means stop for now."""
    left = state["left"]
    if left is None: return QUICK
    if left < 1000: return None
    d = datetime.now(timezone.utc) - timedelta(hours=11)        # a new day starts at about 5 AM Central
    if state["day"] != str(d.date()) or left > state["start"]:
        days = max(7, ((d.replace(day=28) + timedelta(days=5)).replace(day=1) - d).days + 1)
        state.update(day=str(d.date()), start=left, budget=left / days)
    today = state["budget"] - (state["start"] - left) - OTHER_USE * max(0, 1 - d.hour / 19)
    if today <= 0: return SLOWEST
    minutes = {}
    for g in games.values():
        a, b = max(now(), g["start"]), g["start"] + 2.75 * 3600
        if b > a and not g["over"]:
            lo, hi = minutes.get(g["okey"], (a, b)); minutes[g["okey"]] = (min(lo, a), max(hi, b))
    return 60 * 1.5 * sum(b - a for a, b in minutes.values()) / 60 / today


def wait_for(okey, even):
    """How long to wait between sportsbook checks for one sport."""
    mine = [g for g in games.values() if g["okey"] == okey and is_live(g)]
    hot = any(g["hot"] > now() for g in mine)
    gap = min(SLOWEST, max(QUICK, even / 2) if hot else max(SLOW, even * 3))
    for g in mine: g["gap"] = gap
    return gap


def fair_now(event):
    """Each team's chance right now, from sportsbooks that updated in the last couple of minutes."""
    home, away, got, newest = event["home_team"], event["away_team"], [], 0.0
    for b in event.get("bookmakers", []):
        if b["key"] in W.NOT_BOOKS or "_ex" in b["key"]: continue
        for m in b.get("markets", []):
            if m["key"] != "h2h" or len(m["outcomes"]) != 2: continue
            t = W.when(m.get("last_update") or b["last_update"]).timestamp()
            d = {o["name"]: float(o["price"]) for o in m["outcomes"]}
            if now() - t > FRESH or home not in d or away not in d or min(d.values()) <= 1: continue
            q = 1 / d[home] / (1 / d[home] + 1 / d[away])
            got.append((W.true_odds(d[home], d[away]), q)); newest = max(newest, t)
    if len(got) < W.MIN_BOOKS: return None
    est = (median(p[0] for p in got), median(p[1] for p in got))
    return {home: 100 * min(est), away: 100 * (1 - max(est))}, newest


def check_odds(okey, with_scores):
    for e in ask(f"{okey}/odds?regions=us&markets=h2h&oddsFormat=decimal"):
        g = games.get(e["id"])
        if not g or not is_live(g): continue
        f = fair_now(e); g["seen"] = now()
        if not f: continue
        with lock:
            g["hist"] = [x for x in g["hist"] if x[0] > now() - 900] + [(now(), f[0])]
            g["fair"], g["odds"] = f
    if with_scores:
        for e in ask(f"{okey}/scores"):
            g = games.get(e["id"])
            if not g: continue
            new = {s["name"]: s["score"] for s in e.get("scores") or []}
            with lock:
                if new and g["score"] and new != g["score"]: g["scored"] = now()
                g["score"] = new or g["score"]
                if e.get("completed"): g["over"] = True


def check_kalshi():
    live = [g for g in games.values() if is_live(g) and g["tick"]]
    ticks = [t for g in live for t in g["tick"].values()]
    found = {}
    for i in range(0, len(ticks), 40):
        d, _ = W.get(f"{W.KALSHI}/markets?" + urllib.parse.urlencode(dict(tickers=",".join(ticks[i:i + 40]), limit=100)))
        for m in d.get("markets", []): found[m["ticker"]] = m
    with lock:
        for g in live:
            g["ask"], g["bid"] = {}, {}
            for team, t in g["tick"].items():
                m = found.get(t)
                if not m: continue
                if m.get("status") != "active":
                    if m.get("result") or m.get("status") in ("finalized", "settled", "determined", "closed"): g["over"] = True
                    continue
                a, b = 100 * float(m.get("yes_ask_dollars") or 0), 100 * float(m.get("yes_bid_dollars") or 0)
                if 1 <= a <= 99: g["ask"][team] = a
                if a and b: g["bid"][team] = b
            if len(g["ask"]) == 2:
                quick, since = at(g["khist"], now() - 45), at(g["khist"], g["hist"][-1][0]) if g["hist"] else None
                if quick and moved(g["ask"], quick) >= JUMP: g["moved"] = now(); g["hot"] = now() + HOT
                if since and moved(g["ask"], since) >= JUMP: g["hot"] = max(g["hot"], now() + QUICK + 20)
                g["khist"] = [x for x in g["khist"] if x[0] > now() - 900] + [(now(), dict(g["ask"]))]


def at(hist, t):
    """The newest reading that was already there at time t."""
    old = [v for s, v in hist if s <= t]
    return old[-1] if old else None


def moved(a, b): return max((abs(a[x] - b[x]) for x in a if x in b), default=0.0)


def judge(g):
    """What to show for one game: a verdict per team and one line about what just happened."""
    t, age = now(), now() - g["odds"]
    then = at(g["khist"], g["hist"][-1][0]) if g["hist"] else None
    jump = moved(g["ask"], then) if then else 0.0
    # in a quiet game, odds from a few minutes ago still count as long as Kalshi hasn't moved either
    fresh = bool(g["fair"]) and (age <= FRESH + 30 or (jump < 2 and age <= min(g["gap"], 330) + 90))
    swing = 0.0
    if len(g["hist"]) > 1: swing = max(abs(g["hist"][-1][1][x] - g["hist"][-2][1][x]) for x in g["fair"])
    hold = t - g["scored"] < SETTLE or t - g["moved"] < SETTLE or jump >= 5 or swing >= 6
    teams, news = [], ""
    for team in (g["away"], g["home"]):
        p, w, k = g["ask"].get(team), g["fair"].get(team) if fresh else None, "none"
        if p is not None and w is not None:
            edge = w - p - W.fee(p)
            if hold: k = "wait"
            elif not 5 <= p <= 95: k = "none"
            elif edge >= TOO_GOOD: k = "check"
            elif edge >= GOOD: k = "good"
            else: k = "fair" if edge >= -3 and edge >= -0.10 * (p + W.fee(p)) else "bad"
            # a deal has to still be there on the next sportsbook check before we call it
            if k == "good":
                first = g["good"].setdefault(team, g["odds"])
                if first == g["odds"] or age > FRESH + 30: k = "wait"; g["hot"] = max(g["hot"], t + QUICK + 20)
                elif age > 80: g["hot"] = max(g["hot"], t + 20)      # get fresh odds before these go stale
            elif k != "wait": g["good"].pop(team, None)
            before, was = at(g["khist"], t - 240), at(g["hist"], t - 240)
            if k == "good" and before and was:
                dk, df = p - before[team], w - was[team]
                if dk <= -5 and dk < df - 3:
                    news = f"Overreaction? {team} dropped {-dk:.0f}¢ on Kalshi, but only {max(0, -df):.0f}¢ at the sportsbooks."
            if k == "good" and t - g["last"].get(team, 0) > 1800:
                g["last"][team] = t
                calls.append(dict(id=f"{g['tick'][team]}-{int(t)}", ticker=g["tick"][team], team=team, price=round(p, 2), worth=round(w, 2), t=int(t)))
                del calls[:-500]
        teams.append(dict(n=team, p=None if p is None else round(p, 1), w=None if w is None else round(w, 1), s=g["score"].get(team), k=k))
    if hold and fresh and not news: news = "Wait. Something just happened and prices are still moving."
    return dict(id=g["id"], sport=g["sport"], teams=teams, news=news, odds=int(g["odds"] * 1000) if g["odds"] else 0)


def snapshot():
    with lock:
        out = [judge(g) for g in sorted(games.values(), key=lambda g: g["start"]) if is_live(g)]
        state["json"] = json.dumps(dict(t=int(now() * 1000), games=out)).encode()
        state["calls"] = json.dumps(calls).encode()


def worker():
    last = dict(events=0.0, kalshi=0.0); turn = {}
    while True:
        try:
            if now() - last["events"] > 300:
                last["events"] = now(); schedule()
                try: save_scores()
                except (OSError, ValueError, KeyError) as e: print("Couldn't save scores:", type(e).__name__)
            live = sorted({g["okey"] for g in games.values() if is_live(g)})
            even = pace()
            state["note"] = "No games on right now" if not live else "Out of credits for now, live is paused" if even is None else "Watching: " + ", ".join(f"{next(s[0] for s in SPORTS if s[1] == k)} every {wait_for(k, even):.0f} seconds" for k in live)
            for okey in live if even is not None else []:
                if now() - state["odds"].get(okey, 0) >= wait_for(okey, even):
                    state["odds"][okey] = now(); turn[okey] = turn.get(okey, -1) + 1
                    check_odds(okey, turn[okey] % 2 == 0)
            if live and now() - last["kalshi"] >= KALSHI_EVERY: last["kalshi"] = now(); check_kalshi()
            snapshot(); state["ok"] = now()
        except urllib.error.HTTPError as e:
            print("A website answered with error", e.code); time.sleep(20)
        except Exception as e:
            print("Problem:", type(e).__name__, str(e).replace(KEY, "***") if KEY else ""); time.sleep(10)
        time.sleep(2)


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/live.json": body = state.get("json") or b'{"t":0,"games":[]}'
        elif path == "/calls.json": body = state.get("calls") or b"[]"
        elif path in ("/", "/health"):
            body = json.dumps(dict(working=now() - state.get("ok", 0) < 120, status=state["note"], key_set=bool(KEY), credits_left=state["left"], used_today=state["start"] - (state["left"] or 0) if state["start"] else 0,
                private_storage=bool(DISK), scores_saved=state.get("scores", 0), games_today=len(games), live=sum(map(is_live, games.values())), matched=sum(bool(g["tick"]) for g in games.values()))).encode()
        else: self.send_error(404); return
        self.send_response(200)
        for k, v in {"Content-Type": "application/json; charset=utf-8", "Content-Length": str(len(body)), "Cache-Control": "no-store",
                     "Access-Control-Allow-Origin": SITE, "X-Content-Type-Options": "nosniff"}.items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *a): pass


if __name__ == "__main__":
    if KEY: threading.Thread(target=worker, daemon=True).start()
    else: state["note"] = "Add ODDS_API_KEY in Railway's Variables tab"
    port = int(os.environ.get("PORT", 8080))
    print("Live server running on port", port)
    ThreadingHTTPServer(("0.0.0.0", port), Page).serve_forever()
