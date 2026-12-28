#!/usr/bin/env python3
"""Worth It?: finds Kalshi bets that cost less than the sportsbooks say they're worth.

Run it:            python3 website.py
Change your key:   python3 website.py newkey

It only looks. It never places a bet. Everything is saved in a folder named GoodPrice in your
home folder. Each run uses up to 8 of your 500 free monthly credits, so 1 or 2 runs a day is fine.
"""
import csv, getpass, html, json, os, re, ssl, sys, unicodedata
import urllib.error, urllib.parse, urllib.request, webbrowser
from datetime import datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

HOME = Path(os.environ.get("GOODPRICE_HOME") or Path.home() / "GoodPrice")
WEB = bool(os.environ.get("ODDS_API_KEY"))      # true when it runs as the website
PARLAYS = HOME / "parlays.json"
KEY, LOG, REPORT = HOME / "key.txt", HOME / "picks.csv", HOME / ("index.html" if WEB else "report.html")
ODDS = "https://api.the-odds-api.com/v4/sports/"
KALSHI = "https://external-api.kalshi.com/trade-api/v2"
SPORTS = [("NFL", "americanfootball_nfl", "KXNFLGAME"),
          ("College football", "americanfootball_ncaaf", "KXNCAAFGAME"),
          ("NBA", "basketball_nba", "KXNBAGAME"),
          ("College basketball", "basketball_ncaab", "KXNCAAMBGAME")]
DAYS = 3             # how far ahead to look
MIN_BOOKS = 4        # need at least this many sportsbooks to trust a price
GOOD, FAIR = 1.0, -3.0   # cents of edge after the fee
TOO_GOOD = 6.0       # a gap this big usually means old prices or breaking news
MAX_AGE_MIN = 30     # ignore sportsbook prices older than this
NOT_BOOKS = {"kalshi", "polymarket", "novig", "prophetx", "betopenly", "matchbook", "smarkets"}
FIELDS = ["found_utc", "start_utc", "sport", "team", "opponent", "ticker", "price", "fee",
          "worth", "last_worth", "result"]
ET, NOW = ZoneInfo("America/New_York"), datetime.now(timezone.utc)


def stop(msg): sys.exit("\n" + msg + "\n")


def get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "good-price/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode()), r.headers


