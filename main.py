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
NEED = 0.5175   # how often you have to be right to break even paying 50 cents plus Kalshi's fee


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
    return HEAD + f'''<header><div class="w"><div class="top"><a class="logo" href="/" style="text-decoration:none">Worth It<em>?</em></a></div><h1>Gold test</h1><p><b>{top}</b></p><p>{len(rows):,} past 15-minute results, {day(rows[0][0])} to {day(rows[-1][0])}. {html.escape(GOLD["note"])}</p></div></header><main class="w" style="padding-top:24px"><p>You need to be right about 52% of the time to break even. Gold went up {100 * sum(u for _, u in rows) / len(rows):.1f}% of the time.</p><ul>{lines}</ul><p class="s">Only you can see this page. It assumes every bet costs 50¢ plus Kalshi's fee. Real prices are often higher, so real results would usually be worse. An idea only passes if it wins by more than luck can explain, in both the older and newer results.</p></main>''' + FOOT


# ---------- owner only: the live gold screen
BOSS, ONE = {}, threading.Lock()   # ONE: read old minutes for one market at a time, to go easy on Kalshi
MARKS, KEEP = (1, 5, 10, 13), 800   # KEEP: how many finished markets the "how often it's right" bars look at
LOOK, ENOUGH = 3, 50   # how many past results make a pattern, and how many times we must have seen it before guessing


def boss(user):
    """Is this the owner? Remembered for 5 minutes, because the gold screen asks every few seconds."""
    t, ok = BOSS.get(user, (0, False))
    if user and now() - t > 300: ok = owner(user); BOSS.clear(); BOSS[user] = (now(), ok)
    return bool(user) and ok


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


LOCKS = (("first", 60, 180), ("late", 600, 690))   # a pick is locked in once, this many seconds after the start


def gold_pick(live, guess):
    """The side the page shows right now: Kalshi's live price once one side is at 60 or more, and the past before that. 1 up, 0 down, None no pick."""
    mid = live["mid"]
    if mid is not None and int(max(mid, 100 - mid) + 0.5) >= 60: return int(mid > 50)
    say = guess.get("say") if guess.get("ready") else None
    return say if say in (0, 1) else None


class Market:
    """One thing Kalshi runs 15-minute up or down rounds on. Each keeps its own results, prices and right and wrong count."""
    def __init__(self, key, series, name, the):
        self.key, self.series, self.name, self.the, self.sum = key, series, name, the, None
        self.GOLD = dict(busy=False, note="", rows=None, at=0.0, tick={}, full=False)   # tick: when a market ended -> its name on Kalshi
        self.GLIVE, self.GLOCK = dict(at=0.0, now=None, ok=0.0, end=0, line=[], soon={}), threading.Lock()
        self.GMIN, self.GLOG = dict(busy=False, at=0.0, book=None), dict(book=None, lock=threading.Lock())

    def on(self):
        """Is a round going on right now?"""
        x = self.GLIVE["now"]
        return x if x and x["end"] > now() and now() - self.GLIVE["ok"] < 120 else None

    def ticket(self):
        """The newest finished round we made a call on with 5 minutes left."""
        with self.GLOG["lock"]: done = [(int(k), v) for k, v in (self.gold_book() or {}).items() if "up" in v and "late" in v]
        if not done: return None
        t, v = max(done, key=lambda x: x[0])
        return dict(end=t, say=v["late"][0], cost=v["late"][1], up=v["up"])

    def round(self):
        """The newest finished round we have minute prices for: when it ended, how it finished, and the line."""
        try: got = [(int(k), v) for k, v in list((self.GMIN["book"] or {}).items()) if len(v[1]) >= 8]
        except (ValueError, TypeError, IndexError): return None
        if not got: return None
        t, (up, line) = max(got, key=lambda x: x[0])
        return t, up, [[60 * i, (b + a) / 2] for i, b, a in line]

    def brief(self):
        """The little button at the top of the page: open or closed, and which way we're leaning."""
        live, x = self.on(), self.sum
        return dict(m=self.key, on=bool(live), say=x[1] if live and x and x[0] == live["end"] else None)

    def gold_add(self, got, done=False):
        self.GOLD["rows"] = sorted({**dict(self.GOLD["rows"] or []), **got}.items())
        if done:   # saved, so a restart doesn't have to read it all again
            try:
                f = W.HOME.parent / f"{self.key}_results.json"; f.parent.mkdir(parents=True, exist_ok=True); tmp = f.with_suffix(".new")
                tmp.write_text(json.dumps([[t, up, self.GOLD["tick"].get(t, "")] for t, up in self.GOLD["rows"]])); tmp.replace(f)
            except OSError as e: print("Gold results not saved:", type(e).__name__)

    def gold_fetch(self):
        """Every finished 15-minute gold market Kalshi will still give us, newest first. Shown as they come in: when it ended -> 1 for up or 0 for down."""
        got, cursor, had = {}, "", set()
        try:
            if self.GOLD["rows"] is None:
                try:
                    old = json.loads((W.HOME.parent / f"{self.key}_results.json").read_text())
                    self.GOLD["tick"].update({t: k for t, _, k in old}); self.gold_add({t: up for t, up, _ in old}); self.GOLD["full"] = True
                except (OSError, ValueError, TypeError): pass
            had = {t for t, _ in self.GOLD["rows"] or []} if self.GOLD["full"] else set()   # only trust it if we once read all the way back
            for page in range(60):
                q = dict(series_ticker=self.series, status="settled", limit=1000)
                if cursor: q["cursor"] = cursor
                d, _ = W.get(f"{W.KALSHI}/markets?" + urllib.parse.urlencode(q))
                new = {}
                for m in d.get("markets", []):
                    if m.get("result") in ("yes", "no") and m.get("close_time"):
                        t = int(W.when(m["close_time"]).timestamp()); new[t] = int(m["result"] == "yes"); self.GOLD["tick"][t] = m.get("ticker", "")
                got.update(new); self.gold_add(new)
                self.GOLD["note"] = f"{len(self.GOLD['rows']):,} results so far"
                cursor = d.get("cursor") or ""
                if not cursor or not d.get("markets") or new and sum(t in had for t in new) > 0.5 * len(new): break   # we already had the older ones
                time.sleep(0.2)
            self.GOLD.update(at=now(), note="" if self.GOLD["rows"] else f"Kalshi didn't send back any finished {self.key} markets."); self.gold_add({}, True); self.GOLD["full"] = bool(self.GOLD["rows"])
        except (OSError, ValueError, KeyError) as e: self.GOLD.update(note=f"Kalshi stopped answering ({type(e).__name__}{' ' + str(e.code) if hasattr(e, 'code') else ''}). Trying again in a minute.", at=now(), rows=self.GOLD["rows"] or None)
        finally: self.GOLD["busy"] = False

    def gold_start(self):
        if self.GOLD["busy"] or now() - self.GOLD["at"] < 60: return
        self.GOLD.update(busy=True, note="Starting"); threading.Thread(target=self.gold_fetch, daemon=True).start()

    def minutes(self, tick, end):
        """Kalshi's price at the end of each minute of one 15-minute market: [minute, price to sell Up, price to buy Up]."""
        d, _ = W.get(f"{W.KALSHI}/series/{self.series}/markets/{urllib.parse.quote(tick, safe='')}/candlesticks?" + urllib.parse.urlencode(dict(start_ts=end - 900, end_ts=end, period_interval=1)))
        out = []
        for c in d.get("candlesticks") or []:
            i = round((c["end_period_ts"] - end + 900) / 60)
            b, a = (100 * float((c.get(k) or {}).get("close_dollars") or 0) for k in ("yes_bid", "yes_ask"))
            if 0 < i < 15 and 0 < b < a < 100: out.append([i, round(b, 1), round(a, 1)])
        return out

    def gold_minutes(self):
        """Collect the minute-by-minute prices of the newest finished markets. Saved, so each one is only asked for once."""
        f, bad = W.HOME.parent / f"{self.key}_minutes.json", 0
        ONE.acquire()
        def save():
            f.parent.mkdir(parents=True, exist_ok=True); tmp = f.with_suffix(".new"); tmp.write_text(json.dumps(self.GMIN["book"])); tmp.replace(f)
        try:
            if self.GMIN["book"] is None:
                try: self.GMIN["book"] = json.loads(f.read_text())
                except (OSError, ValueError): self.GMIN["book"] = {}
            want = [(t, up) for t, up in reversed(self.GOLD["rows"][-KEEP:]) if str(t) not in self.GMIN["book"] and self.GOLD["tick"].get(t)]
            for n, (t, up) in enumerate(want):
                try: self.GMIN["book"] = {**self.GMIN["book"], str(t): [up, self.minutes(self.GOLD["tick"][t], t)]}
                except (OSError, ValueError, KeyError, TypeError) as e:
                    bad += 1; print("Gold minutes:", type(e).__name__, getattr(e, "code", ""))
                    if bad > 5: break
                    time.sleep(5)
                if n % 50 == 49: save()
                time.sleep(0.25)
            for k in sorted(self.GMIN["book"], key=int)[:-KEEP]: self.GMIN["book"] = {x: v for x, v in self.GMIN["book"].items() if x != k}
            save()
        except OSError as e: print("Gold minutes:", type(e).__name__)
        finally: self.GMIN.update(busy=False, at=now()); ONE.release()

    def gold_bars(self):
        """How often the side Kalshi's price leaned to ended up winning, by how far into the 15 minutes it was. And what betting it would have made."""
        out, book = [], list((self.GMIN["book"] or {}).values())
        for m in MARKS:
            n = k = 0; cents = 0.0
            for up, line in book:
                here = [x for x in line if m - 2 < x[0] <= m]     # that minute, or the one before if nothing changed
                if not here or here[-1][1] + here[-1][2] == 100: continue
                _, b, a = here[-1]; say = b + a > 100; cost = a if say else 100 - b
                n += 1; k += say == bool(up); cents += 100 * (say == bool(up)) - cost - W.fee(cost)
            out.append(dict(m=m, n=n, right=round(100 * k / n) if n >= 50 else None, cents=round(cents / n, 1) if n >= 50 else None))
        return out

    def gold_check(self):
        """Ask Kalshi for the 15 minutes going on now and the last few results. It's free, and never more than once every 4 seconds."""
        with self.GLOCK:
            if now() - self.GLIVE["at"] < 4: return
            self.GLIVE["at"] = now()
            d, _ = W.get(f"{W.KALSHI}/markets?" + urllib.parse.urlencode(dict(series_ticker=self.series, min_close_ts=int(now()) - 4 * 3600, limit=1000)))
            t, new, live, soon = now(), {}, None, {}
            for m in d.get("markets", []):
                end = W.when(m["close_time"]).timestamp()
                if m.get("result") in ("yes", "no"): new[int(end)] = int(m["result"] == "yes"); self.GOLD["tick"][int(end)] = m.get("ticker", "")
                elif end <= t:   # just ended, not official yet. Go with whichever side the last price leaned to until the real result comes in
                    p = 100 * float(m.get("last_price_dollars") or 0)
                    if self.GLIVE["end"] == int(end) and self.GLIVE["line"] and self.GLIVE["line"][-1][0] > 780: p = self.GLIVE["line"][-1][1]   # what we saw ourselves near the end
                    if int(end) in self.GLIVE["soon"]: soon[int(end)] = self.GLIVE["soon"][int(end)]
                    elif 0 < p < 100 and p != 50: soon[int(end)] = int(p > 50)
                elif t < end <= t + 960 and (live is None or end < live["end"]):
                    bid, up, down = (100 * float(m.get(k) or 0) for k in ("yes_bid_dollars", "yes_ask_dollars", "no_ask_dollars"))
                    if not down and bid: down = 100 - bid
                    ok = bid and 1 <= up <= 99
                    live = dict(end=int(end), tick=m.get("ticker", ""), up=round(up) if ok else None, down=round(down) if ok and 1 <= down <= 99 else None, mid=round((bid + up) / 2, 1) if ok else None)
            if live:   # the line on the chart. A new 15 minutes starts by asking Kalshi for the part we missed
                if self.GLIVE["end"] != live["end"]:
                    try: line = [[60 * i, round((b + a) / 2, 1)] for i, b, a in self.minutes(live["tick"], live["end"])]
                    except (OSError, ValueError, KeyError, TypeError): line = []
                    self.GLIVE.update(end=live["end"], line=line)
                sec = round(t - live["end"] + 900)
                if live["mid"] is not None and sec >= 0: self.GLIVE["line"] = [x for x in self.GLIVE["line"] if x[0] < sec][-400:] + [[sec, live["mid"]]]
            self.GLIVE.update(now=live, ok=t, soon=soon)
            if self.GOLD["rows"] and new: self.GOLD["rows"] = sorted({**dict(self.GOLD["rows"]), **new}.items())

    def gold_book(self):
        if self.GLOG["book"] is None:
            try: self.GLOG["book"] = json.loads((W.HOME.parent / f"{self.key}_log.json").read_text())
            except FileNotFoundError: self.GLOG["book"] = {}
            except (OSError, ValueError) as e: print("Gold record not readable:", type(e).__name__); return None   # never write over a record we couldn't read
        return self.GLOG["book"]

    def gold_track(self, d):
        """Write down each pick once, then mark it right or wrong when Kalshi makes the result official. Nothing is ever taken out."""
        with self.GLOG["lock"]:
            book, new = self.gold_book(), False
            if book is None: return
            live, res = d.get("live"), dict(self.GOLD["rows"] or [])
            if live and d.get("guess"):
                sec, one = d["t"] - live["end"] + 900, book.get(str(live["end"]), {})
                for name, a, b in LOCKS:
                    if a <= sec <= b and name not in one:
                        say = gold_pick(live, d["guess"])
                        if say is not None: one[name] = [say, live["up"] if say else live["down"]]; book[str(live["end"])] = one; new = True
            for k in list(book)[-200:]:
                if "up" not in book[k] and int(k) in res: book[k]["up"] = res[int(k)]; new = True
            if new:
                f = W.HOME.parent / f"{self.key}_log.json"; f.parent.mkdir(parents=True, exist_ok=True)
                tmp = f.with_suffix(".new"); tmp.write_text(json.dumps(book)); tmp.replace(f)

    def gold_score(self):
        with self.GLOG["lock"]: done = [(int(k), v) for k, v in (self.gold_book() or {}).items() if "up" in v]
        out = {}
        for name, _, _ in LOCKS:
            got = [(v[name][0] == v["up"], v[name][1]) for _, v in done if name in v]
            paid_for = [(ok, c) for ok, c in got if c]
            out[name] = dict(right=sum(ok for ok, _ in got), wrong=sum(not ok for ok, _ in got),
                             cents=round(sum(100 * ok - c - W.fee(c) for ok, c in paid_for) / len(paid_for), 1) if len(paid_for) >= 20 else None)
        out["since"] = min((t for t, _ in done), default=None)
        out["last"] = [[t, *[int(v[n][0] == v["up"]) if n in v else None for n in ("first", "late")]] for t, v in sorted(done) if "first" in v or "late" in v][-8:][::-1]
        return out

    def gold_json(self):
        if self.GOLD["rows"] is None: self.gold_start()
        try: self.gold_check()
        except (OSError, ValueError, KeyError, TypeError) as e: print("Gold check failed:", type(e).__name__)
        rows, t = self.GOLD["rows"], now()
        if not rows or len(rows) < 200:
            return dict(t=t, wait=self.GOLD["note"] if not self.GOLD["busy"] and self.GOLD["note"] else "Getting past results from Kalshi." if self.GOLD["busy"] or not rows else "Kalshi didn't send enough past results yet.")
        if t - self.GLIVE["ok"] > 60: return dict(t=t, wait="Can't reach Kalshi right now. Trying again.")
        live = self.GLIVE["now"]
        if live and live["end"] <= t: live = None
        if live and live["end"] - 900 - rows[-1][0] > 4 * 3600 and not self.GOLD["busy"] and t - self.GOLD["at"] > 3600: self.gold_start()   # we missed some, get them all again
        if not self.GMIN["busy"] and not self.GOLD["busy"] and t - self.GMIN["at"] > 600: self.GMIN["busy"] = True; threading.Thread(target=self.gold_minutes, daemon=True).start()
        full = sorted({**self.GLIVE["soon"], **dict(rows)}.items())
        return dict(t=t, live=live, line=self.GLIVE["line"] if live else [], bars=self.gold_bars(), score=self.gold_score(), last=[u for _, u in full[-8:]], early=bool(live) and live["end"] - 900 in self.GLIVE["soon"] and live["end"] - 900 not in dict(rows), guess=gold_guess(full, live and live["end"]))


