#!/usr/bin/env python3
"""Worth It? member site. Runs all day on Railway. It shows a public front page, lets people sign in
with Whop, and only shows the picks to people with a paid membership.

It only looks at prices. It never places a bet.

Railway Variables:
  ODDS_API_KEY      from The Odds API
  WHOP_APP_ID       starts with app_   (Whop, Developer, your app)
  WHOP_API_KEY      an account API key  (Whop, Developer, Account API keys)
  WHOP_PRODUCT_ID   starts with prod_
  WHOP_LINK         your Whop checkout link
  WHOP_PLAN_ID      starts with plan_ (optional, lets people pay right on this site)
  WHOP_ALERT_KEY    the APP's own API key, only for sending phone alerts
  WHOP_EXPERIENCE_ID  starts with exp_ (the app once it is added to the product)
  ALERTS            set to on when members should get alerts. Until then only the owner can send a test
  OPEN              set to yes when people can buy
  GOLD_TAB          set to on when members should see the Gold tab. Until then only the owner does
Optional: WHOP_CLIENT_SECRET, LIVE_SPORTS (default "NBA,NFL")
"""
import base64, hashlib, hmac, html, json, os, re, secrets, shutil, threading, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from statistics import median
from pathlib import Path

# Private storage on Railway (a Volume). Picks, results and scores live here, never in the public GitHub files.
DISK = Path(os.environ["RAILWAY_VOLUME_MOUNT_PATH"]) if os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") else None
os.environ["GOODPRICE_HOME"] = str((DISK or Path("/tmp/worthit")) / "site")
os.environ["TZ"] = "CST6CDT,M3.2.0,M11.1.0"      # Central time
if hasattr(time, "tzset"): time.tzset()
import website as W

KEY = os.environ.get("ODDS_API_KEY", "").strip()
BASE = "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"] if os.environ.get("RAILWAY_PUBLIC_DOMAIN") else os.environ.get("BASE", "http://localhost:8080")
SITES = {BASE, "https://worthitbets.com", "https://worth-it-production-b8fb334f.up.railway.app"}   # every address people can use. Each one also has to be a redirect in the Whop app
env = lambda k: os.environ.get(k, "").strip()
WHOP = env("WHOP_API") or "https://api.whop.com"
APP, WKEY, PRODUCT, SECRET = env("WHOP_APP_ID"), env("WHOP_API_KEY"), env("WHOP_PRODUCT_ID"), env("WHOP_CLIENT_SECRET")
LINK = env("WHOP_LINK") if env("WHOP_LINK").startswith("https://") else ""
PLAN = env("WHOP_PLAN_ID") if re.fullmatch(r"plan_[A-Za-z0-9]+", env("WHOP_PLAN_ID")) else ""
BUY = "/join" if PLAN else html.escape(LINK)
AKEY, EXP = env("WHOP_ALERT_KEY"), env("WHOP_EXPERIENCE_ID") if re.fullmatch(r"exp_[A-Za-z0-9]+", env("WHOP_EXPERIENCE_ID")) else ""
ALERTS = env("ALERTS").lower() in ("on", "yes") and bool(AKEY and EXP)
PER_DAY, FROM, UNTIL = 5, 9, 22         # most alerts in a day, and the Central hours they can go out
GOLD_TAB = env("GOLD_TAB").lower() in ("on", "yes")
OPEN = env("OPEN").lower() == "yes" and bool(LINK and APP and WKEY and PRODUCT)
SPORTS = [s for s in W.SPORTS if s[0] in [x.strip() for x in os.environ.get("LIVE_SPORTS", "NBA,NFL").split(",")]]
KALSHI_EVERY = 10       # seconds between Kalshi checks, which are free
QUICK, SLOW, SLOWEST = 40, 180, 600   # seconds between sportsbook checks: something happened, quiet game, saving credits
JUMP, HOT = 4.0, 240    # a Kalshi move this big (cents) means something happened, so check often for this many seconds
OTHER_USE = 200         # credits a day left alone for the main website
FRESH = 100             # seconds before live sportsbook odds are too old to use
SETTLE = 75             # seconds to wait after a score changes
RUN = 6                 # basketball: points the lead has to change between checks to count as something big
GOOD, TOO_GOOD = 2.0, 8.0   # live needs a bigger edge than before a game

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


def big_score(okey, old, new):
    """Did the score change enough to wait? Any score in football. In basketball only a run,
    because someone scores every few seconds. Price jumps still make either one wait."""
    if new == old: return False
    if "basketball" not in okey: return True
    try:
        a, b = sorted(new)
        return abs((int(new[a]) - int(new[b])) - (int(old[a]) - int(old[b]))) >= RUN
    except (KeyError, ValueError, TypeError): return True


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
                if new and g["score"] and big_score(okey, g["score"], new): g["scored"] = now()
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



# ---------- the hourly price check that used to run on GitHub
def seed():
    """First run: bring over the picks and results we already had, so the record doesn't start over."""
    W.HOME.mkdir(parents=True, exist_ok=True)
    old = Path(__file__).resolve().parent / "site"
    for f in ("picks.csv", "parlays.json", "results.json", "live_calls.json"):
        if (old / f).exists() and not (W.HOME / f).exists(): shutil.copy(old / f, W.HOME / f)


def hourly():
    seed()
    W.live_url = lambda: BASE
    W.signup_html = lambda: ""
    W.LOCAL_CALLS = lambda: [dict(c) for c in list(calls)]
    mark, code = W.HOME.parent / "page_version", hashlib.sha256(Path(W.__file__).read_bytes()).hexdigest()
    try: fresh = mark.read_text() == code   # a new website.py redraws the members' page right away
    except OSError: fresh = False
    wait = 0
    while True:
        time.sleep(wait)
        wait = 60
        age = now() - W.REPORT.stat().st_mtime if W.REPORT.exists() else 1e9
        if fresh and (age < 3600 or 1 <= datetime.now().hour < 8 and W.REPORT.exists()): continue
        try:
            W.NOW = datetime.now(timezone.utc); W.main(); state["checked"] = now(); state["trouble"] = ""; alert_new()
            if not fresh: mark.write_text(code); fresh = True
        except SystemExit as e: state["trouble"] = " ".join(str(e).split())[:200]; wait = 600; print("Price check stopped:", state["trouble"])
        except Exception as e: state["trouble"] = type(e).__name__; wait = 600; print("Price check problem:", type(e).__name__)


# ---------- phone alerts, sent through Whop
def send_alert(title, text, users=None):
    """Queue one alert. Returns "" if Whop took it, or a short reason if it didn't."""
    if not (AKEY and EXP): return "The alert key or the exp_ code is missing in Railway."
    body = dict(experience_id=EXP, title=title, content=text)
    if users: body["user_ids"] = users
    try: return "" if whop("/api/v1/notifications", AKEY, body).get("success") else "Whop didn't say it went through."
    except urllib.error.HTTPError as e:
        try: why = json.loads(e.read(2000)).get("error", {}).get("message", "")
        except (ValueError, AttributeError): why = ""
        return f"Whop answered {e.code}. {why}".strip()[:300]
    except (OSError, ValueError, AttributeError) as e: return f"Couldn't reach Whop ({type(e).__name__})."


def alert_new():
    """After each price check, tell members about bets that just became Worth it. Never the same bet twice."""
    try:
        f = W.HOME.parent / "alerts.json"
        try: book = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError): book = dict(seen={}, day="", n=0)
        deals, here = json.loads((W.HOME / "deals.json").read_text(encoding="utf-8"))["deals"], datetime.now()
        if book["day"] != str(here.date()): book.update(day=str(here.date()), n=0)
        new = [d for d in deals if d["id"] not in book["seen"]]
        if new and ALERTS:
            if not FROM <= here.hour < UNTIL or book["n"] >= PER_DAY: new = []   # still there later? it goes out then
            else:
                first = f"{new[0]['n']} ({new[0]['g']}), about {new[0]['p']:.0f}¢ on Kalshi."
                more = f" Plus {len(new) - 1} more." if len(new) > 1 else ""
                why = send_alert("New Worth it bet" if len(new) == 1 else f"{len(new)} new Worth it bets", first + more + " Prices move, so check it before you do anything.")
                state["alert"] = why or "sent"
                if why: print("Alert not sent:", why); new = []
                else: book["n"] += 1
        for d in new: book["seen"][d["id"]] = int(now())
        book["seen"] = {k: t for k, t in book["seen"].items() if t > now() - 14 * 86400}
        tmp = f.with_suffix(".new"); tmp.write_text(json.dumps(book), encoding="utf-8"); tmp.replace(f)
    except (OSError, ValueError, KeyError, TypeError) as e: print("Alert problem:", type(e).__name__)