def get_key(new=False):
    if WEB: return os.environ["ODDS_API_KEY"].strip()
    if KEY.exists() and not new: return KEY.read_text().strip()
    print("\nPaste your key from The Odds API, then press Return.")
    print("Nothing will show up when you paste. That's normal, it's hidden on purpose.")
    k = getpass.getpass("Key: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{16,80}", k): stop("That doesn't look like a key. Copy it again and rerun.")
    fd = os.open(KEY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f: f.write(k)
    return k


def when(s): return datetime.fromisoformat(s.replace("Z", "+00:00"))
def fee(c): return 7 * (c / 100) * (1 - c / 100)      # cents per contract


def words(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]", "", s.replace("-", " ").replace("&", " ")).split()


# Teams that Kalshi and the sportsbooks call by different names (Kalshi first)
NICKNAMES = {"miami fl": "miami hurricanes", "mississippi valley st": "miss valley st",
             "louisiana monroe": "ul monroe"}


def same_team(kalshi, book):
    """'Los Angeles C' fits 'Los Angeles Chargers'; 'Ohio St.' fits 'Ohio State Buckeyes'."""
    a, b = words(kalshi), words(book)
    a = NICKNAMES.get(" ".join(a), " ".join(a)).split()
    return bool(a) and len(a) <= len(b) and all(y.startswith(x) for x, y in zip(a, b))


def true_odds(d1, d2):
    """Turn two sportsbook prices into real chances by removing the book's cut."""
    q1, q2 = 1 / d1, 1 / d2
    if q1 + q2 <= 1: return q1 / (q1 + q2)
    lo, hi = 1.0, 5.0
    for _ in range(50):
        k = (lo + hi) / 2
        lo, hi = (k, hi) if q1 ** k + q2 ** k > 1 else (lo, k)
    return q1 ** lo / (q1 ** lo + q2 ** lo)


def worth(game):
    """Cents each team is worth, or None. There are two common ways to remove the book's cut, and
    they disagree on big favorites, so each team gets the lowest answer from both ways,
    for both Pinnacle and the middle book."""
    home, away, fair, pin = game["home_team"], game["away_team"], [], None
    for b in game.get("bookmakers", []):
        if b["key"] in NOT_BOOKS or "_ex" in b["key"]: continue
        for m in b.get("markets", []):
            if m["key"] != "h2h" or len(m["outcomes"]) != 2: continue
            stamp = m.get("last_update") or b.get("last_update")
            if stamp and NOW - when(stamp) > timedelta(minutes=MAX_AGE_MIN): continue
            d = {o["name"]: float(o["price"]) for o in m["outcomes"]}
            if home not in d or away not in d or min(d.values()) <= 1: continue
            q = 1 / d[home] / (1 / d[home] + 1 / d[away])
            p = (true_odds(d[home], d[away]), q); fair.append(p)
            if b["key"] == "pinnacle": pin = p
    if len(fair) < MIN_BOOKS: return None
    est = [median(p[0] for p in fair), median(p[1] for p in fair), *(pin or ())]
    return {home: 100 * min(est), away: 100 * (1 - max(est))}


def kalshi_games(series):
    out, cursor = [], ""
    while True:
        q = dict(series_ticker=series, status="open", with_nested_markets="true", limit=200)
        if cursor: q["cursor"] = cursor
        d, _ = get(KALSHI + "/events?" + urllib.parse.urlencode(q))
        for e in d.get("events", []):
            m = re.search(r"-(\d{2}[A-Z]{3}\d{2})", e["event_ticker"])
            ms = [x for x in e.get("markets") or [] if x.get("status") == "active"]
            if not m or len(ms) != 2: continue
            try: day = datetime.strptime(m[1].title(), "%y%b%d").date()
            except ValueError: continue
            if 0 <= (day - NOW.astimezone(ET).date()).days <= DAYS: out.append((day, ms))
        cursor = d.get("cursor")
        if not cursor: return out


def match(game, events):
    """Find the one Kalshi game with both teams on the same day. If unsure, skip it."""
    day, teams, hits = when(game["commence_time"]).astimezone(ET).date(), (game["home_team"], game["away_team"]), []
    for d, ms in events:
        if d != day: continue
        fits = [t for t in permutations(teams) if all(same_team(m["yes_sub_title"], x) for m, x in zip(ms, t))]
        if len(fits) == 1: hits.append(dict(zip(fits[0], ms)))
    return hits[0] if len(hits) == 1 else None


def check(key):
    rows, notes, left = [], [], None
    for sport, okey, series in SPORTS:
        events = kalshi_games(series)
        if not events:
            notes.append(f"{sport}: no Kalshi games found in the next {DAYS} days"); continue
        try:
            games, h = get(f"{ODDS}{okey}/odds?regions=us,eu&markets=h2h&oddsFormat=decimal", {"x-api-key": key})
        except urllib.error.HTTPError as e:
            if e.code == 401:
                stop("The Odds API said no. Your key may be wrong, or your free credits may be used up.\n"
                     "To enter the key again:  python3 website.py newkey")
            if e.code == 429: stop("Too many requests. Wait a minute and try again.")
            if e.code in (404, 422): notes.append(f"{sport}: no sportsbook odds right now"); continue
            raise
        left, n, started, thin, seen = h.get("x-requests-remaining"), 0, 0, 0, set()
        for g in games:
            start, k = when(g["commence_time"]), match(g, events)
            if not k: continue
            seen.update(m["ticker"] for m in k.values())
            if start <= NOW: started += 1; continue
            value = worth(g)
            if not value: thin += 1; continue
            n += 1
            for team, m in k.items():
                price = 100 * float(m.get("yes_ask_dollars") or 0)
                if not 5 <= price <= 95: continue
                edge = value[team] - price - fee(price)
                kind = "check" if edge >= TOO_GOOD else "good" if edge >= GOOD else "fair" if edge >= FAIR else "bad"
                rows.append(dict(sport=sport, start=start, team=team, ticker=m["ticker"], price=price,
                    opponent=next(t for t in value if t != team), worth=value[team], edge=edge, kind=kind))
        rest = [(d, [m["yes_sub_title"] for m in ms]) for d, ms in events if ms[0]["ticker"] not in seen]
        odd = []
        for d, names in rest:
            near = [f"{g['away_team']} at {g['home_team']}" for g in games
                    if when(g["commence_time"]).astimezone(ET).date() == d
                    and any(same_team(x, t) for x in names for t in (g["home_team"], g["away_team"]))]
            if near: odd.append(f"Kalshi says {' / '.join(names)}, sportsbooks say {near[0]}")
        notes.append(f"{sport}: compared {n} of {len(events)} Kalshi games. Skipped: {started} already started, "
                     f"{thin} with too few sportsbooks, {len(odd)} with names that didn't match, "
                     f"{len(rest) - len(odd)} with no sportsbook odds found")
        notes += ["Name mismatch. " + x for x in odd[:12]]
    return sorted(rows, key=lambda r: -r["edge"]), notes, left


def keep_score(rows):
    log = list(csv.DictReader(open(LOG, newline=""))) if LOG.exists() else []
    live, have = {r["ticker"]: r for r in rows}, {p["ticker"] for p in log}
    for p in log:
        if p["result"]: continue
        if when(p["start_utc"]) > NOW:
            if p["ticker"] in live: p["last_worth"] = f"{live[p['ticker']]['worth']:.2f}"
            continue
        try: res = get(f"{KALSHI}/markets/{urllib.parse.quote(p['ticker'])}")[0]["market"].get("result")
        except (OSError, KeyError, ValueError): continue
        if res in ("yes", "no"): p["result"] = "won" if res == "yes" else "lost"
        elif res: p["result"] = "other"
    for r in rows:
        if r["kind"] == "good" and r["ticker"] not in have:
            log.append(dict(found_utc=NOW.isoformat(timespec="seconds"), start_utc=r["start"].isoformat(),
                sport=r["sport"], team=r["team"], opponent=r["opponent"], ticker=r["ticker"],
                price=f"{r['price']:.2f}", fee=f"{fee(r['price']):.2f}", worth=f"{r['worth']:.2f}",
                last_worth="", result=""))
    tmp = LOG.with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, FIELDS); w.writeheader(); w.writerows(log)
    tmp.replace(LOG)
    return log