MARKETS = {k: Market(k, *x) for k, x in dict(gold=("KXGOLD15M", "Gold", "gold"), silver=("KXSILVER15M", "Silver", "silver"), oil=("KXWTI15M", "Oil", "oil"),
    sp=("KXINX15M", "S&P 500", "the S&P 500"), gas=("KXNATGAS15M", "Natural gas", "natural gas"), copper=("KXCOPPER15M", "Copper", "copper")).items()}
GOLD, GLIVE, GMIN, GLOG = (getattr(MARKETS["gold"], x) for x in ("GOLD", "GLIVE", "GMIN", "GLOG"))
gold_fetch, gold_json, gold_score = MARKETS["gold"].gold_fetch, MARKETS["gold"].gold_json, MARKETS["gold"].gold_score


def gold_watch(m, late=0):
    time.sleep(late)   # so they don't all ask Kalshi at once when the site starts
    while True:
        try:
            d = m.gold_json(); m.gold_track(d)
            m.sum = (d["live"]["end"], gold_pick(d["live"], d["guess"])) if d.get("live") else None
        except Exception as e: print(m.key, "tracker:", type(e).__name__)
        time.sleep(15)


DOTF = {"0": "01110100011001110101110011000101110", "1": "00100011000010000100001000010001110", "2": "01110100010000100110010001000011111", "3": "11110000010000101110000010000111110", "4": "00010001100101010010111110001000010", "5": "11111100001111000001000011000101110", "6": "01110100001111010001100011000101110", "7": "11111000010001000100010000100001000", "8": "01110100011000101110100011000101110", "9": "01110100011000101111000010000101110", "R": "11110100011000111110101001001010001", "I": "01110001000010000100001000010001110", "G": "01110100011000010111100011000101110", "H": "10001100011000111111100011000110001", "T": "11111001000010000100001000010000100", "W": "10001100011000110101101011101110001", "O": "01110100011000110001100011000101110", "N": "10001110011010110011100011000110001"}
UI = """<script>
var DF=""" + json.dumps(DOTF) + """;
function dots(t,s){var x=0,o="";t.split("").forEach(function(c){if(c==":"){[2,4].forEach(function(y){o+='<circle cx="'+(x+.5)*s+'" cy="'+(y+.5)*s+'" r="'+s*.42+'"/>'});x+=2;return}(DF[c]||"").split("").forEach(function(v,i){if(v=="1")o+='<circle cx="'+(x+i%5+.5)*s+'" cy="'+((i/5|0)+.5)*s+'" r="'+s*.42+'"/>'});x+=6});return'<svg width="'+(x-1)*s+'" height="'+7*s+'" aria-hidden="true">'+o+"</svg>"}
function roll(e,t){var n=e.children.length==t.length,k=t.replace(/[0-9]/g,"0");if(!n||e.dataset.k!=k){e.dataset.k=k;e.innerHTML=t.split("").map(function(c){return/[0-9]/.test(c)?'<s class="d"><u>'+"0123456789".split("").map(function(i){return"<i>"+i+"</i>"}).join("")+"</u></s>":'<s class="'+(/[:.,]/.test(c)?"n":c=="%"?"w":"")+'">'+c+"</s>"}).join("")}t.split("").forEach(function(c,i){if(/[0-9]/.test(c))e.children[i].firstChild.style.transform="translateY(-"+c+"em)"});e.setAttribute("role","img");e.setAttribute("aria-label",t)}
function usd(n){return"$"+(n>=100||Math.abs(n-Math.round(n))<.005?Math.round(n).toLocaleString("en-US"):n.toFixed(2))}
// what a live parlay is worth right now, next to what they're offering for it
function cashout(pay,offer,ps){var p=ps.reduce(function(a,b){return a*b/100},1),w=pay*p,d=offer-w,c="",t;
 if(offer>=pay)t="That's as much as it pays if it hits. Check your numbers.";
 else if(d>w*.03){t="Good offer. "+usd(d)+" more than it's worth.";c="hi"}
 else if(d>=-w*.03){t="That's a fair offer.";c="hi"}
 else{t=(d>-w*.1?"A little low. ":"Low offer. ")+usd(-d)+" less than it's worth.";c="lo"}
 var h=Math.round(p*100);return{w:w,t:t,c:c,r:(p<.01?"Less than 1 time in 100":"About "+h+(h==1?" time":" times")+" in 100")+" you'd get "+usd(pay)+". The rest of the time you'd get nothing."}}
function showcash(b,x){roll(b.querySelector(".num"),x?usd(x.w):"$0");var v=b.querySelector(".v");v.className="v "+(x?x.c:"");v.textContent=x?x.t:"Fill in the boxes and we'll check it.";b.querySelector(".odds").textContent=x?x.r:""}
</script>"""
CASH_RES = '<div class="res" aria-live="polite"><p>Worth right now, about</p><div class="num" style="margin-top:6px">$0</div><p class="v"></p><p class="odds"></p></div>'