def owner(user):
    try: return bool(user) and whop(f"/api/v1/users/{urllib.parse.quote(user, safe='')}/access/{urllib.parse.quote(PRODUCT, safe='')}", WKEY).get("access_level") == "admin"
    except (OSError, ValueError, AttributeError): return False


def alert_page(said=""):
    tick = lambda ok: "Yes" if ok else "Not yet"
    return note("Phone alerts", f"{said}Alert key added: <b>{tick(AKEY)}</b><br>exp_ code added: <b>{tick(EXP)}</b><br>Turned on for members: <b>{tick(ALERTS)}</b>",
                '<form method="post" action="/alerts"><button class="go">Send a test to just me</button></form>' if AKEY and EXP else "")


# ---------- owner only: does guessing gold from past ups and downs work?
GOLD = dict(busy=False, note="", rows=None, at=0.0, tick={}, full=False)   # tick: when a market ended -> its name on Kalshi
NEED = 0.5175   # how often you have to be right to break even paying 50 cents plus Kalshi's fee


def gold_add(got, done=False):
    GOLD["rows"] = sorted({**dict(GOLD["rows"] or []), **got}.items())
    if done:   # saved, so a restart doesn't have to read it all again
        try:
            f = W.HOME.parent / "gold_results.json"; f.parent.mkdir(parents=True, exist_ok=True); tmp = f.with_suffix(".new")
            tmp.write_text(json.dumps([[t, up, GOLD["tick"].get(t, "")] for t, up in GOLD["rows"]])); tmp.replace(f)
        except OSError as e: print("Gold results not saved:", type(e).__name__)


def gold_fetch():
    """Every finished 15-minute gold market Kalshi will still give us, newest first. Shown as they come in: when it ended -> 1 for up or 0 for down."""
    got, cursor, had = {}, "", set()
    try:
        if GOLD["rows"] is None:
            try:
                old = json.loads((W.HOME.parent / "gold_results.json").read_text())
                GOLD["tick"].update({t: k for t, _, k in old}); gold_add({t: up for t, up, _ in old}); GOLD["full"] = True
            except (OSError, ValueError, TypeError): pass
        had = {t for t, _ in GOLD["rows"] or []} if GOLD["full"] else set()   # only trust it if we once read all the way back
        for page in range(60):
            q = dict(series_ticker="KXGOLD15M", status="settled", limit=1000)
            if cursor: q["cursor"] = cursor
            d, _ = W.get(f"{W.KALSHI}/markets?" + urllib.parse.urlencode(q))
            new = {}
            for m in d.get("markets", []):
                if m.get("result") in ("yes", "no") and m.get("close_time"):
                    t = int(W.when(m["close_time"]).timestamp()); new[t] = int(m["result"] == "yes"); GOLD["tick"][t] = m.get("ticker", "")
            got.update(new); gold_add(new)
            GOLD["note"] = f"{len(GOLD['rows']):,} results so far"
            cursor = d.get("cursor") or ""
            if not cursor or not d.get("markets") or new and sum(t in had for t in new) > 0.5 * len(new): break   # we already had the older ones
            time.sleep(0.2)
        GOLD.update(at=now(), note="" if GOLD["rows"] else "Kalshi didn't send back any finished gold markets."); gold_add({}, True); GOLD["full"] = bool(GOLD["rows"])
    except (OSError, ValueError, KeyError) as e: GOLD.update(note=f"Kalshi stopped answering ({type(e).__name__}{' ' + str(e.code) if hasattr(e, 'code') else ''}). Trying again in a minute.", at=now(), rows=GOLD["rows"] or None)
    finally: GOLD["busy"] = False


def streak(past):
    n = 1
    while n < len(past) and past[-n - 1] == past[-1]: n += 1
    return n


RULES = [("Always say up", lambda p: 1), ("Always say down", lambda p: 0), ("Same as last time", lambda p: p[-1]), ("Opposite of last time", lambda p: 1 - p[-1])]
for _n in (2, 3, 4): RULES += [(f"{_n} in a row, keeps going", lambda p, n=_n: p[-1] if streak(p) >= n else None), (f"{_n} in a row, flips", lambda p, n=_n: 1 - p[-1] if streak(p) >= n else None)]
RULES += [("Whatever won most of the last 5", lambda p: int(sum(p[-5:]) >= 3) if len(p) >= 5 else None)]