# Parlay styles: each leg's chance of winning has to be in this range (percent)
STYLES = {"Safer": (60, 97), "Balanced": (35, 65), "Long shot": (8, 40)}
TRACKED_LEGS = 3     # the record counts the 3-leg version of each parlay


def market_result(ticker):
    try: return get(f"{KALSHI}/markets/{urllib.parse.quote(ticker)}")[0]["market"].get("result") or ""
    except (OSError, KeyError, ValueError): return ""


def daily_parlays(rows):
    """Lock in one parlay per style per day, then grade the old ones. Locked parlays never change."""
    book = json.loads(PARLAYS.read_text(encoding="utf-8")) if PARLAYS.exists() else []
    today = NOW.astimezone().date()
    for style, (lo, hi) in STYLES.items():
        if any(p["date"] == str(today) and p["style"] == style for p in book): continue
        def pool(ok):
            best = {}
            for x in rows:
                if x["kind"] == "check" or not lo <= x["worth"] < hi or not ok(x["start"]): continue
                game, value = frozenset((x["team"], x["opponent"])), x["worth"] / (x["price"] + fee(x["price"]))
                if game not in best or value > best[game][0]: best[game] = (value, x)
            return [x for _, x in sorted(best.values(), key=lambda b: -b[0])][:10]
        legs = pool(lambda t: t.astimezone().date() == today)
        if len(legs) < 2: legs = pool(lambda t: t < NOW + timedelta(hours=26))   # late in the day: use the next games
        if len(legs) < 2: continue
        n = min(TRACKED_LEGS, len(legs)); key = sorted(x["ticker"] for x in legs[:n])
        repeat = any(p["style"] == style and sorted(l["ticker"] for l in p["legs"][:p["n"]]) == key for p in book)
        book.append(dict(date=str(today), made=NOW.isoformat(timespec="seconds"), style=style, n=n, tracked=not repeat, result="",
            legs=[dict(team=x["team"], opponent=x["opponent"], sport=x["sport"], ticker=x["ticker"], start=x["start"].isoformat(),
                       price=round(x["price"], 2), worth=round(x["worth"], 2), result="") for x in legs]))
    for p in book:
        if p["result"] and p["date"] != str(today): continue
        for l in p["legs"]:
            if not l["result"] and when(l["start"]) < NOW:
                l["result"] = {"yes": "won", "no": "lost", "": ""}.get(market_result(l["ticker"]), "void")
        got = [l["result"] for l in p["legs"][:p["n"]]]
        if not p["result"]:
            p["result"] = "miss" if "lost" in got else "" if "" in got else "void" if "void" in got else "hit"
    tmp = PARLAYS.with_suffix(".tmp"); tmp.write_text(json.dumps(book, indent=1), encoding="utf-8"); tmp.replace(PARLAYS)
    return book


def payout(legs):
    """What $10 would pay if every leg wins, using the prices when it was picked."""
    p = 100.0
    for l in legs: p *= l["price"] / 100
    return 1000 / (p + fee(p))