GOLD_CSS = """<style>[hidden]{display:none!important}main{padding-top:0}.m nav a[aria-current]{color:var(--a)}.gr{color:var(--mut);font-size:16px}main h2,main h2:not(:first-child){font-size:25px;margin:56px 0 14px}.up{color:var(--ok)}.dn{color:var(--no)}header h1{font-size:18px;letter-spacing:-.01em;margin:28px 0 0;line-height:1.35}
.mk{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:20px 0 0}.mk button{font:inherit;color:inherit;background:none;border:1px solid rgba(255,240,255,.3);border-radius:20px;min-height:60px;padding:7px 4px;cursor:pointer;line-height:1.3;font-size:16px}.mk b,.mk span{display:block}.mk span{font-size:14px;font-weight:700;color:var(--mut)}.mk [aria-pressed=true]{background:#fff;color:var(--on);border-color:#fff}.mk [aria-pressed=true] span{color:#6b5479}
.top2{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;margin-top:6px}#num{font-size:clamp(96px,30vw,150px);letter-spacing:-.02em;margin-left:-4px}.ck{text-align:right;padding-bottom:12px;color:var(--a)}.ck svg{margin-left:auto}.ck p{color:var(--mut);font-size:15px;margin-top:7px}#svg{display:block;width:100vw;max-width:none;margin:22px 0 0 calc(50% - 50vw);height:auto;max-height:340px;overflow:visible}.say{margin-top:22px}.big{display:inline;font-size:38px;font-weight:700;letter-spacing:-.04em;line-height:1.1;margin-right:12px}#st{display:inline-block;padding:4px 14px;border-radius:999px;font-weight:700;font-size:15px;vertical-align:7px}.s0{background:var(--trk)}.s1{border:1px solid var(--ink)}.s2{background:var(--a);color:var(--on)}#ch{font-size:20px;font-weight:700;margin-top:10px}
.tick{margin-top:52px;padding:0}.tick>div{padding:20px}.tick .rw{display:flex;justify-content:space-between;gap:14px;align-items:flex-end}.tick .t2{border-top:2px dashed var(--line);margin:0 20px;padding:20px 0;display:flex;justify-content:space-between;align-items:center;gap:14px}.tick .bg{font-size:31px;font-weight:700;letter-spacing:-.035em;line-height:1.2}.tick button{font:inherit;font-weight:700;border:0;border-radius:999px;background:#fff;color:var(--on);min-height:46px;padding:0 20px;cursor:pointer}
.g,.k div{background:var(--card);border:1px solid var(--line);border-radius:22px}.g{padding:18px 20px;margin-bottom:12px}.g p{margin:0;max-width:none}.k{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}.k div{padding:12px 16px;display:flex;justify-content:space-between;align-items:center;font-weight:700}.k b,.n2 b{font-family:"Roboto Condensed",Roboto,sans-serif;font-stretch:75%;font-weight:600;line-height:1}.k b{font-size:32px}
.b{display:grid;grid-template-columns:84px 1fr 56px;gap:12px;align-items:center;margin:0 0 14px;font-weight:700}.b s{display:block;height:10px;border-radius:9px;background:var(--trk);position:relative;overflow:hidden}.b s u{position:absolute;inset:0 auto 0 0;background:var(--a)}.b s i{position:absolute;left:50%;top:0;bottom:0;border-left:2px dashed var(--bg)}.b span:last-child{text-align:right}
.sc .n2{display:flex;gap:26px;font-size:19px;font-weight:700;margin:6px 0 8px;align-items:baseline}.n2 b{font-size:50px}#rl li{display:grid;grid-template-columns:1fr 62px 84px;gap:10px;align-items:center;font-size:16px;padding:11px 0}#rl li>:last-child{text-align:right}.row{display:flex;gap:7px;margin:0 0 12px}.row i{font-style:normal;width:34px;height:34px;border-radius:50%;display:grid;place-items:center;font-size:13px;background:var(--card);border:1px solid var(--line)}@media(min-width:860px){.mk{grid-template-columns:repeat(6,1fr)}#svg{width:100%;margin-left:0}}</style>"""
GOLD_JS = """<script>
var N=@@N@@,M=new URLSearchParams(location.search).get("m"),$=function(i){return document.getElementById(i)},end=0,off=0,TK=null,SC=null,NS="http://www.w3.org/2000/svg";if(!N[M])M="gold";
function the(){return N[M][1]}
function name(){[].forEach.call($("mk").children,function(b){b.setAttribute("aria-pressed",b.dataset.m==M)})}
function pills(A){A.forEach(function(x){var s=$("mk").querySelector('[data-m="'+x.m+'"] span');s.textContent=!x.on?"Closed":x.say===1?"Higher":x.say===0?"Lower":"Open"})}
function lbl(w){put("ask",end?"Chance "+the()+" finishes "+w:N[M][0]+", right now")}
$("mk").onclick=function(e){var b=e.target.closest("button");if(!b||b.dataset.m==M)return;M=b.dataset.m;history.replaceState(null,"",M=="gold"?"/gold":"/gold?m="+M);name();end=0;lbl("");$("more").hidden=true;$("svg").textContent="";roll($("num"),"--");put("pn","");big("...","Loading.");clock();load()};
function put(i,t){$(i).textContent=t}
function big(t,why){$("st").hidden=true;put("big",t);put("ch",why)}
function hm(s){return new Date(s*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"})}
function clock(){var s=Math.max(0,Math.round(end-(Date.now()/1000+off)));$("left").innerHTML=end?dots(Math.floor(s/60)+":"+("0"+s%60).slice(-2),4.6):"";put("lt",end?(s?"left":"Next one loading"):"")}
function el(n,a,t,p){var e=document.createElementNS(NS,n);for(var k in a)e.setAttribute(k,a[k]);if(t)e.textContent=t;(p||$("svg")).appendChild(e);return e}
function chart(L,c){var v=$("svg");v.textContent="";if(L.length<2)L=[[0,50]].concat(L);
 var X=function(s){return s/900*390},Y=function(p){return 10+(100-p)*1.4},z=L[L.length-1],P=L.map(function(p){return X(p[0]).toFixed(1)+" "+Y(p[1]).toFixed(1)}).join(" L");
 var g=el("linearGradient",{id:"fd",x1:0,y1:0,x2:0,y2:1},"",el("defs",{}));el("stop",{"stop-color":c,"stop-opacity":.34},"",g);el("stop",{offset:1,"stop-color":c,"stop-opacity":0},"",g);
 el("line",{x1:0,x2:390,y1:Y(50),y2:Y(50),stroke:"#fff","stroke-opacity":.3,"stroke-width":1.5,"stroke-dasharray":"1 7","stroke-linecap":"round"});
 el("path",{d:"M"+P+" L"+X(z[0])+" 160 L"+X(L[0][0])+" 160Z",fill:"url(#fd)"});
 el("path",{d:"M"+P,fill:"none",stroke:c,"stroke-width":2.6,"stroke-linejoin":"round",style:"filter:drop-shadow(0 0 6px "+c+")"});
 el("circle",{cx:X(z[0]),cy:Y(z[1]),r:14,fill:c,opacity:.22});el("circle",{cx:X(z[0]),cy:Y(z[1]),r:5.5,fill:"#fff"});
 el("text",{x:370,y:22,fill:"#cdb9da","font-size":13,"text-anchor":"end"},"Higher");el("text",{x:370,y:156,fill:"#cdb9da","font-size":13,"text-anchor":"end"},"Lower")}
function ticket(t){if(!TK||!t||TK.end!=t.end||TK.m!=M)$("sh").textContent="Share it";TK=t;if(t)t.m=M;$("tk").hidden=!t;if(!t)return;var ok=t.say==t.up,w=function(u){return u?"Higher":"Lower"};put("tt",ok?"Called it.":"Missed it.");put("tn",N[M][0]+", 15 minutes");put("ts",w(t.say));put("tu",w(t.up));put("tm",hm(t.end-900)+" to "+hm(t.end));$("td").innerHTML=dots(ok?"RIGHT":"WRONG",4);$("td").className="dt "+(ok?"up":"dn")}
function draw(d){
 if(d.m!=M)return;off=d.t-Date.now()/1000;pills(d.all);$("more").hidden=!!d.wait;put("pn","");
 if(d.wait){end=0;lbl("");roll($("num"),"--");$("svg").textContent="";big("...",d.wait);return clock()}
 var g=d.guess,L=d.live;end=L?L.end:0;
 var P=L&&L.mid!==null?L.mid:50,F=Math.round(Math.max(P,100-P)),live=F>=60,cost=P>50?L&&L.up:L&&L.down,dn=live&&P<50;
 lbl(dn?"lower":"higher");roll($("num"),L&&L.mid!==null?(dn?F:Math.min(99,Math.max(1,Math.round(P))))+"%":"--");
 if(L)chart(d.line,P>=50?"#ffcb57":"#9adfff");else $("svg").textContent="";
 if(live){big(P>50?"Higher":"Lower","That's the side ahead right now.");
  var gone=15-(end-d.t)/60,q=d.bars.filter(function(b){return b.right!==null&&b.m<=gone}).pop();
  put("pn",(q?"About "+q.m+" minute"+(q.m>1?"s":"")+" in, the side ahead has gone on to win "+q.right+"% of the time. ":"")+(cost?"It costs "+cost+"\u00A2 and pays $1 if it's right. Likely doesn't mean cheap. ":"")+"The call can change as the price moves.")}
 else if(!L)big("Closed","No 15-minute round is open for "+the()+" right now.");
 else if(!g.ready)big("...","Waiting for the last result to come in.");
 else if(g.say===null)big("No call","This hasn't happened enough times before.");
 else{var w=g.pattern.map(function(u){return u?"up":"down"}).join(", "),T=the().charAt(0).toUpperCase()+the().slice(1);
  if(g.say===0.5)big("Even","After "+w+", "+the()+" went up exactly half the time.");
  else big(g.say?"Higher":"Lower","After "+w+", "+the()+" went "+(g.say?"up ":"down ")+g.pct+"% of the time.")}
 if(!live&&L&&g.n)put("pn",(d.early&&g.ready?"Early call. It could change when the last result is official. ":"")+"These early calls were right "+g.right+"% of the time over "+g.n.toLocaleString()+" past tries, and "+g.hits.reduce(function(a,b){return a+b},0)+" of the last "+g.hits.length+". "+(g.beat?"That's enough to beat the fee so far.":"You need about 52% to break even, so this is close to a coin flip."));
 if(live||L&&g.ready&&g.say!==null&&g.say!==0.5){$("st").hidden=false;$("st").className=F>=80?"s2":live?"s1":"s0";put("st",F>=80?"Strong":live?"Leaning":"Toss-up")}
 $("kal").hidden=!L||L.mid===null;put("ku",L&&L.up?L.up+"\u00A2":"-");put("kd",L&&L.down?L.down+"\u00A2":"-");
 var R=d.score,f=R.first,z=R.late,n=f.right+f.wrong+z.right+z.wrong,pc=function(x){return Math.round(100*x.right/(x.right+x.wrong))},mo=function(x){return x.cents===null?"":" Betting every one would have "+(x.cents>=0?"made":"lost")+" about "+Math.abs(x.cents)+"\u00A2 each after the fee."};SC=z;ticket(d.tk);
 $("none").hidden=n>0;$("rec").hidden=!n;
 if(n){put("ry",f.right);put("rn",f.wrong);put("ly",z.right);put("ln",z.wrong);
  var say=function(x){return x.right+x.wrong?"Right "+pc(x)+"% of the time."+mo(x):"Nothing yet."};put("r2",say(z));put("rt",say(f));
  put("r3","Counting since "+new Date(R.since*1000).toLocaleDateString([],{month:"short",day:"numeric"})+". We count every call, and past results don't promise future ones.");
  var l=$("rl");l.textContent="";[["Time","Early","5 min left"]].concat(R.last).forEach(function(x,k){var i=document.createElement("li");[k?hm(x[0]-900)+" to "+hm(x[0]):x[0],x[1],x[2]].forEach(function(v,j){var e=document.createElement(j&&k?"b":"span");e.textContent=!k||!j?v:v===null?"-":v?"Right":"Wrong";e.className=!k?"gr":j&&v!==null?(v?"up":"dn"):"";i.appendChild(e)});l.appendChild(i)})}
 var B=$("bars"),ok=d.bars.filter(function(b){return b.right!==null});B.textContent="";
 ok.forEach(function(b){var r=document.createElement("div"),a=document.createElement("span"),s=document.createElement("s"),f=document.createElement("u"),i=document.createElement("i"),z=document.createElement("span");
  r.className="b";a.textContent=b.m+" min in";f.style.width=b.right+"%";z.textContent=b.right+"%";s.appendChild(f);s.appendChild(i);r.appendChild(a);r.appendChild(s);r.appendChild(z);B.appendChild(r)});
 put("bn",ok.length?"From the last "+ok[0].n.toLocaleString()+" finished rounds. The dashed line is a coin flip.":"Counting past rounds. This can take a while the first time.");
 var t=d.bars[2];$("m").hidden=t.cents===null;if(t.cents!==null)put("mt","Betting on whichever side Kalshi liked 10 minutes in would have "+(t.cents>=0?"made":"lost")+" about "+Math.abs(t.cents)+"\u00A2 a contract, after Kalshi's fee.");
 var r=$("last");r.textContent="";d.last.forEach(function(u){var i=document.createElement("i");i.className=u?"up":"dn";i.textContent=u?"\u25B2":"\u25BC";i.setAttribute("aria-label",u?"up":"down");r.appendChild(i)});
 clock()}
$("sh").onclick=async function(){var t=TK,b=this;if(!t)return;var c=document.createElement("canvas"),x=c.getContext("2d"),W=1080,H=1350,ok=t.say==t.up,col=ok?"#ffcb57":"#9adfff",w=function(u){return u?"Higher":"Lower"};c.width=W;c.height=H;if(document.fonts)await document.fonts.ready;
 var T=function(s,X,Y,z,k,a,f){x.font=(f||"700 "+z+'px "DM Sans", sans-serif');x.fillStyle=k;x.textAlign=a||"left";x.fillText(s,X,Y)},gr=function(a,b,A){var g=x.createRadialGradient(a,b,0,a,b,760);g.addColorStop(0,A);g.addColorStop(1,"rgba(31,14,46,0)");x.fillStyle=g;x.fillRect(0,0,W,H)};
 x.fillStyle="#1f0e2e";x.fillRect(0,0,W,H);gr(40,-60,"rgba(255,157,126,.9)");gr(1060,-80,"rgba(143,208,255,.85)");
 T(ok?"Called it.":"Missed it.",80,250,120,"#fff");T(N[M][0]+", 15 minutes",80,322,42,"#eadcf3");
 var g=x.createLinearGradient(80,400,1000,1100);["#ffcb57","#ff8f9f","#b48cff","#8fe3ff","#ffe9b0"].forEach(function(k,i){g.addColorStop(i/4,k)});x.beginPath();x.roundRect(80,400,920,640,60);x.fillStyle="rgba(36,17,54,.9)";x.fill();x.strokeStyle=g;x.lineWidth=5;x.stroke();
 T("Our call",140,490,38,"#cdb9da");T(w(t.say),140,580,86,"#fff");T("Finished",940,490,38,"#cdb9da","right");T(w(t.up),940,580,86,"#fff","right");T(hm(t.end-900)+" to "+hm(t.end),140,660,38,"#cdb9da");
 x.setLineDash([16,14]);x.strokeStyle="rgba(240,215,255,.3)";x.lineWidth=4;x.beginPath();x.moveTo(140,720);x.lineTo(940,720);x.stroke();x.setLineDash([]);
 x.fillStyle=col;var q=ok?"RIGHT":"WRONG",z=26,X0=540-(29*z)/2;q.split("").forEach(function(ch,i){DF[ch].split("").forEach(function(v,k){if(v=="1"){x.beginPath();x.arc(X0+(i*6+k%5+.5)*z,780+((k/5|0)+.5)*z,z*.42,0,7);x.fill()}})});
 if(SC)T(SC.right+" right, "+SC.wrong+" wrong with 5 minutes left",80,1130,42,"#fff");T("Worth It?",80,1240,54,"#fff",0,'800 54px Montserrat, sans-serif');T(location.host,1000,1240,38,"#eadcf3","right");T("Info only. 21+. Being right isn't the same as making money.",80,1296,30,"#cdb9da");
 c.toBlob(async function(B){var f=new File([B],"worth-it-call.png",{type:"image/png"});try{if(navigator.canShare&&navigator.canShare({files:[f]}))return await navigator.share({files:[f]});var a=document.createElement("a");a.href=URL.createObjectURL(B);a.download=f.name;a.click();b.textContent="Saved"}catch(e){if(e.name!="AbortError")b.textContent="Try a screenshot"}},"image/png")};
function load(){fetch("/gold.json?m="+M).then(function(r){if(!r.ok)throw 0;return r.json()}).then(draw).catch(function(){end=0;$("more").hidden=true;put("pn","");lbl("");big("...","Lost connection. Trying again.");clock()})}
name();lbl("");roll($("num"),"--");load();setTimeout(load,2500);setInterval(load,5000);setInterval(clock,1000);
</script>"""