def gold_test(rows):
    """Try each rule on results it hasn't seen yet. A rule only counts if it beats the fee by more than luck can explain, in both halves."""
    out, half = [], rows[len(rows) // 2][0]
    for name, rule in RULES:
        right, tries, past, last = [0, 0], [0, 0], [], None
        for t, up in rows:
            if last is None or t - last > 960: past = []   # a gap in trading starts the streak over
            if past:
                say = rule(past)
                if say is not None: h = int(t >= half); tries[h] += 1; right[h] += say == up
            past = (past + [up])[-12:]; last = t
        n, k = sum(tries), sum(right)
        p = k / n if n else 0
        low = p - 2.8 * (0.25 / n) ** 0.5 if n else 0   # 2.8 because we tried 11 rules, and one will look good by luck
        good = low > NEED and all(b and a / b > NEED for a, b in zip(right, tries))
        out.append((name, n, p, 100 * (p - 0.5) - 1.75, good))
    return out


def gold_page():
    if (GOLD["rows"] is None or now() - GOLD["at"] > 86400) and not GOLD["busy"] and now() - GOLD["at"] > 60:
        GOLD.update(busy=True, note="Starting"); threading.Thread(target=gold_fetch, daemon=True).start()
    if GOLD["busy"] or not GOLD["rows"]: return note("Gold test", f"Getting past results from Kalshi. {html.escape(GOLD['note'])}", '<a class="go" href="/gold/test">Check again</a>')
    rows = GOLD["rows"]
    if len(rows) < 200: return note("Gold test", f"Only {len(rows)} past results came back. That's not enough to tell anything. {html.escape(GOLD['note'])}")
    res = gold_test(rows); day = lambda t: datetime.fromtimestamp(t).strftime("%b %d").replace(" 0", " ")
    ok = [x for x in res if x[4]]
    top = f"{len(ok)} of {len(res)} ideas beat the fee so far. Send Claude a screenshot." if ok else f"None of the {len(res)} ideas beat the fee."
    lines = "".join(f'<li><b>{n}</b>Right {100 * p:.1f}% of {c:,} tries. {"Made" if m > 0 else "Lost"} about {abs(m):.1f}¢ a bet.{" <b>Passed the test</b>" if g else ""}</li>' for n, c, p, m, g in res)
    return HEAD + f'''<header><div class="w"><div class="top"><a class="logo" href="/" style="text-decoration:none">Worth It?</a></div><h1>Gold test</h1><p><b>{top}</b></p><p>{len(rows):,} past 15-minute results, {day(rows[0][0])} to {day(rows[-1][0])}. {html.escape(GOLD["note"])}</p></div></header><main class="w" style="padding-top:24px"><p>You need to be right about 52% of the time to break even. Gold went up {100 * sum(u for _, u in rows) / len(rows):.1f}% of the time.</p><ul>{lines}</ul><p class="s">Only you can see this page. It assumes every bet costs 50¢ plus Kalshi's fee. Real prices are often higher, so real results would usually be worse. An idea only passes if it wins by more than luck can explain, in both the older and newer results.</p></main>''' + FOOT


# ---------- owner only: the live gold screen
GLIVE, GLOCK, BOSS = dict(at=0.0, now=None, ok=0.0, end=0, line=[], soon={}), threading.Lock(), {}
GMIN, MARKS, KEEP = dict(busy=False, at=0.0, book=None), (1, 5, 10, 13), 800   # KEEP: how many finished markets the "how often it's right" bars look at
LOOK, ENOUGH = 3, 50   # how many past results make a pattern, and how many times we must have seen it before guessing


def boss(user):
    """Is this the owner? Remembered for 5 minutes, because the gold screen asks every few seconds."""
    t, ok = BOSS.get(user, (0, False))
    if user and now() - t > 300: ok = owner(user); BOSS.clear(); BOSS[user] = (now(), ok)
    return bool(user) and ok


def gold_start():
    if GOLD["busy"] or now() - GOLD["at"] < 60: return
    GOLD.update(busy=True, note="Starting"); threading.Thread(target=gold_fetch, daemon=True).start()


def minutes(tick, end):
    """Kalshi's price at the end of each minute of one 15-minute market: [minute, price to sell Up, price to buy Up]."""
    d, _ = W.get(f"{W.KALSHI}/series/KXGOLD15M/markets/{urllib.parse.quote(tick, safe='')}/candlesticks?" + urllib.parse.urlencode(dict(start_ts=end - 900, end_ts=end, period_interval=1)))
    out = []
    for c in d.get("candlesticks") or []:
        i = round((c["end_period_ts"] - end + 900) / 60)
        b, a = (100 * float((c.get(k) or {}).get("close_dollars") or 0) for k in ("yes_bid", "yes_ask"))
        if 0 < i < 15 and 0 < b < a < 100: out.append([i, round(b, 1), round(a, 1)])
    return out


def gold_minutes():
    """Collect the minute-by-minute prices of the newest finished markets. Saved, so each one is only asked for once."""
    f, bad = W.HOME.parent / "gold_minutes.json", 0
    def save():
        f.parent.mkdir(parents=True, exist_ok=True); tmp = f.with_suffix(".new"); tmp.write_text(json.dumps(GMIN["book"])); tmp.replace(f)
    try:
        if GMIN["book"] is None:
            try: GMIN["book"] = json.loads(f.read_text())
            except (OSError, ValueError): GMIN["book"] = {}
        want = [(t, up) for t, up in reversed(GOLD["rows"][-KEEP:]) if str(t) not in GMIN["book"] and GOLD["tick"].get(t)]
        for n, (t, up) in enumerate(want):
            try: GMIN["book"] = {**GMIN["book"], str(t): [up, minutes(GOLD["tick"][t], t)]}
            except (OSError, ValueError, KeyError, TypeError) as e:
                bad += 1; print("Gold minutes:", type(e).__name__, getattr(e, "code", ""))
                if bad > 5: break
                time.sleep(5)
            if n % 50 == 49: save()
            time.sleep(0.25)
        for k in sorted(GMIN["book"], key=int)[:-KEEP]: GMIN["book"] = {x: v for x, v in GMIN["book"].items() if x != k}
        save()
    except OSError as e: print("Gold minutes:", type(e).__name__)
    finally: GMIN.update(busy=False, at=now())


def gold_bars():
    """How often the side Kalshi's price leaned to ended up winning, by how far into the 15 minutes it was. And what betting it would have made."""
    out, book = [], list((GMIN["book"] or {}).values())
    for m in MARKS:
        n = k = 0; cents = 0.0
        for up, line in book:
            here = [x for x in line if m - 2 < x[0] <= m]     # that minute, or the one before if nothing changed
            if not here or here[-1][1] + here[-1][2] == 100: continue
            _, b, a = here[-1]; say = b + a > 100; cost = a if say else 100 - b
            n += 1; k += say == bool(up); cents += 100 * (say == bool(up)) - cost - W.fee(cost)
        out.append(dict(m=m, n=n, right=round(100 * k / n) if n >= 50 else None, cents=round(cents / n, 1) if n >= 50 else None))
    return out


def gold_check():
    """Ask Kalshi for the 15 minutes going on now and the last few results. It's free, and never more than once every 4 seconds."""
    with GLOCK:
        if now() - GLIVE["at"] < 4: return
        GLIVE["at"] = now()
        d, _ = W.get(f"{W.KALSHI}/markets?" + urllib.parse.urlencode(dict(series_ticker="KXGOLD15M", min_close_ts=int(now()) - 4 * 3600, limit=1000)))
        t, new, live, soon = now(), {}, None, {}
        for m in d.get("markets", []):
            end = W.when(m["close_time"]).timestamp()
            if m.get("result") in ("yes", "no"): new[int(end)] = int(m["result"] == "yes"); GOLD["tick"][int(end)] = m.get("ticker", "")
            elif end <= t:   # just ended, not official yet. Go with whichever side the last price leaned to until the real result comes in
                p = 100 * float(m.get("last_price_dollars") or 0)
                if GLIVE["end"] == int(end) and GLIVE["line"] and GLIVE["line"][-1][0] > 780: p = GLIVE["line"][-1][1]   # what we saw ourselves near the end
                if int(end) in GLIVE["soon"]: soon[int(end)] = GLIVE["soon"][int(end)]
                elif 0 < p < 100 and p != 50: soon[int(end)] = int(p > 50)
            elif t < end <= t + 960 and (live is None or end < live["end"]):
                bid, up, down = (100 * float(m.get(k) or 0) for k in ("yes_bid_dollars", "yes_ask_dollars", "no_ask_dollars"))
                if not down and bid: down = 100 - bid
                ok = bid and 1 <= up <= 99
                live = dict(end=int(end), tick=m.get("ticker", ""), up=round(up) if ok else None, down=round(down) if ok and 1 <= down <= 99 else None, mid=round((bid + up) / 2, 1) if ok else None)
        if live:   # the line on the chart. A new 15 minutes starts by asking Kalshi for the part we missed
            if GLIVE["end"] != live["end"]:
                try: line = [[60 * i, round((b + a) / 2, 1)] for i, b, a in minutes(live["tick"], live["end"])]
                except (OSError, ValueError, KeyError, TypeError): line = []
                GLIVE.update(end=live["end"], line=line)
            sec = round(t - live["end"] + 900)
            if live["mid"] is not None and sec >= 0: GLIVE["line"] = [x for x in GLIVE["line"] if x[0] < sec][-400:] + [[sec, live["mid"]]]
        GLIVE.update(now=live, ok=t, soon=soon)
        if GOLD["rows"] and new: GOLD["rows"] = sorted({**dict(GOLD["rows"]), **new}.items())


def gold_guess(rows, end):
    """Find every other time the last 3 went the same way, and see what came next. Also grade that method on every past result,
    each time only using what came before it."""
    seen, right, tries, half, hits = {}, [0, 0], [0, 0], rows[len(rows) // 2][0], []
    past, last = [], None
    for t, up in rows:
        if last is None or t - last > 960: past = []      # a gap in trading starts over
        if len(past) == LOOK:
            c = seen.setdefault(tuple(past), [0, 0])
            if sum(c) >= ENOUGH and c[0] != c[1]: h = int(t >= half); hit = (c[1] > c[0]) == bool(up); tries[h] += 1; right[h] += hit; hits = (hits + [int(hit)])[-10:]
            c[up] += 1
        past = (past + [up])[-LOOK:]; last = t
    n, k = sum(tries), sum(right)
    beat = bool(n) and k / n - 2.5 * (0.25 / n) ** 0.5 > NEED and all(b and a / b > NEED for a, b in zip(right, tries))
    out = dict(n=n, right=round(100 * k / n, 1) if n else None, beat=beat, ready=False, hits=hits)
    if end and len(past) == LOOK and last == end - 900:    # only guess when the result right before this one is in
        c = seen.get(tuple(past), [0, 0])
        out.update(ready=True, pattern=past, times=sum(c), say=None if sum(c) < ENOUGH else 0.5 if c[0] == c[1] else int(c[1] > c[0]), pct=round(100 * max(c) / sum(c), 1) if sum(c) else None)
    return out


GLOG = dict(book=None, lock=threading.Lock())
LOCKS = (("first", 60, 180), ("late", 600, 690))   # a pick is locked in once, this many seconds after the start


def gold_pick(live, guess):
    """The side the page shows right now: Kalshi's live price once one side is at 60 or more, and the past before that. 1 up, 0 down, None no pick."""
    mid = live["mid"]
    if mid is not None and int(max(mid, 100 - mid) + 0.5) >= 60: return int(mid > 50)
    say = guess.get("say") if guess.get("ready") else None
    return say if say in (0, 1) else None


def gold_book():
    if GLOG["book"] is None:
        try: GLOG["book"] = json.loads((W.HOME.parent / "gold_log.json").read_text())
        except FileNotFoundError: GLOG["book"] = {}
        except (OSError, ValueError) as e: print("Gold record not readable:", type(e).__name__); return None   # never write over a record we couldn't read
    return GLOG["book"]


def gold_track(d):
    """Write down each pick once, then mark it right or wrong when Kalshi makes the result official. Nothing is ever taken out."""
    with GLOG["lock"]:
        book, new = gold_book(), False
        if book is None: return
        live, res = d.get("live"), dict(GOLD["rows"] or [])
        if live and d.get("guess"):
            sec, one = d["t"] - live["end"] + 900, book.get(str(live["end"]), {})
            for name, a, b in LOCKS:
                if a <= sec <= b and name not in one:
                    say = gold_pick(live, d["guess"])
                    if say is not None: one[name] = [say, live["up"] if say else live["down"]]; book[str(live["end"])] = one; new = True
        for k in list(book)[-200:]:
            if "up" not in book[k] and int(k) in res: book[k]["up"] = res[int(k)]; new = True
        if new:
            f = W.HOME.parent / "gold_log.json"; f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".new"); tmp.write_text(json.dumps(book)); tmp.replace(f)


def gold_score():
    with GLOG["lock"]: done = [(int(k), v) for k, v in (gold_book() or {}).items() if "up" in v]
    out = {}
    for name, _, _ in LOCKS:
        got = [(v[name][0] == v["up"], v[name][1]) for _, v in done if name in v]
        paid_for = [(ok, c) for ok, c in got if c]
        out[name] = dict(right=sum(ok for ok, _ in got), wrong=sum(not ok for ok, _ in got),
                         cents=round(sum(100 * ok - c - W.fee(c) for ok, c in paid_for) / len(paid_for), 1) if len(paid_for) >= 20 else None)
    out["since"] = min((t for t, _ in done), default=None)
    out["last"] = [[t, *[int(v[n][0] == v["up"]) if n in v else None for n in ("first", "late")]] for t, v in sorted(done) if "first" in v or "late" in v][-8:][::-1]
    return out


def gold_watch():
    while True:
        try: gold_track(gold_json())
        except Exception as e: print("Gold tracker:", type(e).__name__)
        time.sleep(15)


def gold_json():
    if GOLD["rows"] is None: gold_start()
    try: gold_check()
    except (OSError, ValueError, KeyError, TypeError) as e: print("Gold check failed:", type(e).__name__)
    rows, t = GOLD["rows"], now()
    if not rows or len(rows) < 200:
        return dict(t=t, wait=GOLD["note"] if not GOLD["busy"] and GOLD["note"] else "Getting past results from Kalshi." if GOLD["busy"] or not rows else "Kalshi didn't send enough past results yet.")
    if t - GLIVE["ok"] > 60: return dict(t=t, wait="Can't reach Kalshi right now. Trying again.")
    live = GLIVE["now"]
    if live and live["end"] <= t: live = None
    if live and live["end"] - 900 - rows[-1][0] > 4 * 3600 and not GOLD["busy"] and t - GOLD["at"] > 3600: gold_start()   # we missed some, get them all again
    if not GMIN["busy"] and not GOLD["busy"] and t - GMIN["at"] > 600: GMIN["busy"] = True; threading.Thread(target=gold_minutes, daemon=True).start()
    full = sorted({**GLIVE["soon"], **dict(rows)}.items())
    return dict(t=t, live=live, line=GLIVE["line"] if live else [], bars=gold_bars(), score=gold_score(), last=[u for _, u in full[-8:]], early=bool(live) and live["end"] - 900 in GLIVE["soon"] and live["end"] - 900 not in dict(rows), guess=gold_guess(full, live and live["end"]))


GOLD_CSS = """<style>[hidden]{display:none!important}header{padding:16px 0 26px}main{padding-top:22px}
.t{display:flex;justify-content:space-between;align-items:center;padding:18px 0 4px}.t{padding-bottom:0;position:relative}.m nav a[aria-current]{color:#d9001b}#left{color:#17120a;font-weight:800;white-space:nowrap;font-variant-numeric:tabular-nums}.gr{color:#5a5140;font-size:16px}h1{font-size:34px;margin:16px 0 0}main h2,main h2:not(:first-child){font-size:26px;margin:48px 0 14px}
.g{border:1px solid #e6dfcb;border-radius:18px;background:#fff;padding:22px 20px 16px}.g p{margin:0;max-width:none}footer .wide{width:min(720px,100% - 40px)}.big{white-space:nowrap;font-size:clamp(40px,14.5vw,84px);font-weight:800;line-height:1;margin:8px 0 12px;letter-spacing:-.02em}.up{color:#0b7a3b}.dn{color:#c40018}#st{display:inline-block;padding:5px 13px;border-radius:8px;font-weight:800;margin-bottom:12px!important}.s0{background:#ffd91a}.s1{background:#17120a;color:#fff}.s2{background:#0b7a3b;color:#fff}#ch{font-size:21px;font-weight:700}#svg{display:block;width:100%;height:auto;margin-top:14px}
.k{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}.k div{border:1px solid #e6dfcb;background:#fff;border-radius:16px;padding:12px 16px;display:flex;justify-content:space-between;align-items:center;font-weight:700}.k b{font-size:28px;font-weight:800}
.b{display:grid;grid-template-columns:84px 1fr 52px;gap:12px;align-items:center;margin:0 0 14px;font-weight:700}.b s{display:block;height:20px;border-radius:6px;background:#f2ecdb;position:relative;overflow:hidden}.b s u{position:absolute;inset:0 auto 0 0;background:#ffd91a}.b s i{position:absolute;left:50%;top:0;bottom:0;border-left:2px dashed #17120a}.b span:last-child{text-align:right}
.sc{padding:18px 20px;margin-bottom:12px}.sc .n2{display:flex;gap:26px;font-size:21px;font-weight:700;margin:4px 0 6px}.n2 b{font-size:40px;font-weight:800;letter-spacing:-.03em}#rl li{display:grid;grid-template-columns:1fr 62px 84px;gap:10px;align-items:center;font-size:16px;padding:11px 0}#rl li>:last-child{text-align:right}.row{display:flex;gap:6px;margin:0 0 12px}.row i{font-style:normal;width:32px;height:32px;border-radius:9px;display:grid;place-items:center;font-size:14px;background:#fff;border:1px solid #e6dfcb}</style>"""
GOLD_JS = """<script>
var $=function(i){return document.getElementById(i)},end=0,off=0,NS="http://www.w3.org/2000/svg";
function put(i,t){$(i).textContent=t}
function big(t,c,why){$("st").hidden=true;put("big",t);$("big").className="big "+c;put("ch",why)}
function hm(s){return new Date(s*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"})}
function clock(){var s=Math.max(0,Math.round(end-(Date.now()/1000+off)));put("left",end?(s?Math.floor(s/60)+":"+("0"+s%60).slice(-2)+" left":"Next one loading"):"")}
function el(n,a,t){var e=document.createElementNS(NS,n);for(var k in a)e.setAttribute(k,a[k]);if(t)e.textContent=t;$("svg").appendChild(e)}
function chart(L,c){$("svg").textContent="";$("svg").setAttribute("hidden","");if(L.length<2)return;$("svg").removeAttribute("hidden");
 var X=function(s){return 2+s/900*330},Y=function(v){return 8+(100-v)*1.1},z=L[L.length-1],gr="#5a5140";
 el("line",{x1:2,x2:332,y1:Y(50),y2:Y(50),stroke:"#a39d8c","stroke-dasharray":"4 4"});
 el("polyline",{points:L.map(function(p){return X(p[0]).toFixed(1)+","+Y(p[1]).toFixed(1)}).join(" "),fill:"none",stroke:c,"stroke-width":2.5,"stroke-linejoin":"round"});
 el("circle",{cx:X(z[0]),cy:Y(z[1]),r:5,fill:c});
 el("text",{x:2,y:134,fill:gr,"font-size":12},"Start");el("text",{x:332,y:134,fill:gr,"font-size":12,"text-anchor":"end"},"15 min");
 el("text",{x:338,y:Y(100)+8,fill:gr,"font-size":12},"Up");el("text",{x:338,y:Y(0),fill:gr,"font-size":12},"Down")}
function draw(d){
 off=d.t-Date.now()/1000;$("more").hidden=!!d.wait;put("pn","");
 if(d.wait){end=0;put("when","Right now");big("...","",d.wait);return clock()}
 var g=d.guess,L=d.live;end=L?L.end:0;put("when",L?hm(L.end-900)+" to "+hm(L.end):"Right now");
 var P=L&&L.mid!==null?L.mid:50,F=Math.round(Math.max(P,100-P)),live=F>=60,cost=P>50?L&&L.up:L&&L.down;
 if(live){big(P>50?"\u25B2 UP":"\u25BC DOWN",P>50?"up":"dn",F+"% chance it finishes "+(P>50?"higher.":"lower."));
  var gone=15-(end-d.t)/60,q=d.bars.filter(function(b){return b.right!==null&&b.m<=gone}).pop();
  put("pn",(q?"About "+q.m+" minute"+(q.m>1?"s":"")+" in, the side ahead has gone on to win "+q.right+"% of the time. ":"")+(cost?"It costs "+cost+"\u00A2 and pays $1 if it's right. Likely doesn't mean cheap. ":"")+"The pick can change as the price moves.")}
 else if(!L)big("Closed","","No 15-minute gold market is open right now.");
 else if(!g.ready)big("...","","Waiting for the last result to come in.");
 else if(g.say===null)big("No pick","","This hasn't happened enough times before.");
 else{var w=g.pattern.map(function(u){return u?"up":"down"}).join(", ");
  if(g.say===0.5)big("Even","","After "+w+", gold went up exactly half the time.");
  else big(g.say?"\u25B2 UP":"\u25BC DOWN",g.say?"up":"dn","After "+w+", gold went "+(g.say?"up ":"down ")+g.pct+"% of the time.")}
 if(!live&&L&&g.n)put("pn",(d.early&&g.ready?"Early pick. It could change when the last result is official. ":"")+"These predictions were right "+g.right+"% of the time over "+g.n.toLocaleString()+" past tries, and "+g.hits.reduce(function(a,b){return a+b},0)+" of the last "+g.hits.length+". "+(g.beat?"That's enough to beat the fee so far.":"You need about 52% to break even, so this is close to a coin flip."));
 if(live||L&&g.ready&&g.say!==null&&g.say!==0.5){$("st").hidden=false;$("st").className=F>=80?"s2":live?"s1":"s0";put("st",F>=80?"Strong":live?"Leaning":"Toss-up")}
 $("kal").hidden=!L||L.mid===null;
 if(L&&L.mid!==null){var p=Math.round(L.mid),u=L.mid>50,c=p>=45&&p<=55;put("kt",c?"Too close to call right now.":(u?p:100-p)+"% chance it finishes "+(u?"higher.":"lower."));chart(d.line,c?"#17120a":u?"#0b7a3b":"#c40018")}
 put("ku",L&&L.up?L.up+"\u00A2":"-");put("kd",L&&L.down?L.down+"\u00A2":"-");
 var R=d.score,f=R.first,z=R.late,n=f.right+f.wrong+z.right+z.wrong,pc=function(x){return Math.round(100*x.right/(x.right+x.wrong))},mo=function(x){return x.cents===null?"":" Betting every one would have "+(x.cents>=0?"made":"lost")+" about "+Math.abs(x.cents)+"\u00A2 each after the fee."};
 $("none").hidden=n>0;$("rec").hidden=!n;
 if(n){put("ry",f.right);put("rn",f.wrong);put("ly",z.right);put("ln",z.wrong);
  var say=function(x){return x.right+x.wrong?"Right "+pc(x)+"% of the time."+mo(x):"Nothing yet."};put("r2",say(z));put("rt",say(f));
  put("r3","Counting since "+new Date(R.since*1000).toLocaleDateString([],{month:"short",day:"numeric"})+". We count every pick, and past results don't promise future ones.");
  var l=$("rl");l.textContent="";[["Time","Early","5 min left"]].concat(R.last).forEach(function(x,k){var i=document.createElement("li");[k?hm(x[0]-900)+" to "+hm(x[0]):x[0],x[1],x[2]].forEach(function(v,j){var e=document.createElement(j&&k?"b":"span");e.textContent=!k||!j?v:v===null?"-":v?"Right":"Wrong";e.className=!k?"gr":j&&v!==null?(v?"up":"dn"):"";i.appendChild(e)});l.appendChild(i)})}
 var B=$("bars"),ok=d.bars.filter(function(b){return b.right!==null});B.textContent="";
 ok.forEach(function(b){var r=document.createElement("div"),a=document.createElement("span"),s=document.createElement("s"),f=document.createElement("u"),i=document.createElement("i"),z=document.createElement("span");
  r.className="b";a.textContent=b.m+" min in";f.style.width=b.right+"%";z.textContent=b.right+"%";s.appendChild(f);s.appendChild(i);r.appendChild(a);r.appendChild(s);r.appendChild(z);B.appendChild(r)});
 put("bn",ok.length?"From the last "+ok[0].n.toLocaleString()+" finished markets. The dashed line is a coin flip.":"Counting past markets. This takes a few minutes the first time.");
 var t=d.bars[2];$("m").hidden=t.cents===null;if(t.cents!==null)put("mt","Betting on whichever side Kalshi liked 10 minutes in would have "+(t.cents>=0?"made":"lost")+" about "+Math.abs(t.cents)+"\u00A2 a contract, after Kalshi's fee.");
 var r=$("last");r.textContent="";d.last.forEach(function(u){var i=document.createElement("i");i.className=u?"up":"dn";i.textContent=u?"\u25B2":"\u25BC";i.setAttribute("aria-label",u?"up":"down");r.appendChild(i)});
 clock()}
function load(){fetch("/gold.json").then(function(r){if(!r.ok)throw 0;return r.json()}).then(draw).catch(function(){end=0;$("more").hidden=true;put("pn","");big("...","","Lost connection. Trying again.");clock()})}
load();setTimeout(load,2500);setInterval(load,5000);setInterval(clock,1000);
</script>"""


GOLD_LINK = '<a href="/gold" onclick="event.stopPropagation()">Gold</a>'   # goes in the members' menu, right after Parlays


def with_gold(page, show, base=BASE):
    page = re.sub(rb'const LIVE_AT="[^"]*";', b'const LIVE_AT="' + base.encode() + b'";', page, count=1)   # live prices have to come from the same address the person is on
    spot = b'<a href="#results">Results</a>'
    page = page.replace(b"</head>", (ICON_TAGS + POLISH).encode() + b"</head>", 1)
    return page.replace(spot, GOLD_LINK.encode() + spot, 1) if show else page


def gold_live(mine=True):
    return HEAD + GOLD_CSS + """<header><div class="w"><div class="top"><a class="logo" href="/app" style="text-decoration:none">Worth It?</a><details class="m"><summary aria-label="Menu"><svg width="28" height="20" viewBox="0 0 28 20" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M2 2h24M2 10h24M2 18h24"/></svg></summary><nav><a href="/app#deals">Good deals</a><a href="/app#dogs">Underdogs</a><a href="/app#games">All games</a><a href="/app#parlays">Parlays</a><a href="/gold" aria-current="page">Gold</a><a href="/app#results">Results</a><a href="/app#help">How it works</a><a href="/app#pro">Account</a></nav></details></div>
<h1>Will gold go up or down?</h1></div></header>
<main class="w"><div class="g"><p class="gr" style="display:flex;justify-content:space-between;gap:10px"><span id="when">Right now</span><b id="left"></b></p><p style="margin-top:12px"><b>Our pick</b></p><div class="big" id="big">...</div><p id="st" hidden></p><p id="ch">Loading.</p><p class="gr" id="pn" style="margin-top:10px"></p></div>
<div id="more" hidden><h2>Our record</h2><div id="none" class="gr">Counting starts now. The first one shows up after the next 15 minutes finish.</div><div id="rec"><div class="g sc"><p><b>With 5 minutes left</b></p><p class="n2"><span class="up"><b id="ly">0</b> right</span><span class="dn"><b id="ln">0</b> wrong</span></p><p class="gr" id="r2"></p></div><div class="g sc"><p><b>Early pick</b> <span class="gr">1 minute in</span></p><p class="n2"><span class="up"><b id="ry">0</b> right</span><span class="dn"><b id="rn">0</b> wrong</span></p><p class="gr" id="rt"></p></div><p class="gr" id="r3" style="margin-top:12px"></p><ul id="rl"></ul></div><h2>What just happened</h2><div class="row" id="last"></div><p class="gr">The last 8, newest on the right.</p>
<div id="kal"><h2>What Kalshi thinks</h2><p id="kt" style="margin-bottom:12px"></p><div class="k" id="k"><div>Up<b class="up" id="ku">-</b></div><div>Down<b class="dn" id="kd">-</b></div></div><svg id="svg" viewBox="0 0 376 140" role="img" aria-label="How the chance of up has moved" hidden></svg></div>
<h2>How often Kalshi's price is right</h2><div id="bars"></div><p class="gr" id="bn"></p>
<div id="m"><h2>Would following Kalshi make money?</h2><p id="mt"></p><p class="gr">Being right a lot isn't the same as making money. The later it gets, the more it costs to bet.</p></div>
</div>
""" + (f'<p class="gr" style="margin-top:30px">{"Members can see this page too." if GOLD_TAB else "Only you can see this page."} <a href="/gold/test">Full test</a></p>' if mine else "") + "</main>" + GOLD_JS + FOOT


def record():
    """Our real record for the front page, wins and misses."""
    try: log = [p for p in W.csv.DictReader(open(W.LOG, newline="")) if p["result"] in ("won", "lost")]
    except (OSError, KeyError): log = []
    won = sum(p["result"] == "won" for p in log)
    try: over = [p for p in json.loads(W.PARLAYS.read_text(encoding="utf-8")) if p["tracked"] and p["result"] in ("hit", "miss")]
    except (OSError, ValueError, KeyError): over = []
    return (f"{won} won, {len(log) - won} lost" if log else "None finished yet",
            f"{sum(p['result'] == 'hit' for p in over)} hit, {sum(p['result'] == 'miss' for p in over)} missed" if over else "None finished yet")


# ---------- signing in with Whop
def secret():
    """Signs the sign-in cookies. Made once and kept in private storage."""
    f = W.HOME.parent / "cookie_secret"
    try: return f.read_bytes()
    except OSError: pass
    f.parent.mkdir(parents=True, exist_ok=True)
    k = secrets.token_bytes(32)
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as x: x.write(k)
    return k


b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
SIGN = secret()
SEEN = {}               # Whop user -> (when we asked, may they come in)


def seal(kind, value, seconds):
    body = b64(json.dumps([kind, value, int(now() + seconds)]).encode())
    return body + "." + b64(hmac.new(SIGN, body.encode(), hashlib.sha256).digest())


def unseal(kind, text):
    body, _, sig = (text or "").partition(".")
    if not hmac.compare_digest(sig, b64(hmac.new(SIGN, body.encode(), hashlib.sha256).digest())): return None
    try: k, value, end = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError): return None
    return value if k == kind and end > now() else None


