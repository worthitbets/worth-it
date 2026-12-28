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
    stats = [("Finished", f"{won} won, {len(done) - won} lost" if done else "None yet"),
             ("Profit if you bought one of each", f"{'-' if net < 0 else '+'}${abs(net) / 100:.2f}" if done else "None yet")]
    latest = {}
    for p in book: latest[p["style"]] = p
    today = str(NOW.astimezone().date())
    show = {k: dict(made=clock(when(p["made"])), legs=[[l["team"], l["price"], l["worth"], l["sport"], clock(when(l["start"])), l["result"]]
            for l in p["legs"]]) for k, p in latest.items() if p["date"] == today}
    over = [p for p in book if p["tracked"] and p["result"] in ("hit", "miss")][::-1]
    def past(p):
        legs, day = p["legs"][:p["n"]], when(p["made"]).astimezone().strftime("%b %d").replace(" 0", " ")
        return (f'<li><span><b>{e(" + ".join(l["team"] for l in legs))}</b><br><span class="s">{day}, {e(p["style"])}, {len(legs)} picks</span></span>'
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
                            f'<b>{e(p["result"] or "waiting")}</b></li>' for p in reversed(log[-50:])) or "<li>None yet. We only add one when the price is really good.</li>",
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
<meta name="description" content="Tap a game and see if the Kalshi price is a good deal.">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@75..125,400..900&display=swap" rel="stylesheet">
<style>
:root{color-scheme:light;--y:#ffd91a;--ink:#17130a;--red:#d6001c;--paper:#fffdf6;--soft:#5e5747;--line:#ded7c2;--tan:#e9e2cd}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.5 Archivo,system-ui,sans-serif;overflow-x:clip}
.w{max-width:860px;margin:auto;padding-inline:max(16px,3vw)}h1,h2,h3,p,ul{margin:0;padding:0}ul{list-style:none}
h1,h2,.big{font-weight:900;font-stretch:115%;line-height:1.05;letter-spacing:-.02em}h2{font-size:clamp(28px,6vw,38px)}
button,select,input{font:inherit;color:inherit}button{cursor:pointer;min-height:46px;border-radius:10px;border:2px solid var(--ink);background:#fff;padding:0 14px;font-weight:700}
:focus-visible{outline:3px solid #0a5cff;outline-offset:2px}.s{font-size:15px;color:var(--soft)}[hidden]{display:none!important}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
header{background:var(--y);padding-block:16px 0}
.logo{display:inline-block;font-weight:900;font-stretch:115%;font-size:22px;background:var(--red);color:#fff;padding:4px 12px;border-radius:8px;transform:rotate(-2deg)}
h1{font-size:clamp(36px,9vw,60px);margin:18px 0 8px}
.tabs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin-top:20px}
.tabs button{border-bottom:0;border-radius:12px 12px 0 0;min-height:54px;padding:0 4px;background:#ffeb80}.tabs [aria-selected=true]{background:var(--paper)}
main{padding-block:26px 48px}
.key{display:grid;gap:8px;background:#fff;border:2px solid var(--line);border-radius:14px;padding:16px;margin-bottom:20px}.key li{display:flex;gap:10px;align-items:center}
.chip{flex:none;border-radius:8px;padding:4px 10px;font-weight:800;font-size:15px;white-space:nowrap}.key .chip{width:122px;text-align:center}
.good{background:var(--red);color:#fff}.fair{background:var(--tan)}.bad{background:var(--ink);color:#fff}.check{background:#0a4fd6;color:#fff}
.f{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:16px 0}.f label{font-weight:700;font-size:15px}
select,input[type=search]{display:block;width:100%;min-height:48px;margin-top:4px;border:2px solid var(--ink);border-radius:10px;background:#fff;padding:0 10px;font-weight:500}
@media(max-width:560px){.f{grid-template-columns:1fr 1fr}.f label:first-child:nth-last-child(3){grid-column:1/-1}}
.g{background:#fff;border:2px solid var(--line);border-radius:16px;margin-top:12px;overflow:hidden}.g.on{border-color:var(--ink)}
.top{display:flex;width:100%;justify-content:space-between;align-items:center;gap:12px;border:0;text-align:left;padding:14px 16px;border-radius:0;font-weight:400}.top b{font-size:19px;line-height:1.25;display:block}
.arr{flex:none;width:34px;height:34px;border-radius:50%;background:var(--y);display:grid;place-items:center}.arr svg{transition:transform .15s}.on .arr svg{transform:rotate(180deg)}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:12px;padding:0 14px 16px}
.t{border:2px solid var(--line);border-radius:14px;overflow:hidden;display:flex;flex-direction:column}.t h3{font-size:19px;line-height:1.2;padding:14px 14px 0}
.pr{display:grid;grid-template-columns:50px 1fr 50px;align-items:center;gap:8px;padding:8px 14px}.pr button{padding:0;font-size:26px;line-height:1}.pr .big{text-align:center;font-size:52px}
.hint{text-align:center;padding:0 14px 12px;min-height:36px}.v{padding:12px 14px}.v .big{font-size:28px}
.t ul{padding:4px 14px 12px}.t li{border-top:2px dashed var(--line);padding:9px 0;display:flex;justify-content:space-between;gap:12px}.t li:first-child{border:0}.t li b{text-align:right}
.lnk{border:0;background:none;text-decoration:underline;min-height:0;padding:0;font-weight:700}
.sty{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin:16px 0}.sty button{padding:10px 6px;line-height:1.25}.sty small{display:block;font-weight:400;font-size:14px}.sty [aria-pressed=true]{background:var(--y)}
.rec{background:#fff;border:2px solid var(--ink);border-radius:16px;padding:6px 18px 18px}.rec li,.hl li,#log li{display:flex;justify-content:space-between;gap:12px;border-bottom:2px dashed var(--line);padding:12px 0}.r{text-align:right;flex:none}
.nums{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:14px 0}.nums .big{display:block;font-size:40px}
.st{display:flex;flex-wrap:wrap;gap:12px 36px;margin:14px 0 6px}.st .big{display:block;font-size:30px}
details{border-top:2px solid var(--line);margin-top:4px}summary{cursor:pointer;font-weight:700;padding:13px 0}details p{padding-bottom:14px}.faq{margin-top:34px}
#log,.hl{margin-top:8px}#t-results h2+*{margin-top:12px}.sp{margin-top:40px}footer{background:var(--y);padding-block:22px}
</style></head><body>
<header><div class="w"><span class="logo">Worth It?</span><h1>Is that bet a good deal?</h1><p>Tap a game. We'll tell you if the price is worth it. <b>Checked @@TIME@@.</b></p>
<div class="tabs" role="tablist"><button role="tab" id="tab-games" data-v="games">Games</button><button role="tab" id="tab-parlays" data-v="parlays">Parlays</button><button role="tab" id="tab-results" data-v="results">Results</button></div></div></header>
<main class="w">
<section id="t-games" role="tabpanel" aria-labelledby="tab-games">
<ul class="key"><li><span class="chip good">Worth it</span>Costs less than it should.</li><li><span class="chip fair">Close call</span>Fair price, but no deal.</li><li><span class="chip bad">Not worth it</span>Costs too much. Skip it.</li></ul>
<h2>Pick a game</h2>
<div class="f"><label>Sport<select id="sport"></select></label><label>Show me<select id="show"><option value="all">Every game</option><option value="best">Best prices first</option><option value="good">Only Worth it</option></select></label><label>Your bet<select id="bet"></select></label></div>
<input type="search" id="q" placeholder="Or type a team" aria-label="Type a team"><div id="list"></div></section>
<section id="t-parlays" role="tabpanel" aria-labelledby="tab-parlays"><h2>Today's parlays</h2><p>A parlay is a few bets in one. <b>All of them have to win.</b></p>
<div class="sty" id="sty"></div><div id="par"></div></section>
<section id="t-results" role="tabpanel" aria-labelledby="tab-results"><h2>Parlays that hit</h2>@@HITS@@<p class="s">We lock in one parlay of each kind every day, usually 3 picks, and count every one, win or lose. Payouts are estimates.</p>
<h2 class="sp">Single bets we called Worth it</h2><div class="st">@@STATS@@</div><p class="s">Still testing. A short winning streak proves nothing.</p><ul id="log">@@HIST@@</ul></section>
<section class="faq"><h2>Questions</h2>
<details><summary>What does 74¢ mean?</summary><p>On Kalshi, you pay 74¢ and get $1 if that team wins. If they lose, you get nothing. A higher price means they're more likely to win.</p></details>
<details><summary>How do you know if it's a good deal?</summary><p>We look at what the sportsbooks think, take out their cut, and compare that with Kalshi's price plus its fee. If Kalshi is cheaper, it's Worth it.</p></details>
<details><summary>Does Worth it mean the team will win?</summary><p>No. It only means the price is good. Good prices still lose a lot.</p></details>
<details><summary>How fresh are the prices?</summary><p>Last checked @@TIME@@, and they update about twice a day. Look at Kalshi for today's price, then use the − and + buttons to match it.</p></details>
<details><summary>Why can't I find my game?</summary>@@NOTES@@</details></section></main>
<footer><div class="w"><p><b>Free test, not betting advice.</b> 21+. Nothing here is a promise. Most parlays lose. If betting stops being fun, call 1-800-GAMBLER.</p></div></footer>
<script>{
const $=i=>document.getElementById(i),esc=s=>String(s).replace(/[&<>"]/g,c=>"&#"+c.charCodeAt()+";");
// each team: [name, Kalshi price, what it's worth, opponent] in cents. Games that have started are hidden.
const G=@@DATA@@.filter(g=>g.t>Date.now());
// today's parlays: [team, price, worth, sport, time, result]
const PAR=@@PAR@@,STY={Safer:"Wins more, pays less",Balanced:"In the middle","Long shot":"Rarely wins, pays big"};
const S={sport:"All",show:"all",bet:10,q:"",open:0,px:{},st:Object.keys(STY).find(k=>PAR[k])||"Safer",n:3};
try{S.bet=+localStorage.getItem("bet")||10}catch{}
const N={good:"Worth it",fair:"Close call",bad:"Not worth it",check:"Check the news"};
const WHY={good:"Good deal. It costs less than it should.",fair:"Fair price, but you're not getting a deal.",bad:"Costs too much. Skip it.",check:"Weirdly cheap. Look for an injury or other news first."};
const fee=p=>7*(p/100)*(1-p/100),edge=(p,f)=>f-p-fee(p),kind=e=>e>=6?"check":e>=1?"good":e>=-3?"fair":"bad",c=n=>+n.toFixed(1);
const usd=n=>"$"+(n>=100?Math.round(n).toLocaleString("en-US"):n.toFixed(2)),pays=p=>S.bet*100/(p+fee(p));
const target=f=>{for(let p=Math.floor(f);p>0;p--)if(edge(p,f)>=1)return p;return 0};
const top=g=>Math.max(...g.teams.map(([,p,f])=>{const e=edge(p,f);return e>=6?-99:e}));
function team(i,j){const[n,p0,f]=G[i].teams[j],p=S.px[i+"-"+j]??p0,k=kind(edge(p,f)),t=target(f);
 return`<div class="t"><h3>${esc(n)}</h3><div class="pr"><button id="d${i}-${j}" data-i="${i}" data-j="${j}" data-d="-1" aria-label="Lower the price">−</button><span class="big">${c(p)}¢</span><button id="u${i}-${j}" data-i="${i}" data-j="${j}" data-d="1" aria-label="Raise the price">+</button></div>
 <p class="s hint">${p==p0?"Price changed? Tap − or +":`<button class="lnk" data-i="${i}" data-j="${j}" data-d="0">Back to ${c(p0)}¢</button>`}</p>
 <div class="v ${k}" aria-live="polite"><p class="big">${N[k]}</p><p>${WHY[k]}</p></div>
 <ul><li>Chance to win<b>about ${Math.round(f)}%</b></li><li>$${S.bet} bet pays<b>${usd(pays(p))} if they win</b></li><li>Good deal at<b>${t?t+"¢ or less":"no price"}</b></li></ul></div>`}
function list(){const q=S.q.trim().toLowerCase();
 let L=G.map((g,i)=>i).filter(i=>(S.sport=="All"||G[i].sport==S.sport)&&(!q||G[i].teams.some(t=>(t[0]+" "+t[3]).toLowerCase().includes(q)))&&(S.show!="good"||G[i].teams.some(([,p,f])=>kind(edge(p,f))=="good")));
 if(S.show=="best")L.sort((a,b)=>top(G[b])-top(G[a]));
 $("list").innerHTML=L.map(i=>{const g=G[i],on=S.open==i,[a,,,o]=g.teams[0],good=g.teams.some(([,p,f])=>kind(edge(p,f))=="good");
  return`<div class="g ${on?"on":""}" id="g${i}"><button class="top" id="o${i}" data-o="${i}" aria-expanded="${on}"><span><b>${esc(a)} vs ${esc(o)}</b><span class="s">${esc(g.sport)}, ${g.when}</span></span>${good?`<span class="chip good">Worth it</span>`:""}<span class="arr"><svg width="16" height="10" viewBox="0 0 16 10" fill="none" stroke="currentColor" stroke-width="3"><path d="M2 2l6 6 6-6"/></svg></span></button>${on?`<div class="two">${g.teams.map((_,j)=>team(i,j)).join("")}</div>`:""}</div>`}).join("")
  ||`<p style="padding:20px 0">${!G.length?"No games to check right now. Try again closer to game time.":S.show=="good"?"Nothing is worth it right now. That's normal, because real deals are rare.":"No games match. Try another team or sport."}</p>`}
function par(){$("sty").innerHTML=Object.entries(STY).map(([k,d],i)=>`<button id="y${i}" data-y="${k}" aria-pressed="${k==S.st}">${k}<small>${d}</small></button>`).join("");
 const P=PAR[S.st];if(!P){$("par").innerHTML="<p>Not enough games for this one today. Try another kind, or come back tomorrow.</p>";return}
 const M=P.legs.length,n=Math.max(2,Math.min(M,S.n)),L=P.legs.slice(0,n),m=i=>L.reduce((a,l)=>a*l[i]/100,1)*100,p=m(1),f=m(2),win=pays(p),back=win*f/100,good=back>=S.bet*1.02;
 $("par").innerHTML=`<div class="f"><label>How many picks?<select id="n">${Array.from({length:M-1},(_,i)=>`<option value="${i+2}"${i+2==n?" selected":""}>${i+2} picks</option>`).join("")}</select></label><label>Your bet<select id="bet2">${bets()}</select></label></div>
 <div class="rec"><ul>${L.map(l=>`<li><span><b>${esc(l[0])}</b> to win<br><span class="s">${esc(l[3])}, ${l[4]}</span></span><span class="r">${l[5]?`<b>${l[5]}</b>`:`<b>${Math.round(l[2])}%</b><br><span class="s">chance</span>`}</span></li>`).join("")}</ul>
 <div class="nums"><div><span class="s">Chance they all win</span><span class="big">${f<10?f.toFixed(1):Math.round(f)}%</span></div><div><span class="s">$${S.bet} could pay</span><span class="big">${usd(win)}</span></div></div>
 <p><span class="chip ${good?"good":"bad"}">${good?"Worth it":"Just for fun"}</span> ${good?"The price is good, but it can still lose.":`Not a good deal. On average, $${S.bet} gets back about ${usd(back)}.`}</p><p class="s" style="margin-top:8px">Picked ${P.made}. The real price may be different.</p></div>`}
const bets=()=>[...new Set([5,10,20,50,100,S.bet])].sort((a,b)=>a-b).map(b=>`<option value="${b}"${b==S.bet?" selected":""}>$${b}</option>`).join("");
function setBet(v){S.bet=+v;try{localStorage.setItem("bet",v)}catch{}$("bet").innerHTML=bets();list();par()}
function tab(){const v=["parlays","results"].find(x=>"#"+x==location.hash)||"games";for(const x of["games","parlays","results"]){$("t-"+x).hidden=x!=v;$("tab-"+x).setAttribute("aria-selected",x==v)}}
$("sport").innerHTML=["All",...new Set(G.map(g=>g.sport))].map(x=>`<option value="${x}">${x=="All"?"All sports":x}</option>`).join("");
$("sport").onchange=e=>{S.sport=e.target.value;S.open=-1;list()};$("show").onchange=e=>{S.show=e.target.value;S.open=-1;list()};$("bet").onchange=e=>setBet(e.target.value);$("q").oninput=e=>{S.q=e.target.value;list()};
document.querySelector(".tabs").onclick=e=>{const b=e.target.closest("button");if(b){history.replaceState(null,"","#"+b.dataset.v);tab()}};
$("list").onclick=e=>{const b=e.target.closest("button");if(!b)return;const{o,i,j,d}=b.dataset;
 if(o!=null){const was=b.getBoundingClientRect().top;S.open=S.open==+o?-1:+o;list();const n=$("o"+o);scrollBy(0,n.getBoundingClientRect().top-was);n.focus({preventScroll:true});return}
 const k=i+"-"+j,p=S.px[k]??G[i].teams[j][1];if(d=="0")delete S.px[k];else S.px[k]=Math.max(1,Math.min(99,(+d>0?Math.floor(p):Math.ceil(p))+ +d));list();$(b.id||"d"+k).focus({preventScroll:true})};
$("sty").onclick=e=>{const b=e.target.closest("button");if(b){S.st=b.dataset.y;par();$(b.id).focus()}};
$("par").onchange=e=>{const id=e.target.id;if(id=="n"){S.n=+e.target.value;par()}else setBet(e.target.value);$(id).focus()};
addEventListener("hashchange",tab);$("bet").innerHTML=bets();tab();list();par();
}</script></body></html>'''


if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt: stop("Stopped.")