GOLD_LINK = '<a href="/gold" onclick="event.stopPropagation()">15-minute calls</a>'   # first in the members' menu
CASH_LINK = '<a href="/cash" onclick="event.stopPropagation()">Cash out checker</a>'
GOLD_CARD = '<a class="gcard" href="/gold"><span><b>Higher or lower?</b>Gold, silver, oil, stocks and more</span><i>See it</i></a>'
CASH_CARD = '<a class="gcard" href="/cash"><span><b>Should I cash out?</b>Check if the offer is fair</span><i>Check it</i></a>'


def with_gold(page, show, base=BASE):
    page = re.sub(rb'const LIVE_AT="[^"]*";', b'const LIVE_AT="' + base.encode() + b'";', page, count=1)   # live prices have to come from the same address the person is on
    spot, top = b'<a href="#deals">Good deals</a>', b'<section id="t-deals">'
    page = page.replace(b'<span class="logo">Worth It?</span>', b'<span class="logo">Worth It<em style="font-style:normal">?</em></span>', 1)
    i = page.rfind(b"async function pic(")   # the picture people can share uses the same colors
    if i > 0:
        end = page.find(b"</script>", i); art = page[i:end]
        for old, new in ((b"#17130a", b"@ink"), (b"#17120a", b"@ink"), (b"#ffd91a", b"#1f0e2e"), (b"#d6001c", b"#ffcb57"), (b"#fff", b"#38204c"), (b"@ink", b"#fbf5ff"), (b"Archivo", b"Montserrat")): art = art.replace(old, new)
        page = page[:i] + art.replace(b'SIM.R[i]?"#ffcb57":"#fbf5ff"', b'SIM.R[i]?"#ffcb57":"#59406b"').replace(b'x.fillStyle="#38204c";F(900,58)', b'x.fillStyle="#230f33";F(900,58)') + page[end:]
    page = page.replace(b"</head>", (ICON_TAGS + POLISH).encode() + b"</head>", 1)
    return page.replace(spot, ((GOLD_LINK if show else "") + CASH_LINK).encode() + spot, 1).replace(top, top + ((GOLD_CARD if show else "") + CASH_CARD).encode(), 1)


MENU = (("/gold", "15-minute calls"), ("/cash", "Cash out checker"), ("/app#deals", "Good deals"), ("/app#dogs", "Underdogs"), ("/app#games", "All games"), ("/app#parlays", "Parlays"), ("/app#results", "Results"), ("/app#help", "How it works"), ("/app#pro", "Account"))


def member_top(here, show=True):
    links = "".join(f'<a href="{u}"{" aria-current=page" if u == here else ""}>{t}</a>' for u, t in MENU if show or u != "/gold")
    return f'''<header><div class="w"><div class="top"><a class="logo" href="{"/gold" if show else "/app"}" style="text-decoration:none">Worth It<em>?</em></a><details class="m"><summary aria-label="Menu"><svg width="26" height="14" viewBox="0 0 26 14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><path d="M2 2h22M9 12h15"/></svg></summary><nav>{links}</nav></details></div>'''


def gold_live(mine=True):
    names = json.dumps({k: [m.name, m.the] for k, m in MARKETS.items()}).replace("<", "\\u003c")
    return HEAD + GOLD_CSS + member_top("/gold") + '<div class="mk" id="mk" role="group" aria-label="Pick one">' + "".join(f'<button data-m="{k}" aria-pressed="{str(k == "gold").lower()}"><b>{html.escape(m.name)}</b><span>...</span></button>' for k, m in MARKETS.items()) + """</div><h1 id="ask">Gold, right now</h1></div></header>
<main class="w"><div class="top2"><div class="num" id="num">--</div><div class="ck"><div class="dt" id="left"></div><p id="lt"></p></div></div><svg id="svg" viewBox="0 0 390 162" role="img" aria-label="How the chance of finishing higher has moved this round"></svg>
<div class="say"><div class="big" id="big">...</div><span id="st" hidden></span><p id="ch">Loading.</p><p class="gr" id="pn" style="margin-top:8px"></p></div>
<div id="more" hidden><div class="holo tick" id="tk" hidden><div><div class="rw" style="align-items:center"><b class="bg" id="tt"></b><span class="gr" id="tn"></span></div><div class="rw" style="margin-top:18px"><div><p class="gr">Our call</p><b class="bg" id="ts"></b></div><div style="text-align:right"><p class="gr">Finished</p><b class="bg" id="tu"></b></div></div><p class="gr" id="tm" style="margin-top:8px"></p></div><div class="t2"><div class="dt" id="td"></div><button id="sh">Share it</button></div></div>
<h2>Our record</h2><div id="none" class="gr">Counting starts now. The first one shows up after the next round finishes.</div><div id="rec"><div class="g sc"><p><b>With 5 minutes left</b></p><p class="n2"><span class="up"><b id="ly">0</b> right</span><span class="dn"><b id="ln">0</b> wrong</span></p><p class="gr" id="r2"></p></div><div class="g sc"><p><b>Early call</b> <span class="gr">1 minute in</span></p><p class="n2"><span class="up"><b id="ry">0</b> right</span><span class="dn"><b id="rn">0</b> wrong</span></p><p class="gr" id="rt"></p></div><p class="gr" id="r3" style="margin-top:12px"></p><ul id="rl"></ul></div><h2>What just happened</h2><div class="row" id="last"></div><p class="gr">The last 8, newest on the right.</p>
<div id="kal"><h2>What it costs on Kalshi</h2><div class="k" id="k"><div>Higher<b class="up" id="ku">-</b></div><div>Lower<b class="dn" id="kd">-</b></div></div></div>
<h2>How often Kalshi's price is right</h2><div id="bars"></div><p class="gr" id="bn"></p>
<div id="m"><h2>Would following Kalshi make money?</h2><p id="mt"></p><p class="gr">Being right a lot isn't the same as making money. The later it gets, the more it costs to bet.</p></div>
</div>
""" + (f'<p class="gr" style="margin-top:30px">{"Members can see this page too." if GOLD_TAB else "Only you can see this page."} <a href="/gold/test">Full test</a></p>' if mine else "") + "</main>" + UI + GOLD_JS.replace("@@N@@", names) + FOOT