def report(rows, log, notes, left, book):
    e = html.escape
    clock = lambda t: t.astimezone().strftime("%a %b %d, %I:%M %p").replace(" 0", " ")
    games = {}
    for r in rows:
        g = games.setdefault((r["start"], *sorted((r["team"], r["opponent"]))),
                             dict(t=int(r["start"].timestamp() * 1000), when=clock(r["start"]), sport=r["sport"], teams=[]))
        g["teams"].append([r["team"], round(r["price"], 2), round(r["worth"], 2), r["opponent"]])
    data = [games[k] for k in sorted(games)]
    done = [p for p in log if p["result"] in ("won", "lost")]
    won = sum(p["result"] == "won" for p in done)
    net = 100 * won - sum(float(p["price"]) + float(p["fee"]) for p in done)
    moved = [float(p["last_worth"]) - float(p["price"]) - float(p["fee"]) for p in log if p["last_worth"]]
    stats = [("Finished", f"{won} won, {len(done) - won} lost" if done else "None yet"),
             ("Profit, 1 contract each", f"{'-' if net < 0 else '+'}${abs(net) / 100:.2f}" if done else "None yet"),
             ("Edge at last check", f"{sum(moved) / len(moved):+.1f}¢" if moved else "None yet")]
    latest = {}
    for p in book: latest[p["style"]] = p
    today = str(NOW.astimezone().date())
    show = {k: dict(made=clock(when(p["made"])), legs=[[l["team"], l["price"], l["worth"], l["sport"], clock(when(l["start"])), l["result"]]
            for l in p["legs"]]) for k, p in latest.items() if p["date"] == today}
    over = [p for p in book if p["tracked"] and p["result"] in ("hit", "miss")][::-1]
    def past(p):
        legs, day = p["legs"][:p["n"]], when(p["made"]).astimezone().strftime("%b %d").replace(" 0", " ")
        return (f'<li><span><b>{e(" + ".join(l["team"] for l in legs))}</b><br><span class="s">{day}, {e(p["style"])}, {len(legs)} legs</span></span>'
                f'<span class="r"><b>{"Hit" if p["result"] == "hit" else "Missed"}</b><br><span class="s">{f"$10 would pay ${payout(legs):.0f}" if p["result"] == "hit" else "$10 would be gone"}</span></span></li>')
    hits, miss = [p for p in over if p["result"] == "hit"], [p for p in over if p["result"] == "miss"]
    tally = "".join(f'<div><span class="s">{k}</span><span class="big">{sum(p["style"] == k for p in hits)} of {sum(p["style"] == k for p in over)}</span></div>' for k in STYLES)
    record = (f'<div class="st">{tally}</div><ul class="hl">' + ("".join(map(past, hits[:20])) or
              "<li>No hits yet. We just started counting, and only real ones go here.</li>") + "</ul>" +
              (f'<details><summary>See the misses too ({len(miss)})</summary><ul class="hl">{"".join(map(past, miss[:60]))}</ul></details>' if miss else ""))
    esc_js = lambda x: json.dumps(x).replace("<", "\\u003c")
    fill = {
        "@@PAR@@": esc_js(show),
        "@@HITS@@": record,
        "@@TIME@@": clock(NOW) + NOW.astimezone().strftime(" %Z"),
        "@@STATS@@": "".join(f'<div><span class="s">{a}</span><span class="big">{b}</span></div>' for a, b in stats),
        "@@HIST@@": "".join(f'<li><span><b>{e(p["team"])}</b> to beat {e(p["opponent"])}<br><span class="s">'
                            f'{clock(when(p["start_utc"]))}, priced at {float(p["price"]):.0f}¢</span></span>'
                            f'<b>{e(p["result"] or "waiting")}</b></li>' for p in reversed(log[-50:])) or "<li>No picks yet.</li>",
        "@@NOTES@@": f"<p>We compared {len(data)} games in the next {DAYS} days. Games show up here once enough "
                     "sportsbooks have posted odds, so more appear closer to game time. Prices update about twice a day.</p>",
        "@@DATA@@": json.dumps(data).replace("<", "\\u003c")}
    REPORT.write_text(re.sub("|".join(fill), lambda m: fill[m[0]], PAGE), encoding="utf-8")


def main():
    HOME.mkdir(parents=True, exist_ok=True)
    key = get_key(new="newkey" in sys.argv[1:])
    print("\nChecking prices...")
    try:
        rows, notes, left = check(key)
        log = keep_score(rows)
        book = daily_parlays(rows)
    except urllib.error.HTTPError as e: stop(f"A website answered with error {e.code}. Try again in a few minutes.")
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLError):
            stop("Python needs its security files. Open Applications, open the Python folder,\n"
                 "double-click 'Install Certificates.command', then run this again.")
        stop("Couldn't connect. Check your internet and try again.")
    except TimeoutError: stop("A website took too long. Try again.")
    report(rows, log, notes, left, book)
    print(f"\nWorth it bets found: {sum(r['kind'] == 'good' for r in rows)}")
    for r in rows:
        if r["kind"] == "good": print(f"  {r['team']}: costs {r['price']:.0f}c, worth {r['worth']:.1f}c")
    print("\n" + "\n".join(notes) + f"\nOdds credits left this month: {left or 'unknown'}")
    print(f"\nOpening your report: {REPORT}")
    if not WEB: webbrowser.open(REPORT.as_uri())