def whop(path, token="", data=None):
    h = {"Accept": "application/json", "User-Agent": "WorthIt/1.0"}
    if token: h["Authorization"] = "Bearer " + token
    if data is not None: h["Content-Type"] = "application/json"
    with urllib.request.urlopen(urllib.request.Request(WHOP + path, headers=h, data=json.dumps(data).encode() if data is not None else None), timeout=15) as r:
        return json.loads(r.read())


def paid(user):
    """Ask Whop if this person has a membership right now. Remembered for 5 minutes. If Whop is down,
    people who had access in the last day stay in, and everybody else waits."""
    if not user or not (WKEY and PRODUCT): return False
    t, ok = SEEN.get(user, (0, False))
    if now() - t < 300: return ok
    try:
        ok = whop(f"/api/v1/users/{urllib.parse.quote(user, safe='')}/access/{urllib.parse.quote(PRODUCT, safe='')}", WKEY).get("has_access") is True
        SEEN[user] = (now(), ok)
        return ok
    except urllib.error.HTTPError as e:
        print("Whop access check answered", e.code)
        if e.code == 404: SEEN[user] = (now(), False); return False
    except (OSError, ValueError, AttributeError) as e: print("Whop access check failed:", type(e).__name__)
    return ok and now() - t < 86400


CSS = """*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:#fffdf7;color:#17120a;font:17px/1.55 Archivo,system-ui,sans-serif;-webkit-font-smoothing:antialiased}.w{width:min(720px,100% - 40px);margin:auto}
header{background:#ffd91a;padding:16px 0 40px}.top{display:flex;justify-content:space-between;align-items:center;gap:12px;position:relative;min-height:52px}.logo{font-weight:800;font-size:19px;letter-spacing:-.01em;background:#d9001b;color:#fff;padding:5px 11px;border-radius:7px}
h1{font-size:clamp(38px,10vw,58px);line-height:1.04;font-weight:800;letter-spacing:-.03em;margin:30px 0 14px;text-wrap:balance}h2{font-size:clamp(27px,6.5vw,34px);font-weight:800;letter-spacing:-.025em;line-height:1.12;margin:0 0 12px;scroll-margin-top:20px;text-wrap:balance}main h2:not(:first-child),section+section,.two+.two{margin-top:56px}p{margin:0 0 12px;max-width:58ch}a{color:inherit}
.go{display:inline-flex;align-items:center;justify-content:center;min-height:54px;padding:0 26px;background:#17120a;color:#fff;font:inherit;font-weight:700;border:0;border-radius:12px;text-decoration:none;cursor:pointer}.go:hover{background:#352c1c}.in{font-weight:700;min-height:44px;display:inline-flex;align-items:center;text-decoration:none}
.price{font-size:15px;margin:14px 0 0;color:#4d4226}.s{font-size:15px;color:#6a614e}.tr{display:flex;align-items:center;gap:14px}
.m summary{list-style:none;cursor:pointer;width:52px;height:52px;display:grid;place-items:center;margin-right:-11px}.m summary::-webkit-details-marker{display:none}.m nav{position:absolute;right:0;top:56px;z-index:3;width:min(280px,100%);background:#fff;border:1px solid #e6dfcb;border-radius:14px;padding:6px 18px;box-shadow:0 18px 40px rgba(23,18,10,.18)}.m nav a{display:flex;align-items:center;min-height:50px;font-size:18px;font-weight:700;text-decoration:none;border-top:1px solid #eee8d8}.m nav a:first-child{border-top:0}
.box{background:#fff;border:1px solid #e6dfcb;border-radius:18px;padding:22px 20px}.box p{margin:0}
.hero{display:grid;gap:30px}.hero .box{border:0;box-shadow:0 18px 40px rgba(90,66,0,.16)}.call{font-size:clamp(44px,12vw,58px);font-weight:800;letter-spacing:-.035em;line-height:1;color:#d9001b;margin:8px 0 10px!important}.lead{font-size:19px}
.cmp{display:grid;gap:14px;margin-top:20px}.cmp div{display:grid;grid-template-columns:1fr auto;gap:6px;font-weight:700}.cmp i{grid-column:1/-1;height:16px;border-radius:5px;background:#f2ecdb;position:relative;overflow:hidden}.cmp i::after{content:"";position:absolute;inset:0;width:var(--v);background:var(--c);border-radius:5px}
.steps{display:grid;gap:0;margin:0;padding:0;list-style:none;counter-reset:n}.steps li{counter-increment:n;display:grid;grid-template-columns:34px 1fr;gap:14px;align-items:start}.steps li::before{content:counter(n);width:34px;height:34px;border-radius:50%;background:#ffd91a;font-weight:800;display:grid;place-items:center}
.dots{display:grid;grid-template-columns:repeat(20,1fr);gap:4px;margin-top:16px}.dots i{aspect-ratio:1;border-radius:50%;background:#e9e2cf}.dots .h{background:#d9001b}
ul{list-style:none;margin:0;padding:0}li{border-top:1px solid #e6dfcb;padding:14px 0}li:first-child{border-top:0}li b{display:block}
.r{display:grid;grid-template-columns:1fr 1fr;gap:12px}.r .box{padding:16px}.r b{display:block;font-size:clamp(21px,5.6vw,28px);font-weight:800;letter-spacing:-.02em;line-height:1.2;margin-top:4px}
.last{background:#ffd91a;border-radius:20px;padding:30px 22px;margin-top:60px}.last h2{margin:0 0 8px!important}.last .go{margin-top:8px}
@media(min-width:860px){.wide{width:min(1040px,100% - 64px)}.hero{grid-template-columns:1.1fr 1fr;align-items:center;gap:56px}header:has(.hero){padding-bottom:64px}.hero{padding-top:34px}.hero h1{margin-top:0}.wide .two{display:grid;grid-template-columns:1fr 1fr;gap:64px}.wide .two>section{margin-top:0}main.wide{padding-top:64px!important}.wide .two+.two{margin-top:72px}.last{padding:40px}}
footer{border-top:1px solid #e6dfcb;margin-top:56px;padding:24px 0 44px;font-size:14px;color:#6a614e}:focus-visible{outline:3px solid #0a4fd6;outline-offset:2px}"""
# the same look for the members' page, laid over the page website.py draws
POLISH = """<style>body{background:#fffdf7;-webkit-font-smoothing:antialiased}.logo{transform:none;font-size:19px;font-weight:800;font-stretch:100%;padding:5px 11px;border-radius:7px}h1,h2,h3{font-weight:800;letter-spacing:-.025em}.how h2{font-size:24px}
.how,.near,.rec,.plan,.plan.pp,.nextl,.key,.g,.t{border:1px solid #e6dfcb;border-radius:16px}.g.on{border-color:#17120a}.t{border-radius:12px}
#menu a,.near button,.t li,.rec li,.hl li,#log li,.old li,.plan li,.ln li{border-style:solid;border-color:#eee8d8;border-left:0;border-right:0}#menu a,.near button,.t li,.plan li{border-width:1px 0 0}.rec li,.hl li,#log li,.old li{border-width:0 0 1px}#menu a:first-child,.near button:first-child,.t li:first-child,.plan li:first-child{border-top:0}
#menu{border-bottom:1px solid #e6dfcb}#menu a{font-size:18px;font-weight:700;min-height:52px}details{border-top:1px solid #e6dfcb}.how li::before{font-weight:800}button,select,input[type=search]{border-width:1px;border-color:#cfc6ad}button[aria-pressed=true],.jump button{border-color:#ffd91a}#mb{border:0}.near button,.top{border-left:0;border-right:0;border-bottom:0}.near button{border-top-color:#eee8d8}.top{border-top:0}footer{background:none;border-top:1px solid #e6dfcb;color:#6a614e;font-size:14px}footer a{color:inherit}</style>"""
HITS = {3, 9, 14, 22, 27, 31, 38, 45, 49, 56, 60, 67, 73, 78, 84, 91, 96}
DOTS = "".join(f'<i class="{"h" if n in HITS else ""}"></i>' for n in range(100))
ICON = base64.b64decode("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")
ICON_TAGS = '<link rel="icon" type="image/png" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png"><meta name="apple-mobile-web-app-title" content="Worth It?">'
HEAD = '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Worth It?</title><meta name="description" content="See whether a Kalshi sports price looks like a good deal. Information only, 21+.">' + ICON_TAGS + '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;700;800;900&display=swap"><style>' + CSS + "</style></head><body>"
FOOT = '<footer><div class="w wide"><p><b>Information only, not betting advice.</b> 21+. We don\'t take bets or hold money. Nothing here is a promise, and good prices still lose a lot. If betting stops being fun, call 1-800-GAMBLER.</p><p>We keep your Whop user ID in a cookie so you stay signed in. Whop handles your payment, and we never see your card.</p><p>Not connected to Kalshi or any sportsbook.</p></div></footer></body></html>'