# ---------- is that cash out offer any good?
def legs():
    """Every bet we know the chance of right now. Live games first, then ones that haven't started."""
    out = []
    try: games_now = json.loads(state.get("json") or b"{}").get("games", [])
    except ValueError: games_now = []
    for g in games_now:
        both = " vs ".join(t["n"] for t in g["teams"])
        for t in g["teams"]:
            p = t["w"] if t.get("w") is not None else t.get("p")
            if p is not None: out.append(dict(n=f'{t["n"]} to win', g=both, p=round(p, 1), live=1, by="sportsbooks" if t.get("w") is not None else "Kalshi"))
    try: data = json.loads(re.search(rb"const ALL=(\[.*?\]),G=ALL", W.REPORT.read_bytes(), re.S)[1])
    except (OSError, ValueError, TypeError): data = []
    for g in sorted(data, key=lambda g: g["t"]):
        if g["t"] <= now() * 1000: continue
        both = f'{g["teams"][0][0]} vs {g["teams"][0][3]}'
        out += [dict(n=f"{t[0]} to win", g=both, p=round(t[2], 1), live=0, by="sportsbooks") for t in g["teams"]] + [dict(n=x[0], g=both, p=round(x[2], 1), live=0, by="sportsbooks") for x in g.get("lines") or []]
    return [x for x in out if 0 < x["p"] < 100][:600]


def cash_page():
    return HEAD + """<style>header h1{font-size:34px;margin:34px 0 10px}main{padding-top:24px}.leg{border-top:1px solid var(--line);padding:16px 0 18px}.leg select{width:100%;font:inherit;font-weight:700;color:inherit;background:rgba(20,8,32,.45);border:1px solid var(--line);border-radius:16px;min-height:56px;padding:0 12px}.leg option,.leg optgroup{background:#321a47;color:#fbf5ff}.own{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}.own .mo{margin:0}.leg .rm,.add{font:inherit;font-weight:700;background:none;color:inherit;border:0;text-decoration:underline;min-height:44px;padding:0;cursor:pointer}.leg p{font-size:15px;color:var(--mut);margin-top:8px}.add{border:1px solid rgba(255,240,255,.35);border-radius:999px;text-decoration:none;width:100%;min-height:52px}.m nav a[aria-current]{color:var(--a)}[hidden]{display:none!important}main h2:not(:first-child){font-size:24px;margin:48px 0 8px}.cash h3{font-size:18px;margin:26px 0 12px}</style>""" + member_top("/cash", GOLD_TAB) + """<h1>Should I cash out?</h1><p>See if the offer is fair before you tap it.</p></div></header>
<main class="w"><div class="holo cash"><div class="two3"><label>It pays<span class="mo">$<input id="pay" inputmode="decimal" autocomplete="off" placeholder="500"></span></label><label>They're offering<span class="mo">$<input id="off" inputmode="decimal" autocomplete="off" placeholder="300"></span></label></div>
<h3>What still has to hit?</h3><div id="legs"></div><button class="add" id="add">Add another one</button>""" + CASH_RES + """</div>
<h2>How this works</h2><p class="s">We take what it pays and multiply it by the chance that everything left hits. That's what it's worth on average. Leave out the ones that already hit.</p><p class="s" style="margin-top:10px">It's just math, so it can't tell you what will happen, and the choice is yours. If two of your picks are in the same game, they can move together and this will be off.</p></main>""" + UI + """<script>
var D=[],$=function(i){return document.getElementById(i)},num=function(e){return parseFloat(String(e.value).replace(/[$,\\s]/g,""))};
function opts(){var h='<option value="">Pick one</option><option value="own">Type my own</option>',last="";[["Live now",1],["Coming up",0]].forEach(function(k){var A=D.map(function(x,i){return[x,i]}).filter(function(y){return y[0].live==k[1]});A.forEach(function(y){var g=k[0]+": "+y[0].g;if(g!=last){if(last)h+="</optgroup>";h+='<optgroup label="'+esc(g)+'">';last=g}h+='<option value="'+y[1]+'">'+esc(y[0].n)+"</option>"})});return h+(last?"</optgroup>":"")}
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return"&#"+c.charCodeAt()+";"})}
function leg(){var d=document.createElement("div");d.className="leg";d.innerHTML='<select aria-label="Which bet">'+opts()+'</select><div class="own" hidden><span class="mo"><input inputmode="decimal" autocomplete="off" placeholder="70" aria-label="The number"></span><select class="un" aria-label="What the number is"><option value="p">% chance</option><option value="x">x on Kalshi</option></select></div><p hidden></p><button class="rm">Take off</button>';$("legs").appendChild(d);
 d.querySelector("select").onchange=run;d.querySelector(".un").onchange=run;d.querySelector("input").oninput=run;d.querySelector(".rm").onclick=function(){d.remove();if(!$("legs").children.length)leg();run()};run()}
function run(){var ps=[],bad=false,L=[].slice.call($("legs").children);L.forEach(function(d){var v=d.querySelector("select").value,own=v=="own",t=d.querySelector("p"),p=null;d.querySelector(".own").hidden=!own;d.querySelector(".rm").hidden=L.length<2;
  if(own){var n=num(d.querySelector("input")),x=d.querySelector(".un").value=="x";p=x?(n>=1?100/n:null):(n>0&&n<=100?n:null);t.hidden=!x;t.textContent=p&&x?n+"x means about a "+Math.round(p)+"% chance.":"Use the number next to that bet, like 1.44x."}
  else if(v!==""){var o=D[+v];p=o.p;t.hidden=false;t.textContent="About a "+Math.round(p)+"% chance, going by "+(o.by=="Kalshi"?"Kalshi's price.":"the sportsbooks.")}else t.hidden=true;
  if(p)ps.push(p);else bad=true});
 var a=num($("pay")),b=num($("off"));showcash(document.querySelector(".cash"),!bad&&a>0&&b>=0?cashout(a,b,ps):null)}
$("pay").oninput=$("off").oninput=run;$("add").onclick=function(){if($("legs").children.length<10)leg()};leg();
fetch("/legs.json").then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(j){D=j;[].forEach.call($("legs").children,function(d){var s=d.querySelector("select"),v=s.value;s.innerHTML=opts();s.value=v});run()}).catch(function(){});
document.addEventListener("click",function(e){var m=document.querySelector(".m");if(!e.target.closest("summary"))m.open=false});
</script>""" + FOOT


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
LOOK_VARS = ":root{color-scheme:dark;--bg:#1f0e2e;--ink:#fbf5ff;--mut:#cdb9da;--line:rgba(240,215,255,.17);--card:rgba(255,238,255,.065);--solid:#321a47;--a:#ffcb57;--on:#230f33;--c1:#ffcb57;--c2:#b48cff;--c3:#8fe3ff;--ok:#ffcb57;--no:#9adfff;--trk:rgba(240,215,255,.15);--sh:0 30px 90px rgba(0,0,0,.4);--holo:linear-gradient(125deg,#ffcb57,#ff8f9f 28%,#b48cff 55%,#8fe3ff 78%,#ffe9b0)}"
LOOK_FONTS = '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;700;800&family=Montserrat:wght@800&family=Roboto+Condensed:wght@600&display=swap">'
CSS += LOOK_VARS + """.num{display:inline-flex;font-family:"Roboto Condensed",Roboto,sans-serif;font-stretch:75%;font-weight:600;line-height:1;height:1em}.num s{text-decoration:none;display:block;width:.5em;text-align:center}.num s.n{width:.24em}.num s.w{width:.78em}.num .d{overflow:hidden;height:1em;-webkit-mask:linear-gradient(transparent,#000 12%,#000 88%,transparent);mask:linear-gradient(transparent,#000 12%,#000 88%,transparent)}.num .d u{display:block;text-decoration:none;transition:transform .55s cubic-bezier(.2,.8,.2,1)}.num .d i{display:block;font-style:normal;height:1em}.holo{position:relative;border-radius:28px;background:rgba(36,17,54,.88)}.holo::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1.6px;background:var(--holo);-webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none}.dt svg{display:block;fill:currentColor}
.cash{padding:22px 20px}.cash .two3{display:grid;grid-template-columns:1fr 1fr;gap:12px}.cash label{display:block;font-weight:700;font-size:15px}.cash label small{display:block;font-weight:500;font-size:14px;color:var(--mut)}.mo{display:flex;align-items:center;margin-top:7px;border:1px solid var(--line);background:rgba(20,8,32,.45);border-radius:16px;padding:0 14px;min-height:56px;font-weight:700;font-size:20px}.mo:focus-within{border-color:var(--a)}.mo input{all:unset;width:100%;min-width:0;padding-left:4px;font:inherit}.cash input[type=range]{width:100%;accent-color:#ffcb57;height:34px;margin:8px 0 0}.res{border-top:2px dashed var(--line);margin-top:20px;padding-top:20px}.res .num{font-size:74px}.res .v{font-size:23px;font-weight:700;letter-spacing:-.02em;line-height:1.25;margin:10px 0 6px}.res .lo{color:var(--no)}.res .hi{color:var(--a)}.res p{color:var(--mut)}.res .v{color:var(--ink)}.res .v.lo{color:var(--no)}.res .v.hi{color:var(--a)}@media(prefers-reduced-motion:reduce){.num .d u{transition:none}}
body{background:var(--bg);color:var(--ink);font:500 17px/1.55 "DM Sans",system-ui,sans-serif;overflow-x:hidden}h1,h2{font-family:"DM Sans",sans-serif;font-weight:700;letter-spacing:-.035em}.s,.price{color:var(--mut);font-size:15px}a{color:inherit}:focus-visible{outline-color:var(--a)}p{margin:0}
.sky{position:absolute;inset:0 0 auto;height:620px;pointer-events:none;z-index:-1;background:radial-gradient(520px 300px at 8% -40px,rgba(255,157,126,.85),transparent 72%),radial-gradient(520px 320px at 100% -60px,rgba(143,208,255,.8),transparent 72%),linear-gradient(rgba(122,60,130,.75),rgba(72,34,92,.55) 220px,transparent 520px)}.sky i{display:none}
header{background:none;padding:14px 0 0}.top{background:var(--card);-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);border:1px solid var(--line);border-radius:999px;padding:0 18px 0 22px;min-height:60px;z-index:9}.logo{background:none;color:inherit;padding:0;font:800 17px/1 Montserrat,sans-serif;letter-spacing:-.04em}.logo em{font-style:normal;color:inherit}.m nav{top:70px;background:var(--solid);border-color:var(--line);border-radius:24px;padding:8px 22px}.m nav a{border-color:var(--line)}
.go{border-radius:999px;background:#fff;color:var(--on);font-weight:800;min-height:58px;font-size:18px;padding:0 30px}.go:hover{background:#f1e6f8}.box{background:var(--card);border-color:var(--line)}li{border-color:var(--line)}footer{border-color:var(--line);color:var(--mut)}footer p{margin:0 0 12px}header p{color:var(--mut)}header h1{font-size:clamp(31px,8.4vw,52px);line-height:1.1;margin:44px 0 16px}header h1+p{margin-bottom:22px}#checkout{background:#fff;color:#0a1033;color-scheme:light;border-radius:26px;padding:10px;overflow:hidden}#checkout:empty{background:none;padding:0}
"""
SKY = '<div class="sky"><i></i><i></i></div>'
# the same look for the members' page, laid over the page website.py draws
POLISH = LOOK_FONTS + "<style>" + LOOK_VARS + """
:root{--y:#ffcb57;--red:#9adfff;--paper:#28133b;--soft:#cdb9da;--tan:rgba(240,215,255,.16)}body{background:radial-gradient(560px 300px at 6% -20px,rgba(255,157,126,.8),transparent 72%),radial-gradient(560px 320px at 100% -40px,rgba(143,208,255,.75),transparent 72%),linear-gradient(rgba(122,60,130,.75),rgba(72,34,92,.55) 220px,transparent 520px),var(--bg);background-repeat:no-repeat;color:var(--ink);font:500 17px/1.5 "DM Sans",system-ui,sans-serif;-webkit-font-smoothing:antialiased}h1,h2,h3{font-family:"DM Sans",sans-serif;font-weight:700}.big,.lv .sc{font-family:"Roboto Condensed",Roboto,sans-serif!important;font-weight:600!important;font-stretch:75%!important;letter-spacing:0!important}h1,h2,h3{font-stretch:100%;letter-spacing:-.035em}h2{font-size:clamp(26px,6.6vw,38px);line-height:1.15}.pr .big{font-size:58px}.v .big{font-size:32px}.gcard+section h2,.gcard~h2,.gcard~.how,.gcard~#live{margin-top:26px}main section>h2+p:not([style]){margin-top:6px}.s{color:var(--mut)}a{color:inherit}:focus-visible{outline-color:var(--a)}
header{background:rgba(58,28,76,.8);-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}.logo{background:none;color:inherit;padding:0;border-radius:0;transform:none;font:800 18px/1 Montserrat,sans-serif;letter-spacing:-.04em}#mb,#mb:hover{border:0;background:none}#mb svg path{stroke-width:3}#menu{background:var(--solid);border-bottom:1px solid var(--line);box-shadow:0 24px 50px rgba(0,0,0,.5)}#menu a{color:var(--ink);font-size:18px;font-weight:700;min-height:52px;border-top:1px solid var(--line)}#menu a:first-child{border-top:0}#menu [aria-current]::before{background:var(--a)}
button,select,input[type=search]{border:1px solid rgba(240,215,255,.32);background:rgba(255,238,255,.1);color:inherit}button{border-radius:999px}select,input[type=search]{border-radius:14px;background:var(--solid)}option{background:var(--solid);color:var(--ink)}::placeholder{color:var(--mut)}.sty button,.dgs button{border-radius:18px}
.how,.near,.rec,.plan,.plan.pp,.nextl,.key,.g,.lv,.sim,.wait,.case,#join{background:rgba(255,238,255,.08);border:1px solid var(--line);border-radius:22px}#join{background:var(--solid);color:var(--ink)}.g.on{border-color:rgba(255,203,87,.55)}.t{border:1px solid var(--line);border-radius:18px;background:rgba(20,8,32,.4)}.top,.near button{background:none;border:0;border-radius:0}
.near button,.t li,.rec li,.hl li,#log li,.old li,.plan li,.ln li,.lv .tm,.why,details{border-style:solid;border-color:var(--line);border-left:0;border-right:0}.near button,.t li,.plan li,.ln li,.lv .tm,.why,details{border-width:1px 0 0}.rec li,.hl li,#log li,.old li{border-width:0 0 1px}.near button:first-child,.t li:first-child,.plan li:first-child,.ln li:first-child{border-top:0}
.how li::before,.arr,.new,.add.in,#bar button,.lv .news,.run,.sports [aria-pressed=true],.sty [aria-pressed=true],.dgs [aria-pressed=true],.seg3 [aria-pressed=true]{background:var(--a);border-color:var(--a);color:var(--on)}.how li::before{font-weight:800}.sty [aria-pressed=true] *{color:inherit}.go{border-radius:999px;background:#fff;color:var(--on)}.x{align-self:center;height:44px}.gcard{display:flex;justify-content:space-between;align-items:center;gap:14px;text-decoration:none;border:1px solid rgba(255,203,87,.5);background:linear-gradient(110deg,rgba(255,157,126,.3),rgba(143,208,255,.26));border-radius:22px;padding:15px 18px;margin-bottom:12px;line-height:1.35}.gcard b{display:block;font-size:20px;letter-spacing:-.02em}.gcard i{flex:none;font-style:normal;font-weight:800;background:#fff;color:var(--on);border-radius:999px;padding:10px 16px}.jump button{background:rgba(255,203,87,.1);border-color:rgba(255,203,87,.5)}.act .m{background:var(--ink);color:var(--bg)}
.good{background:var(--a);color:var(--on)}.good .s{color:inherit}.fair{background:rgba(240,215,255,.2);color:var(--ink)}.bad{background:rgba(154,223,255,.16);color:#bfeaff}.check{background:#7d4fd6;color:#fff}.chip{border-radius:999px;padding:4px 12px}.w1{color:var(--ok)}
#fresh,#fresh.calm{background:#6d3480;color:#fff}#fresh button{background:#fff;color:#230f33}#bar{background:var(--solid);border-top:1px solid var(--line);color:var(--ink)}.pro{background:rgba(255,238,255,.1);color:var(--ink);border:1px solid var(--line)}.note{background:rgba(255,203,87,.12);border:1px solid rgba(255,203,87,.35);border-radius:14px}.hot,.dot{background:var(--ok)}.dots i{background:var(--trk)}.dots .h{background:var(--a);box-shadow:0 0 9px var(--a)}.dots .n{background:var(--trk)}
footer{background:none;border-top:1px solid var(--line);color:var(--mut);font-size:14px}</style>"""
ICON = base64.b64decode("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")
ICON_TAGS = '<link rel="icon" type="image/png" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png"><meta name="apple-mobile-web-app-title" content="Worth It?">'
HEAD = '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Worth It?</title><meta name="description" content="See whether a Kalshi sports price looks like a good deal. Information only, 21+.">' + ICON_TAGS + '' + LOOK_FONTS + '<style>' + CSS + "</style></head><body>" + SKY
FOOT = '<footer><div class="w wide"><p><b>Information only, not betting advice.</b> 21+. We don\'t take bets or hold money. Nothing here is a promise, and good prices still lose a lot. If betting stops being fun, call 1-800-GAMBLER.</p><p>We keep your Whop user ID in a cookie so you stay signed in. Whop handles your payment, and we never see your card.</p><p>Not connected to Kalshi or any sportsbook.</p></div></footer></body></html>'