PAGE = r'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Worth It?</title>
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@75..125,400..900&display=swap" rel="stylesheet">
<style>
:root{color-scheme:light;--y:#ffd91a;--ink:#17130a;--red:#d6001c;--paper:#fffdf6;--soft:#5e5747;--line:#ded7c2}
*{box-sizing:border-box;min-width:0}html{scroll-behavior:smooth;scroll-padding-top:16px}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.5 Archivo,system-ui,sans-serif;overflow-x:clip}
.w{max-width:1120px;margin:auto;padding-inline:max(16px,4vw)}
h1,h2,h3,p,ul,ol{margin:0;padding:0}ul,ol{list-style:none}
h1,h2,.big{font-weight:900;font-stretch:115%;line-height:1;letter-spacing:-.02em}h2{font-size:clamp(28px,6vw,42px)}
button{font:inherit;color:inherit;cursor:pointer;min-height:44px;border-radius:10px;border:2px solid var(--ink);background:none;padding:0 16px;font-weight:700}
button.k{background:var(--ink);color:#fff}button:active{transform:translateY(1px)}
:focus-visible{outline:3px solid #0a5cff;outline-offset:2px}.s{font-size:14px;color:var(--soft)}
@media (prefers-reduced-motion:reduce){html{scroll-behavior:auto}*,*::before,*::after{animation:none!important;transition:none!important}}
</style></head><body>
<style>
.hero{background:var(--y);padding-bottom:48px}
.bar{display:flex;justify-content:space-between;align-items:center;padding-block:14px;gap:12px}
.logo{font-weight:900;font-stretch:115%;font-size:22px;background:var(--red);color:#fff;padding:4px 12px;border-radius:8px;transform:rotate(-2deg)}
.bar nav{display:flex;gap:18px}.bar a{color:inherit;font-weight:700;text-underline-offset:4px;padding-block:10px}
.hero h1{font-size:clamp(38px,9.5vw,76px);max-width:11ch;margin:18px 0 10px}.hero .sub{font-size:18px;max-width:36em;margin-bottom:28px}
.two{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr);gap:36px;align-items:start}
@media(max-width:800px){.two{grid-template-columns:minmax(0,1fr)}}
.rec{background:#fff;padding:22px 20px 30px;filter:drop-shadow(0 6px 0 rgba(23,19,10,.16));--z:12px;
 -webkit-mask:conic-gradient(from -45deg at bottom,#0000,#000 1deg 89deg,#0000 90deg) 50%/var(--z) 100%;mask:conic-gradient(from -45deg at bottom,#0000,#000 1deg 89deg,#0000 90deg) 50%/var(--z) 100%}
.rh{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px}.rh h2{font-size:26px}
.seg{display:flex;gap:4px}.seg button{padding:0 14px}.seg [aria-pressed=true]{background:var(--ink);color:#fff}
#legs li{display:flex;justify-content:space-between;gap:12px;border-top:2px dashed var(--line);padding:10px 0}#legs b{font-size:17px}
.r{text-align:right;white-space:nowrap}
#styles{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin-bottom:12px}#styles button{padding:0 4px}#styles [aria-pressed=true]{background:var(--y)}
#hits{padding-top:48px}#hits .st{margin:14px 0 8px}.hl .r{flex:none}.hl li{display:flex;justify-content:space-between;gap:12px;border-top:2px dashed var(--line);padding:12px 0}#hits details{border-top:2px dashed var(--line)}#hits summary{cursor:pointer;font-weight:700;padding:12px 0}
.seg{align-items:center}.seg b{min-width:66px;text-align:center}.seg button{width:44px;padding:0;font-size:22px}.seg button:disabled{opacity:.3;cursor:default}
.pv{display:inline-block;background:var(--ink);color:#fff;border-radius:6px;padding:2px 8px;margin-right:4px}.pv.good{background:var(--red)}
#pay{display:grid;grid-template-columns:1fr 1fr;border-top:2px solid var(--ink);padding:14px 0 8px;gap:12px}#pay .big{font-size:38px;display:block;margin-top:4px}
#psave{width:100%;margin-top:14px;background:var(--red);border-color:var(--red);color:#fff}
</style>
<header class="hero"><div class="w">
<div class="bar"><span class="logo">Worth It?</span><nav><a href="#hits">Hits</a><a href="#games">Games</a><a href="#saved">Scoreboard</a></nav></div>
<h1>Know what a bet is really worth</h1>
<p class="sub">We compare Kalshi's price with what the sportsbooks think, take out the fee, and tell you straight. <b>Last checked @@TIME@@.</b> Prices move, so look at Kalshi again before trusting one.</p>
<div class="two">
<section class="rec" aria-labelledby="ph"><div class="rh"><h2 id="ph">Today's parlays</h2><div class="seg" id="size"></div></div><div id="styles"></div><ul id="legs"></ul><div id="pay"></div><p class="s" id="pwhy"></p></section>
<style>
.tag{background:#fff;border-radius:22px;overflow:hidden;box-shadow:0 6px 0 rgba(23,19,10,.16);scroll-margin-top:16px}
.tt{padding:20px 22px 6px;position:relative}.tt::before{content:"";position:absolute;right:22px;top:20px;width:26px;height:26px;border-radius:50%;background:var(--y);box-shadow:inset 0 3px 0 rgba(23,19,10,.22)}
#who{font-size:22px;font-weight:800;line-height:1.2;padding-right:44px}
.pr{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-top:8px}
#num{font-size:clamp(104px,29vw,168px);line-height:.82;display:flex;letter-spacing:-.05em}#num sup{font-size:.4em;line-height:1;margin-left:.1em}
.pr .r{padding-bottom:4px}.pr .r b{display:block;font-size:26px;font-weight:900;line-height:1.1;margin-bottom:6px}
#v{padding:18px 22px 20px;margin-top:20px;transition:background .15s}#big{font-size:clamp(34px,8.6vw,54px);margin-bottom:6px}
#v[data-k=good]{background:var(--red);color:#fff}#v[data-k=fair]{background:#e9e2cd}#v[data-k=bad]{background:var(--ink);color:#fff}#v[data-k=check]{background:#0a4fd6;color:#fff}
.sl{padding:16px 22px 20px}.scale{position:relative;padding-top:26px}
#fair{position:absolute;left:50%;top:0;transform:translateX(-50%);font-size:14px;font-weight:700;white-space:nowrap}#fair::after{content:"";display:block;width:3px;height:40px;margin:2px auto 0;background:var(--ink)}
#price{appearance:none;-webkit-appearance:none;width:100%;height:44px;margin:0;position:relative;background:linear-gradient(var(--line),var(--line)) center/100% 8px no-repeat}
#price::-webkit-slider-thumb{-webkit-appearance:none;width:34px;height:34px;border-radius:50%;background:var(--y);border:4px solid var(--ink)}
#price::-moz-range-thumb{width:26px;height:26px;border-radius:50%;background:var(--y);border:4px solid var(--ink)}
.ends{display:flex;justify-content:space-between;margin-bottom:14px}.act{display:flex;gap:10px}.act button{flex:1}
</style>
<section class="tag" id="tag" aria-label="Price check"><div class="tt"><p id="who"></p><div class="pr"><div class="big" id="num"></div><div class="r"><span class="s">Worth</span><b id="wth"></b><span class="s">Fee</span><b id="fe"></b></div></div></div>
<div id="v" aria-live="polite"><p class="big" id="big"></p><p id="why"></p></div>
<div class="sl"><label for="price"><b>What if the price changes? Slide it.</b></label><div class="scale"><div id="fair"></div><input id="price" type="range" step="1"></div><div class="ends s"><span id="lo"></span><span id="hi"></span></div>
<div class="act"><button id="reset">Back to the real price</button></div></div></section>
</div></div></header>
<style>
#games{padding-block:44px 20px}.find{display:flex;gap:10px;flex-wrap:wrap;margin:18px 0 12px}
#q{flex:1 1 200px;font:inherit;min-height:48px;padding:0 14px;border:2px solid var(--ink);border-radius:10px;background:#fff;color:var(--ink)}
#only[aria-pressed=true]{background:var(--red);border-color:var(--red);color:#fff}
#tabs{display:flex;gap:8px;overflow-x:auto;padding:4px 4px 16px;margin-inline:-4px}#tabs button{flex:none;border-color:var(--line)}#tabs [aria-pressed=true]{background:var(--y);border-color:var(--ink)}
#list{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,320px),1fr));gap:16px}
.g{background:#fff;border:2px solid var(--line);border-radius:16px;padding:14px}.g>p{margin-bottom:6px}
.g button{display:grid;grid-template-columns:minmax(0,1fr) auto 64px;gap:10px;align-items:center;width:100%;text-align:left;border:2px solid transparent;padding:6px 6px 6px 8px}
.g button[aria-pressed=true]{border-color:var(--ink)}.g b{font-size:17px;line-height:1.2}
.p{background:var(--y);border-radius:8px;text-align:center;font-weight:900;font-size:20px;padding:5px 0}
.m{font-size:14px;font-weight:700;color:var(--soft)}.m.good{color:var(--red)}
</style>
<main class="w"><section id="hits"><h2>Parlays that hit</h2>@@HITS@@<p class="s">We lock in one parlay of each kind every day, usually 3 legs, and count every one, win or lose. Payouts are estimates.</p></section><section id="games"><h2>Check any game</h2>
<div class="find"><input id="q" type="search" placeholder="Search a team" aria-label="Search a team"><button id="only">Only show Worth it</button></div>
<div id="tabs"></div><div id="list"></div></section>
<style>
#saved{padding-block:36px 52px}.st{display:flex;flex-wrap:wrap;gap:12px 40px;margin:16px 0 8px}.st .big{display:block;font-size:30px;margin-top:4px}.about{padding-block:36px}.about p{margin-top:8px;max-width:80ch}#log{margin-top:14px}#log li{display:flex;justify-content:space-between;align-items:center;gap:12px;border-top:2px dashed var(--line);padding:12px 0}
.how{background:var(--ink);color:#fff;padding-block:48px}.how ol{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr));gap:24px;margin-top:22px}.how h3{font-size:21px;color:var(--y);margin-bottom:4px}
footer{background:var(--y);padding-block:26px}footer p{max-width:62ch}
</style>
<section id="saved"><h2>Scoreboard</h2><div class="st">@@STATS@@</div><p class="s">Still testing. A short winning streak proves nothing, so wait for a few hundred finished bets.</p><ul id="log">@@HIST@@</ul></section></main>
<section class="how"><div class="w"><h2>How it works</h2><ol>
<li><h3>See the real value</h3><p>Sportsbooks spend all day pricing games. We take out their cut to see what a bet is worth.</p></li>
<li><h3>Compare the price</h3><p>We line that up with Kalshi's price and count the fee, so there are no surprises.</p></li>
<li><h3>Get a straight answer</h3><p>Worth it, close call, or not worth it. A good price can still lose, and we say so.</p></li></ol></div></section>
<section class="about"><div class="w"><h2>About this check</h2>@@NOTES@@</div></section>
<footer><div class="w"><p><b>Free test, not betting advice.</b> 21+. Nothing here is a promise. Most parlays lose. If betting stops being fun, call 1-800-GAMBLER.</p></div></footer>
<script>{
const $=i=>document.getElementById(i);
// team, Kalshi price, what it is worth (cents)
const G=@@DATA@@.filter(g=>g.t>Date.now()); // hide games that have started
let S={g:0,t:1,p:0,sp:"All",n:3,st:"Safer",only:false,q:""};
const SP=["All",...new Set(G.map(g=>g.sport))],N={good:"Worth it",fair:"Close call",bad:"Not worth it",check:"Check the news"};
const fee=p=>7*(p/100)*(1-p/100),f1=n=>n.toFixed(1),c=n=>+n.toFixed(1);
const judge=(p,f)=>{const e=f-p-fee(p);return{e,k:e>=6?"check":e>=1?"good":e>=-3?"fair":"bad"}};
const cur=()=>G[S.g].teams[S.t-1],esc=s=>s.replace(/[&<>"]/g,c=>"&#"+c.charCodeAt()+";");
const all=G.flatMap((g,i)=>g.teams.map(([n,p,f],t)=>({g:i,t:t+1,p,...judge(p,f)}))).sort((a,b)=>b.e-a.e);
// Today's parlays, locked in at the day's first check: [team, price, worth, sport, time, result]
const PAR=@@PAR@@,STY=["Safer","Balanced","Long shot"];
function drawPar(){
 if(!PAR[S.st]&&!S.picked)S.st=STY.find(x=>PAR[x])||STY[0];
 $("styles").innerHTML=STY.map((x,i)=>`<button id="y${i}" data-y="${x}" aria-pressed="${x==S.st}">${x}</button>`).join("");
 const P=PAR[S.st];
 if(!P){$("size").innerHTML=$("pay").innerHTML="";$("legs").innerHTML="<li>Not enough games for this one today.</li>";$("pwhy").textContent="Try another kind, or check back tomorrow for new ones.";return}
 const MAX=P.legs.length;S.n=Math.max(2,Math.min(MAX,S.n));
 const L=P.legs.slice(0,S.n),m=i=>L.reduce((a,l)=>a*l[i]/100,1)*100,p=m(1),f=m(2),pay=1000/(p+fee(p)),back=pay*f/100,good=back>=10.2;
 $("size").innerHTML=`<button id="less" data-d="-1" aria-label="Fewer legs"${S.n<=2?" disabled":""}>−</button><b aria-live="polite">${S.n} legs</b><button id="more" data-d="1" aria-label="More legs"${S.n>=MAX?" disabled":""}>+</button>`;
 $("legs").innerHTML=L.map(l=>`<li><span><b>${esc(l[0])}</b><br><span class="s">${esc(l[3])}, ${l[4]}</span></span><span class="r"><b>${c(l[1])}¢</b><br><span class="s">${l[5]?`<b>${l[5]}</b>`:`hits about ${Math.round(l[2])}%`}</span></span></li>`).join("");
 $("pay").innerHTML=[["Chance it hits",(f<10?f1(f):Math.round(f))+"%"],["$10 could pay","$"+Math.round(pay).toLocaleString("en-US")]].map(([a,b])=>`<div><span class="s">${a}</span><span class="big">${b}</span></div>`).join("");
 $("pwhy").innerHTML=`<b class="pv ${good?"good":""}">${good?"Worth it":"Just for fun"}</b> ${good?"":"The price isn't a bargain. "}Every leg has to win. If you made this bet over and over, each $10 would get back about $${back.toFixed(2)} on average. Picked ${P.made}, so prices may have moved.`}
function drawList(){const q=S.q.trim().toLowerCase();
 $("list").innerHTML=G.map((g,i)=>{if(S.sp!="All"&&g.sport!=S.sp||q&&!g.teams.some(t=>t[0].toLowerCase().includes(q))||S.only&&!g.teams.some(([,p,f])=>judge(p,f).k=="good"))return"";
 return`<div class="g"><p class="s">${g.sport}, ${g.when}</p>${g.teams.map(([n,p,f],j)=>{const k=judge(p,f).k;return`<button id="g${i}-${j+1}" data-g="${i}" data-t="${j+1}" aria-pressed="${i==S.g&&j+1==S.t}"><b>${esc(n)}</b><span class="m ${k}">${N[k]}</span><span class="p">${c(p)}¢</span></button>`}).join("")}</div>`}).join("")||`<p>No games match. Try another team or sport.</p>`}
function draw(){
 const[n,,f]=cur(),lo=Math.max(1,Math.min(Math.round(f)-15,Math.floor(S.p))),hi=Math.min(99,Math.max(Math.round(f)+15,Math.ceil(S.p))),{e,k}=judge(S.p,f),a=f1(Math.abs(e)),T=G[S.g].teams;
 drawPar();$("v").dataset.k=k;
 $("who").textContent=`${n} to beat ${cur()[3]}`;
 $("num").innerHTML=`${c(S.p)}<sup>¢</sup>`;$("num").style.fontSize=String(c(S.p)).length>2?"clamp(72px,19vw,112px)":"";$("wth").textContent=f1(f)+"¢";$("fe").textContent=f1(fee(S.p))+"¢";$("big").textContent=N[k];
 $("why").textContent=k=="check"?"That's so cheap that something may be wrong, like an injury. Look it up first.":k=="good"?`You'd pay about ${a}¢ less than it's worth, even after the fee.`:k=="fair"?(e>=0?"It's a hair cheap, but not enough to matter.":`No bargain. After the fee, you'd pay about ${a}¢ more than it's worth.`):`Skip it. After the fee, you'd pay about ${a}¢ more than it's worth.`;
 const r=$("price");r.min=lo;r.max=hi;r.value=S.p;r.setAttribute("aria-valuetext",S.p+" cents");
 $("fair").textContent=`Worth ${f1(f)}¢`;$("fair").style.left=`calc(17px + (100% - 34px)*${(f-lo)/(hi-lo)})`;$("lo").textContent=lo+"¢";$("hi").textContent=hi+"¢";
 $("tabs").innerHTML=SP.map((x,i)=>`<button id="s${i}" data-s="${x}" aria-pressed="${x==S.sp}">${x}</button>`).join("");$("only").setAttribute("aria-pressed",S.only);
 drawList();
}
const btn=e=>e.target.closest("button");
$("price").oninput=e=>{S.p=+e.target.value;draw()};
$("reset").onclick=()=>{S.p=cur()[1];draw()};
$("size").onclick=e=>{const b=btn(e);if(b){S.n+=+b.dataset.d;drawPar();($(b.id).disabled?$(b.id=="more"?"less":"more"):$(b.id)).focus()}};
$("styles").onclick=e=>{const b=btn(e);if(b){S.st=b.dataset.y;S.picked=1;S.n=3;drawPar();$(b.id).focus()}};
$("tabs").onclick=e=>{const b=btn(e);if(!b)return;const x=$("tabs").scrollLeft;S.sp=b.dataset.s;draw();$("tabs").scrollLeft=x;$(b.id).focus({preventScroll:true})};
$("only").onclick=()=>{S.only=!S.only;draw()};$("q").oninput=e=>{S.q=e.target.value;drawList()};
$("list").onclick=e=>{const b=btn(e);if(!b)return;S.g=+b.dataset.g;S.t=+b.dataset.t;S.p=cur()[1];draw();$(b.id).focus({preventScroll:true});$("tag").scrollIntoView()};
if(G.length){const b=all.find(x=>x.k!="check")||all[0];S.g=b.g;S.t=b.t;S.p=b.p;draw()}
else{drawPar();$("tag").innerHTML="<p style='padding:22px'>No games to check right now. Try again closer to game time.</p>";$("games").hidden=true}
}</script></body></html>'''


if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt: stop("Stopped.")