def front():
    one, many = record()
    ping = "<li><b>Phone alerts</b>Know when there's a new good deal. Uses the free Whop app.</li>" if ALERTS else ""
    fine = "Plus sales tax in some states. Renews every month until you cancel. Cancel anytime."
    buy = f'<a class="go" href="{BUY}">Join for $19.99 a month</a><p class="price">{fine}</p>' if OPEN else '<p class="price">Opening soon.</p>'
    menu = '''<details class="m"><summary aria-label="Menu"><svg width="28" height="20" viewBox="0 0 28 20" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" aria-hidden="true"><path d="M2 2h24M2 10h24M2 18h24"/></svg></summary>
<nav><a href="#how">How it works</a><a href="#parlay">Parlays</a><a href="#get">What you get</a><a href="#record">Our record</a>''' + (f'<a href="{BUY}">Join</a>' if OPEN else "") + '''</nav></details>
<script>{const m=document.querySelector(".m");addEventListener("click",e=>{if(!e.target.closest("summary"))m.open=false});addEventListener("keydown",e=>{if(e.key=="Escape")m.open=false})}</script>'''
    bar = lambda name, n, c: f'<div><span>{name}</span><span>${n}</span><i style="--v:{n * 2}%;--c:{c}"></i></div>'
    return HEAD + f"""<header><div class="w wide"><div class="top"><span class="logo">Worth It?</span><span class="tr"><a class="in" href="/login">Sign in</a>{menu}</span></div>
<div class="hero"><div><h1>Know if the price is right before you bet.</h1><p class="lead">We check Kalshi's sports prices and tell you which ones are a good deal.</p><div style="margin-top:22px">{buy}</div></div>
<div class="box"><p class="s">Example</p><p class="call">Worth it</p><p class="lead"><b>This bet costs $4 less than it should.</b></p><div class="cmp">{bar("Kalshi's price", 31, "#ffd91a")}{bar("What it should cost", 35, "#17120a")}</div><p class="s" style="margin-top:14px">Pays $100 if it wins. A good deal can still lose.</p></div></div></div></header>
<main class="w wide" style="padding-top:48px"><div class="two"><section><h2 id="how">How it works</h2><ol class="steps"><li><span><b>We look at the big sportsbooks</b>Their odds tell us what a bet should cost.</span></li><li><span><b>We compare Kalshi's price</b>Fees included.</span></li><li><span><b>You get a simple answer</b>Worth it, fair price, or not worth it.</span></li></ol></section>
<section><h2 id="parlay">Test a parlay first</h2><p>We run it 100 times so you can see how often it really hits.</p><div class="box"><p><b>Example: 3 bets in one</b></p><p>Hit <b>17</b> times. Missed <b>83</b>.</p><div class="dots" role="img" aria-label="17 hits and 83 misses">{DOTS}</div></div></section></div>
<div class="two"><section><h2 id="get">What you get</h2><ul><li><b>Good deals in one list</b>NFL, NBA, and college football and basketball. Checked about every hour.</li><li><b>Underdogs worth a look</b>And favorites that cost too much.</li><li><b>Live games</b>NBA and NFL prices that update while they play.</li><li><b>Parlay builder</b>Build your own and see the real odds.</li>{ping}</ul></section>
<section><h2 id="record">Our record so far</h2><div class="r"><div class="box"><span class="s">Worth it bets</span><b>{one}</b></div><div class="box"><span class="s">Daily parlays</span><b>{many}</b></div></div><p class="s" style="margin-top:12px">We count every win and every miss. It's early, so this doesn't prove anything yet.</p>
<h2>What it can't do</h2><p>It can't tell you who will win. It only tells you if the price is good, and good prices still lose a lot. Some days there are no good deals, and we'll say so.</p></section></div>
{f'<div class="last"><h2>See what is worth it today</h2>{buy}</div>' if OPEN else ""}</main>""" + FOOT