FRONT_CSS = """<style>.hero2{padding:26px 0 0}.live{display:flex;justify-content:space-between;align-items:center;font-size:18px;font-weight:700}#clk{font-size:clamp(104px,33vw,168px);letter-spacing:-.02em;margin:10px 0 0 -4px}.cl0{font-size:clamp(60px,18vw,96px);font-weight:700;letter-spacing:-.05em;line-height:1.1;margin:10px 0 4px}.wide1{display:block;width:100vw;margin:18px 0 0 calc(50% - 50vw);overflow:visible}.cap{font-size:15px;color:var(--mut);margin-top:8px}.lv{display:inline-flex;align-items:center;gap:8px;font-weight:700;font-size:15px}.lv::before{content:"";width:9px;height:9px;border-radius:50%;background:var(--ok);animation:pu 1.6s infinite}@keyframes pu{50%{opacity:.25}}
.pk{display:inline-flex;align-items:center;min-height:46px;padding:0 20px;border-radius:999px;background:var(--a);color:var(--on);font-weight:700;font-size:15px;text-decoration:none}.mk{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:22px 0 0}.mk div{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:10px 6px;text-align:center;line-height:1.35}.mk b,.mk span{display:block}.mk span{font-size:14px;font-weight:700;color:var(--mut)}.mk .on{color:var(--ok)}.lr{display:flex;flex-wrap:wrap;gap:2px 22px;padding:10px 0;border-top:1px solid var(--line);color:var(--mut);font-size:15px}.lr:first-child{border:0;padding-top:0}.lr:last-child{padding-bottom:0}.lr b{color:var(--ink);font-size:17px;width:100%}.stps{list-style:none;counter-reset:n;margin:20px 0 0;padding:0;display:grid;gap:12px}.stps li{counter-increment:n;background:var(--card);border:1px solid var(--line);border-radius:22px;padding:20px;color:var(--mut)}.stps b{display:block;font-size:19px;color:var(--ink);margin:0 0 4px}.stps b::before{content:counter(n) ". ";color:var(--a)}.hero2 h1{font-size:clamp(33px,9vw,58px);line-height:1.1;margin:44px 0 14px;max-width:16ch}.lead{font-size:18px}.hero2 .lead{max-width:36ch;margin:0 0 24px;color:var(--mut)}.go{border-radius:999px;background:#fff;color:var(--on);font-weight:800;min-height:58px;font-size:18px;padding:0 30px}.go:hover{background:#f1e6f8}.hero2 .go{width:100%}.hero2 .price{margin:14px 0 0;max-width:44ch}
.sec{padding-top:88px;scroll-margin-top:0}section+section{margin-top:0!important}.sec h2{font-size:clamp(25px,6.6vw,42px);line-height:1.15;margin:0 0 10px!important}.gl{background:var(--card);border:1px solid var(--line);border-radius:28px;-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px)}
.tabs{display:inline-grid;grid-auto-flow:column;grid-auto-columns:1fr;gap:4px;margin:18px 0 16px;padding:5px;border-radius:999px;border:1px solid var(--line);background:var(--card)}.tabs button{font:inherit;font-weight:700;color:var(--mut);background:none;border:0;border-radius:999px;min-height:46px;padding:0 24px;cursor:pointer}.tabs button[aria-selected=true]{background:var(--ink);color:var(--bg)}.pane{padding:26px 22px}.pane[hidden]{display:none}.call{font:700 clamp(36px,10vw,54px)/1 "DM Sans",sans-serif;letter-spacing:-.045em;color:var(--a);margin:10px 0 14px!important}.cmp i{background:var(--trk);height:12px;border-radius:9px}.cmp i::after{border-radius:9px}
.stp{display:flex;align-items:center;gap:16px;margin:18px 0 8px}.stp button{width:54px;height:54px;border-radius:50%;border:1px solid var(--line);background:var(--card);color:inherit;font:700 24px/1 "DM Sans",sans-serif;cursor:pointer}.stp button:disabled{opacity:.35}.stp b{font:800 20px/1 Montserrat,sans-serif;letter-spacing:-.04em;min-width:116px;text-align:center}.dots{gap:5px}.dots i{background:var(--trk);transition:background .25s}.dots .h{background:var(--a);box-shadow:0 0 9px var(--a)}
.rec{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:22px}.rec .gl{padding:18px 16px}.rec h3{font-size:15px;font-weight:700;margin:0 0 14px;line-height:1.3}.rec p{display:flex;align-items:baseline;gap:8px;font-size:15px;color:var(--mut)}.rec p b{font:600 clamp(42px,12vw,60px)/1.05 "Roboto Condensed",Roboto,sans-serif;font-stretch:75%}.rec .w1 b{color:var(--ok)}.rec .l1 b{color:var(--no)}.rec small{display:block;margin-top:12px;font-size:14px;line-height:1.4;color:var(--mut)}.rec .no{font-weight:700;color:var(--ink)}.ch{display:flex;gap:7px;margin:10px 0 0}.ch i{flex:1;height:9px;border-radius:9px;background:var(--ok)}.ch .x{background:var(--no)}.strip{padding:18px 16px;margin-top:12px}
.get{display:grid;gap:0 56px;margin-top:16px}.get div{padding:19px 0;border-top:1px solid var(--line);color:var(--mut)}.get b{display:block;font-size:19px;color:var(--ink)}.buy{padding:34px 24px;margin-top:92px;text-align:center;box-shadow:var(--sh);position:relative;overflow:hidden}.buy::before{display:none;content:"";position:absolute;z-index:-1;inset:auto -20% -70%;height:120%;background:radial-gradient(closest-side,var(--c2),transparent);opacity:var(--gl)}.buy h2{margin:0!important;font-size:21px}.big{font:600 clamp(80px,24vw,120px)/1 "Roboto Condensed",Roboto,sans-serif;font-stretch:75%;margin:16px 0 4px}.buy .go{margin:22px 0 14px}.buy .price{margin:0 auto}
.q{margin-top:16px}.q details{border-top:1px solid var(--line)}.q summary{cursor:pointer;list-style:none;font-weight:700;font-size:18px;padding:18px 36px 18px 0;position:relative}.q summary::-webkit-details-marker{display:none}.q summary::after{content:"+";position:absolute;right:4px;top:11px;font-size:27px;line-height:1.3;color:var(--a)}.q [open] summary::after{content:"\\2212"}.q details p{padding-bottom:20px;color:var(--mut)}footer{border-color:var(--line);color:var(--mut)}footer p{margin:0 0 12px}
#bar{position:fixed;inset:auto 0 0;z-index:8;background:var(--solid);border-top:1px solid var(--line);padding:10px 20px calc(10px + env(safe-area-inset-bottom));display:flex;justify-content:space-between;align-items:center;transform:translateY(110%);visibility:hidden;transition:transform .2s,visibility .2s}#bar.on{transform:none;visibility:visible}#bar .go{min-height:48px;padding:0 26px;font-size:17px}
@media(min-width:860px){.hero2{display:grid;grid-template-columns:1.15fr 1fr;align-items:center;gap:40px;padding-top:60px}.hero2 h1{margin-top:0}.hero2 .go{width:auto}.wide1{width:100%;margin-left:0}.cash.fc{display:grid;grid-template-columns:1fr 1fr;gap:48px;padding:40px}.fc .res{border:0;margin:0;padding:0}.hr{order:2}.stps{grid-template-columns:repeat(3,1fr)}.hero2 h1,.hero2 .lead,.hero2 .price{margin-left:0}.pane{padding:42px}.sp{display:grid;grid-template-columns:1fr 1fr;gap:60px;align-items:center}.rec{grid-template-columns:repeat(4,1fr);gap:16px}.rec .gl,.strip{padding:24px}.get{grid-template-columns:1fr 1fr}.sec{padding-top:124px}.buy{padding:64px}#bar{display:none}}@media(max-width:859px){.sp>div+div{margin-top:24px}footer{padding-bottom:110px}.tabs{display:grid}}@media(prefers-reduced-motion:reduce){.sky i,.lv::before{animation:none}#bar{transition:none}}</style>"""
FRONT_JS = """<script>{const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
const m=$(".m");addEventListener("click",e=>{if(!e.target.closest("summary"))m.open=false});addEventListener("keydown",e=>{if(e.key=="Escape")m.open=false});
const T=$$(".tabs button"),pick=b=>{T.forEach(x=>{const on=x==b;x.setAttribute("aria-selected",on);x.tabIndex=on?0:-1;$("#p-"+x.dataset.p).hidden=!on})};
T.forEach((b,i)=>{b.onclick=()=>pick(b);b.onkeydown=e=>{const d={ArrowRight:1,ArrowLeft:-1}[e.key];if(d){const n=T[(i+d+T.length)%T.length];pick(n);n.focus()}}});
const D=$("#dots"),order=[...Array(100).keys()].sort((a,b)=>(Math.sin(a*12.9+1)*43758%1+1)%1-(Math.sin(b*12.9+1)*43758%1+1)%1);D.innerHTML="<i></i>".repeat(100);let n=3;
const show=()=>{const h=Math.round(100*.6**n);order.forEach((k,i)=>D.children[k].className=i<h?"h":"");$("#legs").textContent=n+(n>1?" bets":" bet");$("#hit").textContent="Hits about "+h+" times out of 100.";D.setAttribute("aria-label",h+" hits and "+(100-h)+" misses");$("#less").disabled=n<2;$("#more").disabled=n>7};
$("#less").onclick=()=>{n--;show()};$("#more").onclick=()=>{n++;show()};show();
const c=$("#clk");if(c){const off=c.dataset.now-Date.now()/1000,tick=()=>{const s=Math.round(c.dataset.end-Date.now()/1000-off);roll(c,s>0?Math.floor(s/60)+":"+("0"+s%60).slice(-2):"0:00")};tick();setInterval(tick,1000)}
const cap=$("#cap");if(cap){const h=s=>new Date(s*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"});cap.textContent=cap.dataset.n+", "+h(cap.dataset.t-900)+" to "+h(cap.dataset.t)+". It finished "+cap.dataset.u+"."}
const B=$(".fc"),V=i=>parseFloat($("#"+i).value.replace(/[$,]/g,"")),go=()=>{const p=+$("#fp").value,a=V("fa"),b=V("fb");$("#fl").textContent="About "+p+"%";showcash(B,a>0&&b>=0?cashout(a,b,[p]):null)};["fa","fb","fp"].forEach(i=>$("#"+i).oninput=go);go();
const bar=$("#bar"),see=new Map;if(bar&&"IntersectionObserver"in window){const o=new IntersectionObserver(E=>{E.forEach(e=>see.set(e.target,e.isIntersecting));bar.classList.toggle("on",![...see.values()].some(Boolean))});$$(".wd").forEach(x=>o.observe(x))}}</script>"""

def spark(line, up):
    """The line from a finished round, start to end."""
    pts = [(0, 50), *line, (900, 97 if up else 3)]; c = "#ffcb57" if up else "#9adfff"
    d = " L".join(f"{t / 900 * 372:.1f} {8 + (100 - p) * 1.3:.1f}" for t, p in pts); x, y = d.split(" L")[-1].split(" ")
    return f'''<svg class="wide1" viewBox="0 0 390 150" aria-hidden="true"><defs><linearGradient id="fd" x1="0" y1="0" x2="0" y2="1"><stop stop-color="{c}" stop-opacity=".34"/><stop offset="1" stop-color="{c}" stop-opacity="0"/></linearGradient></defs><line x1="0" x2="390" y1="73" y2="73" stroke="#fff" stroke-opacity=".3" stroke-width="1.5" stroke-dasharray="1 7" stroke-linecap="round"/><path d="M{d} L{x} 150 L0 150Z" fill="url(#fd)"/><path d="M{d}" fill="none" stroke="{c}" stroke-width="2.6" stroke-linejoin="round" style="filter:drop-shadow(0 0 6px {c})"/><circle cx="{x}" cy="{y}" r="14" fill="{c}" opacity=".22"/><circle cx="{x}" cy="{y}" r="5.5" fill="#fff"/></svg>'''