def note(title, text, button=""):
    return HEAD + f'<header><div class="w"><div class="top"><a class="logo" href="/" style="text-decoration:none">Worth It?</a></div><h1>{title}</h1><p>{text}</p>{button}</div></header>' + FOOT


def locked():
    buy = f'<a class="go" href="{BUY}">Join for $19.99 a month</a><p class="price">Plus sales tax in some states. It renews every month until you cancel. You can cancel anytime.</p>' if OPEN else '<p class="price">Memberships open soon.</p>'
    return note("You need a membership to see this", "You're signed in, but Whop says this account doesn't have an active Worth It? membership. If you just paid, wait a minute and reload. If you have two Whop accounts, sign out and use the other one.",
                buy + '<form method="post" action="/logout" style="margin-top:14px"><button class="in" style="background:none;border:0;font:inherit;font-weight:700;text-decoration:underline;cursor:pointer;padding:0">Sign out</button></form>')


def join(base=BASE):
    """The payment form, drawn by Whop inside our page. Card details go straight to Whop and never touch this server."""
    make = json.dumps(dict(plan=PLAN, returnUrl=base + "/welcome"))
    return HEAD + f'''<header><div class="w"><div class="top"><a class="logo" href="/" style="text-decoration:none">Worth It?</a><a class="in" href="/login">Sign in</a></div>
<h1>Join for $19.99 a month</h1><p>Plus sales tax in some states. It renews every month until you cancel. You can cancel anytime. 21+ only.</p></div></header>
<main class="w" style="padding-top:26px"><div id="checkout" style="min-height:120px"></div><p id="slow" style="margin-top:18px">Form not loading? <a href="{html.escape(LINK)}">Pay on Whop instead</a>.</p></main>
<script src="https://cdn.whop.com/elements/amber/elements.js" data-whop-elements></script>
<script>try{{window.WhopElements().checkout.create({make}).create("checkout").mount("#checkout")}}catch(e){{document.getElementById("checkout").style.minHeight="0"}}</script>''' + FOOT