def front():
    one, many = record()
    fine = "Plus sales tax in some states. Renews every month until you cancel. Cancel anytime. 21+."
    buy = f'<a class="go wd" href="{BUY}">Join for $19.99 a month</a>' if OPEN else '<p class="price">Opening soon.</p>'
    def tile(name, why, s):
        got = "".join(f'<p class="{c}"><b>{x.split()[0]}</b>{x.split()[1]}</p>' for c, x in zip(("w1", "l1"), s.split(", "))) if ", " in s else f'<p class="no">{s}</p>'
        return f'<div class="gl"><h3>{name}</h3>{got}<small>{why}</small></div>'
    golds = strip = ring = ""
    if GOLD_TAB:
        try: score = {k: m.gold_score() for k, m in MARKETS.items()}
        except Exception as e: print("Front page gold:", type(e).__name__); score = {}
        sc, live = score.get("gold"), MARKETS["gold"].on()
        say = lambda x: f'{x["right"]} right, {x["wrong"]} wrong' if x["right"] + x["wrong"] else "None finished yet"
        late = [x[2] for x in sc["last"] if x[2] is not None][::-1] if sc else []
        if late: strip = f'<div class="gl strip"><p><b>Our newest gold calls with 5 minutes left</b></p><div class="ch" role="img" aria-label="{sum(late)} right and {len(late) - sum(late)} wrong">' + "".join("<i></i>" if ok else '<i class="x"></i>' for ok in late) + f'</div><p class="s" style="margin-top:12px">{sum(late)} right, {len(late) - sum(late)} wrong. Newest on the right.</p></div>'
        pick = f'<a class="pk" href="{BUY}">See our call</a>' if OPEN else ""
        old = MARKETS["gold"].round()
        ring = f'''<div class="hr"><div class="live"><span>{"Gold, time left" if live else "Gold"}</span>{pick if live else pick.replace("See our call", "Join")}</div>''' + (f'<div class="num" id="clk" data-end="{live["end"]}" data-now="{now():.0f}">15:00</div>' if live else '<div class="cl0">Closed</div>')
        if old: ring += spark(old[2], old[1]) + f'<p class="cap" id="cap" data-t="{old[0]}" data-n="A finished gold round" data-u="{"higher" if old[1] else "lower"}">A finished gold round</p>'
        ring += '<div class="mk">' + "".join(f'<div><b>{html.escape(m.name)}</b><span{" class=on" if m.on() else ""}>{"Live" if m.on() else "Closed"}</span></div>' for m in MARKETS.values()) + "</div></div>"
        if sc: golds = tile("Gold, 5 minutes left", "The easier call. Most of the round is over.", say(sc["late"])) + tile("Gold, 1 minute in", "The hard one.", say(sc["first"]))
        rest = "".join(f'<div class="lr"><b>{html.escape(MARKETS[k].name)}</b><span>5 minutes left: {say(x["late"])}</span><span>1 minute in: {say(x["first"])}</span></div>' if x["late"]["right"] + x["late"]["wrong"] + x["first"]["right"] + x["first"]["wrong"] else f'<div class="lr"><b>{html.escape(MARKETS[k].name)}</b><span>Just started counting</span></div>' for k, x in score.items() if k != "gold")
        strip += f'<div class="gl strip">{rest}</div>' if rest else ""
    bar = lambda name, n, c: f'<div><span>{name}</span><span>${n}</span><i style="--v:{n * 2}%;--c:{c}"></i></div>'
    ping = "<div><b>Phone alerts</b>Know when there's a new good deal. Uses the free Whop app.</div>" if ALERTS else ""
    head, what = ("See which way gold is leaning.", "A fresh call every 15 minutes on gold, silver, oil, stocks and more. Plus sports prices, and a check on your cash out offer.") if ring else ("Know if the price is right before you bet.", "Sports and parlays on Kalshi. We check the numbers and give you a straight answer.")
    how = '''<section class="sec" id="how"><h2>How the calls work</h2><ol class="stps"><li><b>The round starts</b>We look at the last 3 rounds and what usually came next. This early, it's close to a coin flip.</li><li><b>The price moves</b>Once one side pulls ahead on Kalshi, the call follows it and shows how strong it is.</li><li><b>Time runs out</b>We mark it right or wrong. It counts either way.</li></ol></section>''' if ring else ""
    return HEAD + FRONT_CSS + f'''<header><div class="w wide"><div class="top"><span class="logo">Worth It<em>?</em></span><span class="tr"><a class="in" href="/login">Sign in</a><details class="m"><summary aria-label="Menu"><svg width="26" height="14" viewBox="0 0 26 14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><path d="M2 2h22M9 12h15"/></svg></summary>
<nav><a href="#cash">Cash out checker</a><a href="#record">Our record</a>{'<a href="#how">How the calls work</a>' if ring else ""}<a href="#try">Sports and parlays</a><a href="#get">What you get</a><a href="#ask">Questions</a>{f'<a href="{BUY}">Join</a>' if OPEN else ""}</nav></details></span></div>
<div class="hero2">{ring}<div><h1>{head}</h1><p class="lead">{what}</p>{buy}<p class="price">{fine}</p></div></div></div></header>
<main class="w wide" style="padding-top:0!important"><section class="sec" id="cash"><h2>Should you cash out?</h2><p>They're offering you money to quit early. See if it's fair.</p><div class="holo cash fc" style="margin-top:20px"><div><div class="two3"><label>Your parlay pays<span class="mo">$<input id="fa" inputmode="decimal" autocomplete="off" value="500"></span></label><label>They're offering<span class="mo">$<input id="fb" inputmode="decimal" autocomplete="off" value="300"></span></label></div><label style="margin-top:20px;display:flex;justify-content:space-between">Chance the rest hits<span id="fl">About 70%</span></label><input type="range" id="fp" min="1" max="99" value="70" aria-label="Chance the rest hits"></div>{CASH_RES}</div><p class="s" style="margin-top:14px">Not sure of the chance? Members pick their game and we fill it in from live odds. It's just math, and it's your call.</p></section>
<section class="sec" id="record"><h2>Every win. Every miss.</h2><p>We count them all and never take one down.</p><div class="rec">{golds}{tile("Worth it bets", "Games where Kalshi's price looked too low.", one)}{tile("Daily parlays", "Safer, balanced and long shot.", many)}</div>{strip}<p class="s" style="margin-top:16px">It's early, so this doesn't prove anything yet. Past results don't promise future ones, and being right a lot isn't the same as making money.</p></section>
{how}
<section class="sec" id="try"><h2>We do sports too</h2><div class="tabs" role="tablist" aria-label="Sports and parlays"><button role="tab" id="t-parlay" aria-controls="p-parlay" data-p="parlay" aria-selected="true">Parlays</button><button role="tab" id="t-sports" aria-controls="p-sports" data-p="sports" aria-selected="false" tabindex="-1">Sports</button></div>
<div class="gl pane" id="p-parlay" role="tabpanel" aria-labelledby="t-parlay"><div class="sp"><div><p class="lead"><b>Add a bet and watch what happens.</b></p><div class="stp"><button id="less" aria-label="Take one off">&minus;</button><b id="legs">3 bets</b><button id="more" aria-label="Add one">+</button></div><p class="s">Say each one has a 60% chance.</p></div><div><p class="lead"><b id="hit" aria-live="polite"></b></p><div class="dots" id="dots" role="img"></div></div></div></div>
<div class="gl pane" id="p-sports" role="tabpanel" aria-labelledby="t-sports" hidden><div class="sp"><div><p class="s">Example</p><p class="call">Worth it</p><p class="lead"><b>This bet costs $4 less than it should.</b></p><p class="s" style="margin-top:8px">Pays $100 if it wins. A good deal can still lose.</p></div><div><div class="cmp" style="margin-top:0">{bar("Kalshi's price", 31, "var(--a)")}{bar("What it should cost", 35, "var(--ink)")}</div><p class="s" style="margin-top:18px">The big sportsbooks' odds tell us what it should cost. Kalshi's price has the fee included.</p></div></div></div></section>
<section class="sec" id="get"><h2>What you get</h2><div class="get">{"<div><b>15-minute calls</b>Higher or lower on gold, silver, oil, the S&amp;P 500, natural gas and copper, while each one is open.</div>" if ring else ""}<div><b>Cash out checker</b>Pick your live games and we fill in the chances for you.</div><div><b>Good deals in one list</b>NFL, NBA, and college football and basketball. Checked about every hour.</div><div><b>Live games</b>NBA and NFL prices that update while they play.</div><div><b>Parlay builder</b>Build your own and see the real odds.</div><div><b>Underdogs worth a look</b>And favorites that cost too much.</div>{ping}</div></section>
<div class="gl buy"><h2>Get all of it</h2><p class="big">$19.99</p><p>a month</p>{buy}<p class="price">{fine}</p></div>
<section class="sec" id="ask"><h2>Questions</h2><div class="q"><details><summary>Can it tell me who will win?</summary><p>No. It tells you if the price is good, and good prices still lose a lot.</p></details><details><summary>Will there be a good deal every day?</summary><p>No. Some days there aren't any, and we'll say so.</p></details><details><summary>Do you place bets for me?</summary><p>No. We never take bets or hold your money. If you bet, you do it yourself on your own Kalshi account.</p></details><details><summary>How do I sign in after I pay?</summary><p>Use Whop, with the same email you paid with. Whop handles the payment, and we never see your card.</p></details></div></section></main>
{f'<div id="bar"><b>$19.99 a month</b><a class="go" href="{BUY}">Join</a></div>' if OPEN else ""}''' + UI + FRONT_JS + FOOT


def note(title, text, button=""):
    return HEAD + f'<header><div class="w"><div class="top"><a class="logo" href="/" style="text-decoration:none">Worth It<em>?</em></a></div><h1>{title}</h1><p>{text}</p>{button}</div></header>' + FOOT


def locked():
    buy = f'<a class="go" href="{BUY}">Join for $19.99 a month</a><p class="price">Plus sales tax in some states. It renews every month until you cancel. You can cancel anytime.</p>' if OPEN else '<p class="price">Memberships open soon.</p>'
    return note("You need a membership to see this", "You're signed in, but Whop says this account doesn't have an active Worth It? membership. If you just paid, wait a minute and reload. If you have two Whop accounts, sign out and use the other one.",
                buy + '<form method="post" action="/logout" style="margin-top:14px"><button class="in" style="background:none;border:0;font:inherit;font-weight:700;text-decoration:underline;cursor:pointer;padding:0">Sign out</button></form>')


def join(base=BASE):
    """The payment form, drawn by Whop inside our page. Card details go straight to Whop and never touch this server."""
    make = json.dumps(dict(plan=PLAN, returnUrl=base + "/welcome"))
    return HEAD + f'''<header><div class="w"><div class="top"><a class="logo" href="/" style="text-decoration:none">Worth It<em>?</em></a><a class="in" href="/login">Sign in</a></div>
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
        if path == "/login": return self.login({"to=app": "/app", "to=cash": "/cash"}.get(query, "/gold" if GOLD_TAB else "/app"))
        if path == "/callback": return self.callback(dict(urllib.parse.parse_qsl(query)))
        if path == "/welcome": return self.reply(welcome(dict(urllib.parse.parse_qsl(query))))
        if path == "/join":  # before opening, only the owner or a member can look at it
            if PLAN and LINK and (OPEN or paid(unseal("user", self.cookie("who")))): return self.reply(join(self.base()))
            return self.go(LINK) if OPEN else self.reply(note("Opening soon", "Memberships aren't on sale yet."), code=503)
        if path.startswith("/experiences/"):  # what opens inside Whop when someone taps an alert. No picks on it.
            return self.reply(HEAD + '<main class="w"><h2>Worth It?</h2><p>Your picks are on the Worth It? website.</p><p><a class="go" target="_blank" rel="noopener" href="/app">Open Worth It?</a></p></main></body></html>',
                              frame="frame-ancestors https://whop.com https://*.whop.com")
        if path in ("/gold", "/gold.json", "/gold/test"):
            who = unseal("user", self.cookie("who")); mine = boss(who); member = GOLD_TAB and paid(who)
            if mine or member and path != "/gold/test":
                m = MARKETS.get(dict(urllib.parse.parse_qsl(query)).get("m"), MARKETS["gold"])
                if path == "/gold.json": return self.reply(json.dumps({**m.gold_json(), "m": m.key, "tk": m.ticket(), "all": [x.brief() for x in MARKETS.values()]}), "application/json")
                return self.reply(gold_live(mine) if path == "/gold" else gold_page())
            if GOLD_TAB and path == "/gold": return self.reply(locked(), code=403) if who else self.go("/login")
        if path in ("/cash", "/legs.json"):
            who = unseal("user", self.cookie("who"))
            if not who: return self.go("/login?to=cash") if path == "/cash" else self.reply('{"error":"members only"}', "application/json", 403)
            if not paid(who): return self.reply(locked(), code=403) if path == "/cash" else self.reply('{"error":"members only"}', "application/json", 403)
            return self.reply(cash_page()) if path == "/cash" else self.reply(json.dumps(legs()), "application/json")
        if path == "/alerts":
            if owner(unseal("user", self.cookie("who"))): return self.reply(alert_page())
        if path not in ("/app", "/live.json", "/deals.json"): return self.reply(note("Page not found", "That page isn't here."), code=404)
        user = unseal("user", self.cookie("who"))
        ok = paid(user)
        if path == "/app":
            if not user: return self.go("/login?to=app")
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

    def login(self, to="/app"):
        if not (APP and WKEY and PRODUCT): return self.reply(note("Opening soon", "Sign in isn't turned on yet."), code=503)
        st, ver = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        ask_for = dict(response_type="code", client_id=APP, redirect_uri=self.base() + "/callback", scope="openid", state=st, nonce=secrets.token_urlsafe(16),
                       code_challenge=b64(hashlib.sha256(ver.encode()).digest()), code_challenge_method="S256")
        self.go(f"{WHOP}/oauth/authorize?" + urllib.parse.urlencode(ask_for), self.set_cookie("try", seal("try", [st, ver, to], 900), 900))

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
        self.go(kept[2] if len(kept) > 2 and kept[2] in ("/gold", "/cash") else "/app", clear, self.set_cookie("who", seal("user", user, 30 * 86400), 30 * 86400))

    def health(self):
        self.reply(json.dumps(dict(working=now() - state.get("ok", 0) < 120, status=state["note"], key_set=bool(KEY), credits_left=state["left"], private_storage=bool(DISK), scores_saved=state.get("scores", 0),
            games_today=len(games), live=sum(map(is_live, games.values())), prices_checked_minutes_ago=round((now() - W.REPORT.stat().st_mtime) / 60) if W.REPORT.exists() else None, price_trouble=state.get("trouble", ""),
            whop=dict(app=APP.startswith("app_"), key=bool(WKEY), product=PRODUCT.startswith("prod_"), link=bool(LINK), plan=bool(PLAN)), alerts=dict(key=bool(AKEY), experience=bool(EXP), on=ALERTS, last=state.get("alert", "")), open=OPEN)), "application/json")

    def log_message(self, *a): pass


if __name__ == "__main__":
    if KEY:
        threading.Thread(target=worker, daemon=True).start()
        threading.Thread(target=hourly, daemon=True).start()
        for n, m in enumerate(MARKETS.values()): threading.Thread(target=gold_watch, args=(m, n * 6), daemon=True).start()
    else: seed(); state["note"] = "Add ODDS_API_KEY in Railway's Variables tab"
    port = int(os.environ.get("PORT", 8080))
    print("Worth It? running on port", port)
    ThreadingHTTPServer(("0.0.0.0", port), Page).serve_forever()