def welcome(q):
    if q.get("status") in ("failed", "canceled"):
        return note("That payment didn't go through", "Whop says it wasn't finished.", f'<a class="go" href="{BUY}">Try again</a>')
    return note("One last step", "Sign in with Whop using the same email you paid with, and you'll see everything." + (" Want phone alerts? Get the free Whop app and turn on notifications." if ALERTS else ""), '<a class="go" href="/login">Sign in with Whop</a>')


class Page(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "WorthIt", "", 30

    def base(self):
        """The address this person is using, if it's one of ours."""
        host = self.headers.get("Host", "").lower()
        return next((s for s in SITES if s.split("//")[1] == host), BASE)

    def cookie(self, name):
        try: c = SimpleCookie(self.headers.get("Cookie", "")).get(name)
        except CookieError: return ""
        return c.value if c else ""

    def set_cookie(self, name, value, seconds):
        return f"{name}={value}; Path=/; Max-Age={seconds}; HttpOnly; SameSite=Lax" + ("; Secure" if BASE.startswith("https") else "")

    def reply(self, body, kind="text/html", code=200, extra=(), frame=""):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        for k, v in [("Content-Type", kind + "; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store, private"), ("X-Content-Type-Options", "nosniff"),
                     ("Content-Security-Policy", frame) if frame else ("X-Frame-Options", "DENY"), ("Referrer-Policy", "strict-origin-when-cross-origin"), *extra]: self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)

    def go(self, url, *cookies): self.reply("", code=302, extra=[("Location", url), *[("Set-Cookie", c) for c in cookies]])

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/": return self.reply(front())
        if path == "/icon.png":
            self.send_response(200); [self.send_header(k, v) for k, v in (("Content-Type", "image/png"), ("Content-Length", str(len(ICON))), ("Cache-Control", "public, max-age=86400"))]; self.end_headers()
            return self.command == "HEAD" or self.wfile.write(ICON)
        if path == "/health": return self.health()
        if path == "/login": return self.login()
        if path == "/callback": return self.callback(dict(urllib.parse.parse_qsl(query)))
        if path == "/welcome": return self.reply(welcome(dict(urllib.parse.parse_qsl(query))))
        if path == "/join":  # before opening, only the owner or a member can look at it
            if PLAN and LINK and (OPEN or paid(unseal("user", self.cookie("who")))): return self.reply(join(self.base()))
            return self.go(LINK) if OPEN else self.reply(note("Opening soon", "Memberships aren't on sale yet."), code=503)
        if path.startswith("/experiences/"):  # what opens inside Whop when someone taps an alert. No picks on it.
            return self.reply(HEAD + '<main class="w"><h2>Worth It?</h2><p>Your picks are on the Worth It? website.</p><p><a class="go" target="_blank" rel="noopener" href="/app">Open Worth It?</a></p></main></body></html>',
                              frame="frame-ancestors https://whop.com https://*.whop.com")
        if path in ("/gold", "/gold.json", "/gold/test"):
            who = unseal("user", self.cookie("who")); mine = boss(who)
            if mine or GOLD_TAB and path != "/gold/test" and paid(who):
                if path == "/gold.json": return self.reply(json.dumps(gold_json()), "application/json")
                return self.reply(gold_live(mine) if path == "/gold" else gold_page())
        if path == "/alerts":
            if owner(unseal("user", self.cookie("who"))): return self.reply(alert_page())
        if path not in ("/app", "/live.json", "/deals.json"): return self.reply(note("Page not found", "That page isn't here."), code=404)
        user = unseal("user", self.cookie("who"))
        ok = paid(user)
        if path == "/app":
            if not user: return self.go("/login")
            if not ok: return self.reply(locked(), code=403)
            try: return self.reply(with_gold(W.REPORT.read_bytes(), GOLD_TAB or boss(user), self.base()))
            except OSError: return self.reply(note("Checking prices", "We're getting today's prices. Give it a minute and reload."), code=503)
        if not ok: return self.reply('{"error":"members only"}', "application/json", 403)
        if path == "/live.json": return self.reply(state.get("json") or b'{"t":0,"games":[]}', "application/json")
        try: self.reply((W.HOME / "deals.json").read_bytes(), "application/json")
        except OSError: self.reply('{"t":0,"deals":[]}', "application/json")

    do_HEAD = do_GET

    def do_POST(self):
        if self.path == "/logout" and self.headers.get("Origin", self.base()) == self.base(): return self.go("/", self.set_cookie("who", "", 0))
        user = unseal("user", self.cookie("who"))
        if self.path == "/alerts" and self.headers.get("Origin", "") == self.base() and owner(user):
            if now() - state.get("tested", 0) < 10: return self.reply(alert_page("Wait a few seconds, then try again.<br><br>"))
            state["tested"] = now(); why = send_alert("Worth It? test", "If you can see this, alerts work.", [user])
            return self.reply(alert_page(("<b>It didn't send.</b> " + html.escape(why) if why else "<b>Sent.</b> Check your phone.") + "<br><br>"))
        self.reply(note("Page not found", "That page isn't here."), code=404)

    def login(self):
        if not (APP and WKEY and PRODUCT): return self.reply(note("Opening soon", "Sign in isn't turned on yet."), code=503)
        st, ver = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        ask_for = dict(response_type="code", client_id=APP, redirect_uri=self.base() + "/callback", scope="openid", state=st, nonce=secrets.token_urlsafe(16),
                       code_challenge=b64(hashlib.sha256(ver.encode()).digest()), code_challenge_method="S256")
        self.go(f"{WHOP}/oauth/authorize?" + urllib.parse.urlencode(ask_for), self.set_cookie("try", seal("try", [st, ver], 900), 900))

    def callback(self, q):
        again = '<a class="go" href="/login">Try again</a>'
        kept, clear = unseal("try", self.cookie("try")), self.set_cookie("try", "", 0)
        if q.get("error"): return self.reply(note("Sign in was canceled", "Whop didn't sign you in.", again), code=400, extra=[("Set-Cookie", clear)])
        if not kept or not q.get("code") or not hmac.compare_digest(kept[0].encode(), q.get("state", "").encode()):
            return self.reply(note("That sign in expired", "It took too long, or cookies are off.", again), code=400, extra=[("Set-Cookie", clear)])
        try:
            data = dict(grant_type="authorization_code", code=q["code"], redirect_uri=self.base() + "/callback", client_id=APP, code_verifier=kept[1])
            if SECRET: data["client_secret"] = SECRET
            user = whop("/oauth/userinfo", whop("/oauth/token", data=data)["access_token"])["sub"]
            if not re.fullmatch(r"user_[A-Za-z0-9]+", user): raise ValueError
        except urllib.error.HTTPError as e:
            print("Whop sign in answered", e.code, e.read(300).decode("utf-8", "replace")); user = ""
        except (OSError, ValueError, KeyError, TypeError) as e: print("Whop sign in failed:", type(e).__name__); user = ""
        if not user: return self.reply(note("Whop didn't answer", "We couldn't finish signing you in.", again), code=502, extra=[("Set-Cookie", clear)])
        SEEN.pop(user, None)        # ask Whop fresh, in case they just paid
        self.go("/app", clear, self.set_cookie("who", seal("user", user, 30 * 86400), 30 * 86400))

    def health(self):
        self.reply(json.dumps(dict(working=now() - state.get("ok", 0) < 120, status=state["note"], key_set=bool(KEY), credits_left=state["left"], private_storage=bool(DISK), scores_saved=state.get("scores", 0),
            games_today=len(games), live=sum(map(is_live, games.values())), prices_checked_minutes_ago=round((now() - W.REPORT.stat().st_mtime) / 60) if W.REPORT.exists() else None, price_trouble=state.get("trouble", ""),
            whop=dict(app=APP.startswith("app_"), key=bool(WKEY), product=PRODUCT.startswith("prod_"), link=bool(LINK), plan=bool(PLAN)), alerts=dict(key=bool(AKEY), experience=bool(EXP), on=ALERTS, last=state.get("alert", "")), open=OPEN)), "application/json")

    def log_message(self, *a): pass


if __name__ == "__main__":
    if KEY:
        threading.Thread(target=worker, daemon=True).start()
        threading.Thread(target=hourly, daemon=True).start()
        threading.Thread(target=gold_watch, daemon=True).start()
    else: seed(); state["note"] = "Add ODDS_API_KEY in Railway's Variables tab"
    port = int(os.environ.get("PORT", 8080))
    print("Worth It? running on port", port)
    ThreadingHTTPServer(("0.0.0.0", port), Page).serve_forever()
