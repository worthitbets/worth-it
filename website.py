#!/usr/bin/env python3
"""Worth It?: finds Kalshi bets that cost less than the sportsbooks say they're worth.

Run it:            python3 website.py
Change your key:   python3 website.py newkey

It only looks. It never places a bet. Everything is saved in a folder named GoodPrice in your
home folder. Each run uses up to 8 of your 500 free monthly credits, so 1 or 2 runs a day is fine.
"""
import csv, getpass, gzip, html, io, json, os, re, ssl, sys, unicodedata
import urllib.error, urllib.parse, urllib.request, webbrowser
from datetime import datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

HOME = Path(os.environ.get("GOODPRICE_HOME") or Path.home() / "GoodPrice")
WEB = bool(os.environ.get("ODDS_API_KEY"))      # true when it runs as the website
PARLAYS = HOME / "parlays.json"
RESULTS = HOME / "results.json"
STARTED = []         # games already under way at this check
LOCAL_CALLS = None   # set by main.py, so live calls come straight from the running server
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
# up to 10 named sportsbooks costs the same as one region
BOOKS = "pinnacle,circasports,draftkings,fanduel,betmgm,williamhill_us,fanatics,betrivers,betonlineag,bovada"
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


def judge(edge, price):
    """How good a price is, given the edge in cents after the fee."""
    if edge >= TOO_GOOD: return "check"
    if edge >= GOOD: return "good"
    return "fair" if edge >= FAIR and edge >= -0.10 * (price + fee(price)) else "bad"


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
            if -1 <= (day - NOW.astimezone(ET).date()).days <= DAYS: out.append((day, ms))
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


CODE = re.compile(r"-(\d{2}[A-Z]{3}\d{2}[A-Z0-9]*)")      # the part of a Kalshi ticker that names the game
MIN_LINE_BOOKS = 3   # sportsbooks that must have the exact same line


def kalshi_lines(series):
    """Kalshi spread or total markets, grouped by game."""
    out, cursor = {}, ""
    while True:
        q = dict(series_ticker=series, status="open", limit=1000)
        if cursor: q["cursor"] = cursor
        try: d, _ = get(KALSHI + "/markets?" + urllib.parse.urlencode(q))
        except (OSError, ValueError): return out
        for m in d.get("markets", []):
            c = CODE.search(m["ticker"])
            if c and m.get("status") == "active": out.setdefault(c[1], []).append(m)
        cursor = d.get("cursor")
        if not cursor: return out


def line_worth(game, key, side, point):
    """Cents a spread or total side is worth, and the other side, using only books with this exact line."""
    fair = []
    for b in game.get("bookmakers", []):
        if b["key"] in NOT_BOOKS or "_ex" in b["key"]: continue
        for m in b.get("markets", []):
            if m["key"] != key or len(m["outcomes"]) != 2: continue
            stamp = m.get("last_update") or b.get("last_update")
            if stamp and NOW - when(stamp) > timedelta(minutes=MAX_AGE_MIN): continue
            mine = [o for o in m["outcomes"] if o["name"] == side and o.get("point") == point]
            other = [o for o in m["outcomes"] if o["name"] != side]
            if len(mine) != 1 or len(other) != 1 or min(mine[0]["price"], other[0]["price"]) <= 1: continue
            a, z = 1 / float(mine[0]["price"]), 1 / float(other[0]["price"])
            fair.append(a / (a + z))
    if len(fair) < MIN_LINE_BOOKS: return None
    p = median(fair)
    return 100 * p, 100 * (1 - p)


def line_rows(sport, game, start, spreads, totals):
    """Every spread and over/under where Kalshi and the sportsbooks have the exact same number."""
    home, away, out = game["home_team"], game["away_team"], []
    def add(group, label, m, side, value):
        price = 100 * float(m.get(f"{side}_ask_dollars") or 0)
        if not 5 <= price <= 95: return
        edge = value - price - fee(price)
        out.append(dict(sport=sport, start=start, group=group, team=label, opponent=f"{away} vs {home}", price=price,
                        ticker=m["ticker"] + ("" if side == "yes" else "#no"), worth=value, edge=edge, kind=judge(edge, price)))
    def number(m, text):
        n = m.get("floor_strike")
        if n is None:
            x = re.search(r"(\d+(?:\.\d+)?)", text)
            n = x[1] if x else None
        try: return float(n)
        except (TypeError, ValueError): return None
    for m in totals:
        text = m.get("yes_sub_title") or m.get("title") or ""
        n = number(m, text)
        if n is None or n % 1 != 0.5 or "over" not in text.lower(): continue
        v = line_worth(game, "totals", "Over", n)
        if v: add("total", f"Over {n:g}", m, "yes", v[0]); add("total", f"Under {n:g}", m, "no", v[1])
    for m in spreads:
        text = m.get("yes_sub_title") or m.get("title") or ""
        x = re.match(r"(.+?) wins? by (?:over|more than) (\d+(?:\.\d+)?)", text, re.I)
        if not x: continue
        fits, n = [t for t in (home, away) if same_team(x[1], t)], float(x[2])
        if len(fits) != 1 or n % 1 != 0.5: continue
        team = fits[0]; opp = away if team == home else home
        v = line_worth(game, "spreads", team, -n)
        if v: add("spread", f"{team} -{n:g}", m, "yes", v[0]); add("spread", f"{opp} +{n:g}", m, "no", v[1])
    return out


def paid_plan(key):
    """Spreads and totals use 3 times the credits, so only turn them on with a paid plan. This check is free."""
    try: h = get(ODDS.rstrip("/"), {"x-api-key": key})[1]
    except (OSError, ValueError): return False
    try: return int(float(h.get("x-requests-remaining") or 0)) + int(float(h.get("x-requests-used") or 0)) > 2000
    except ValueError: return False


def check(key):
    rows, notes, left, full_plan = [], [], None, paid_plan(key)
    STARTED.clear()
    for sport, okey, series in SPORTS:
        events = kalshi_games(series)
        if not events:
            notes.append(f"{sport}: no Kalshi games found in the next {DAYS} days"); continue
        try:
            games, h = get(f"{ODDS}{okey}/odds?{f'bookmakers={BOOKS}&markets=h2h,spreads,totals' if full_plan else 'regions=us,eu&markets=h2h'}&oddsFormat=decimal", {"x-api-key": key})
        except urllib.error.HTTPError as e:
            if e.code == 401:
                stop("The Odds API said no. Your key may be wrong, or your free credits may be used up.\n"
                     "To enter the key again:  python3 website.py newkey")
            if e.code == 429: stop("Too many requests. Wait a minute and try again.")
            if e.code in (404, 422): notes.append(f"{sport}: no sportsbook odds right now"); continue
            raise
        spreads, totals = [kalshi_lines(series.replace("GAME", x)) if full_plan else {} for x in ("SPREAD", "TOTAL")]
        left, n, started, thin, seen = h.get("x-requests-remaining"), 0, 0, 0, set()
        for g in games:
            start, k = when(g["commence_time"]), match(g, events)
            if not k: continue
            seen.update(m["ticker"] for m in k.values())
            if start <= NOW:
                started += 1
                STARTED.append(dict(t=int(start.timestamp() * 1000), sport=sport, names=[g["away_team"], g["home_team"]]))
                continue
            value = worth(g)
            if not value: thin += 1; continue
            n += 1
            code = CODE.search(next(iter(k.values()))["ticker"])
            if full_plan and code: rows += line_rows(sport, g, start, spreads.get(code[1], []), totals.get(code[1], []))
            for team, m in k.items():
                price = 100 * float(m.get("yes_ask_dollars") or 0)
                if not 5 <= price <= 95: continue
                edge = value[team] - price - fee(price)
                kind = judge(edge, price)
                rows.append(dict(sport=sport, start=start, group="winner", team=team, ticker=m["ticker"], price=price,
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
        res = market_result(p["ticker"])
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
    base, _, no = ticker.partition("#")
    try: res = get(f"{KALSHI}/markets/{urllib.parse.quote(base)}")[0]["market"].get("result") or ""
    except (OSError, KeyError, ValueError): return ""
    return {"yes": "no", "no": "yes"}.get(res, res) if no else res


def daily_parlays(rows):
    """Lock in one parlay per style per day, then grade the old ones. Locked parlays never change."""
    book = json.loads(PARLAYS.read_text(encoding="utf-8")) if PARLAYS.exists() else []
    today = NOW.astimezone().date()
    for style, (lo, hi) in STYLES.items():
        if any(p["date"] == str(today) and p["style"] == style for p in book): continue
        def pool(ok):
            best = {}
            for x in rows:
                if x["group"] != "winner" or x["kind"] == "check" or not lo <= x["worth"] < hi or not ok(x["start"]): continue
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


def game_results(rows):
    """Remember every game we showed for 10 days, so saved parlays can be marked won or lost."""
    try: book = json.loads(RESULTS.read_text(encoding="utf-8"))
    except (OSError, ValueError): book = {}
    pairs = {}
    for x in rows:
        if x["group"] == "winner": pairs.setdefault((x["start"], *sorted((x["team"], x["opponent"]))), []).append(x["ticker"])
    for (start, *_), t in pairs.items():
        if not any(x in book for x in t): book[t[0]] = dict(start=start.isoformat(), other=t[1] if len(t) > 1 else "", r="")
    book = {k: v for k, v in book.items() if when(v["start"]) > NOW - timedelta(days=10)}
    for k, v in book.items():
        if not v["r"] and when(v["start"]) < NOW - timedelta(hours=1):
            v["r"] = {"yes": "won", "no": "lost", "": ""}.get(market_result(k), "void")
    RESULTS.write_text(json.dumps(book, indent=1), encoding="utf-8")
    out = {}
    for k, v in book.items():
        if v["r"]: out[k] = v["r"]
        if v["r"] and v["other"]: out[v["other"]] = {"won": "lost", "lost": "won"}.get(v["r"], "void")
    return out


# ---------- past scores for the "Why?" button (Data: SportsDataverse CC BY 4.0, and nflverse)
SDV = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download/"
NFL_NAMES = dict(x.split("=") for x in """ARI=Arizona Cardinals|ATL=Atlanta Falcons|BAL=Baltimore Ravens|BUF=Buffalo Bills|CAR=Carolina Panthers|CHI=Chicago Bears|CIN=Cincinnati Bengals|CLE=Cleveland Browns|DAL=Dallas Cowboys|DEN=Denver Broncos|DET=Detroit Lions|GB=Green Bay Packers|HOU=Houston Texans|IND=Indianapolis Colts|JAX=Jacksonville Jaguars|KC=Kansas City Chiefs|LA=Los Angeles Rams|LAC=Los Angeles Chargers|LV=Las Vegas Raiders|MIA=Miami Dolphins|MIN=Minnesota Vikings|NE=New England Patriots|NO=New Orleans Saints|NYG=New York Giants|NYJ=New York Jets|PHI=Philadelphia Eagles|PIT=Pittsburgh Steelers|SEA=Seattle Seahawks|SF=San Francisco 49ers|TB=Tampa Bay Buccaneers|TEN=Tennessee Titans|WAS=Washington Commanders""".split("|"))


def score_files(sport):
    y, m = NOW.year, NOW.month
    fall, hoops = (y if m >= 8 else y - 1), (y + 1 if m >= 9 else y)
    return {"NFL": ["https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"],
            "NBA": [f"{SDV}espn_nba_schedules/nba_schedule_{hoops}.csv"],
            "College football": [f"{SDV}cfb_schedules/cfb_schedules_{fall}.csv.gz", f"{SDV}cfb_schedules/cfb_schedules_{fall}.csv"],
            "College basketball": [f"{SDV}espn_mens_college_basketball_schedules/mbb_schedule_{hoops}.csv",
                                   f"{SDV}espn_mens_college_basketball_schedules/mbb_schedule_{hoops}.csv.gz"]}[sport]


def full(name):
    """One spelling for every source: 'San Diego St' and 'San Diego State', 'LA' and 'Los Angeles'."""
    w = words(name)
    if w[:1] == ["la"]: w = ["los", "angeles"] + w[1:]
    return tuple("state" if x == "st" and i else x for i, x in enumerate(w))


def past_scores(sport):
    """Finished games this season: (when, home name, away name, home score, away score)."""
    raw = None
    for url in score_files(sport):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "worth-it/1.0"})
            with urllib.request.urlopen(req, timeout=60) as f: raw = f.read()
            break
        except (OSError, ValueError): continue
    if not raw: print(f"Past scores: none for {sport}"); return []
    if raw[:2] == b"\x1f\x8b": raw = gzip.decompress(raw)
    out, first = [], NOW - timedelta(days=240)
    def pick(row, *names): return next((row[n] for n in names if row.get(n) not in (None, "", "NA")), None)
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8", "replace"))):
        try:
            hs = int(float(pick(row, "home_score", "home_points"))); as_ = int(float(pick(row, "away_score", "away_points")))
            day = pick(row, "gameday", "game_date_time", "date", "start_date", "game_date").replace(" ", "T")
            t = datetime.fromisoformat(day.replace("Z", "+00:00"))
            if len(day) <= 10: t = t.replace(hour=13)
            t = t if t.tzinfo else t.replace(tzinfo=ET if sport == "NFL" else timezone.utc)
        except (TypeError, ValueError, AttributeError): continue
        if hs + as_ == 0 or not first < t < NOW - timedelta(hours=3): continue
        if str(row.get("season_type", "2")) in ("1", "PRE", "preseason"): continue
        if str(row.get("status_type_completed", "true")).lower() == "false": continue
        h = pick(row, "home_display_name", "home_team_display_name", "home_team", "home_name")
        a = pick(row, "away_display_name", "away_team_display_name", "away_team", "away_name")
        if not h or not a: continue
        if sport == "NFL": h, a = NFL_NAMES.get(h, h), NFL_NAMES.get(a, a)
        out.append((t, h, a, hs, as_))
    print(f"Past scores: {len(out)} {sport} games")
    return sorted(out, key=lambda x: x[0])


def team_facts(games, name, start):
    """Last 5 games, record, average total points and days off for one team."""
    keys = {full(n) for g in games for n in g[1:3]}
    me, best = full(name), None
    for k in keys:
        if me[:len(k)] == k and (best is None or len(k) > len(best)): best = k
    if best is None: return None
    mine = [g for g in games if best in (full(g[1]), full(g[2])) and g[0] < start]
    if len(mine) < 3: return None
    rows = []
    for t, h, a, hs, as_ in reversed(mine[-10:]):
        home = full(h) == best
        rows.append([t.astimezone(ET).strftime("%b %d").replace(" 0", " "), a if home else h, hs if home else as_, as_ if home else hs, int(home)])
    n = len(rows)
    return dict(l=rows[:5], w=sum(x[2] > x[3] for x in rows), n=n, tot=round(sum(x[2] + x[3] for x in rows) / n, 1),
                f=round(sum(x[2] for x in rows) / n, 1), a=round(sum(x[3] for x in rows) / n, 1),
                rest=max(0, (start.astimezone(ET).date() - mine[-1][0].astimezone(ET).date()).days - 1), key=best)


def add_why(games):
    cache = {}
    for g in games:
        if g["sport"] not in cache:
            try: cache[g["sport"]] = past_scores(g["sport"])
            except Exception as e: print(f"Past scores failed for {g['sport']}: {type(e).__name__}"); cache[g["sport"]] = []
        A, B = g["teams"][0][0], g["teams"][0][3]
        start = datetime.fromtimestamp(g["t"] / 1000, timezone.utc)
        x, y = team_facts(cache[g["sport"]], A, start), team_facts(cache[g["sport"]], B, start)
        if not x or not y: continue
        met = [z for z in cache[g["sport"]] if {full(z[1]), full(z[2])} == {x["key"], y["key"]}]
        x["beat"] = sum((z[3] > z[4]) == (full(z[1]) == x["key"]) for z in met); y["beat"] = len(met) - x["beat"]
        for v in (x, y): del v["key"]
        g["why"] = [x, y]


def live_url():
    """The live server's address, from a file named live_url.txt. No file means live is off."""
    try: u = Path("live_url.txt").read_text().strip().rstrip("/")
    except OSError: return ""
    if u and "://" not in u: u = "https://" + u
    return u if re.fullmatch(r"https://[A-Za-z0-9.-]+", u) else ""


def signup_url():
    try: u = Path("signup_url.txt").read_text().strip()
    except OSError: return ""
    return u if re.fullmatch(r"https://[^\s\"'<>]+", u) else ""


def signup_box():
    """The Google Form's email box number, so people can sign up without leaving the site. Empty if it can't be found."""
    f, url = HOME / "signup.json", signup_url()
    if "docs.google.com/forms/" not in url: return ""
    try: old = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError): old = {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as x: page = x.read().decode("utf-8", "replace")
        data = json.loads(re.search(r"FB_PUBLIC_LOAD_DATA_\s*=\s*(.*?);\s*</script>", page, re.S)[1])
        box = next(str(q[4][0][0]) for q in data[1][1] if q[3] == 0 and q[4])
    except (OSError, ValueError, TypeError, IndexError, KeyError, StopIteration):
        print("Sign-up form: couldn't read it this time")
        return old.get("box", "") if old.get("url") == url else ""
    if not box.isdigit(): return ""
    f.write_text(json.dumps(dict(url=url, box=box)), encoding="utf-8")
    print("Sign-up form: connected")
    return box


def signup_html():
    url, e = signup_url(), html.escape
    if not url: return ""
    box = signup_box()
    if not box:
        return (f'<section class="pro"><h2>Worth It? Pro is coming</h2><p>Price alerts and more live games. Want in early?</p>'
                f'<a class="go" href="{e(url)}">Get on the list</a></section>')
    post = e(url.split("?")[0].replace("/viewform", "/formResponse"))
    return (f'<dialog id="join" aria-labelledby="jh"><h2 id="jh" tabindex="-1" autofocus>Enter your email to see the games</h2>'
            f'<p id="jp">See which Kalshi bets are priced right. It\'s free. We\'ll also tell you when Worth It? Pro is ready.</p>'
            f'<form id="jf" data-post="{post}" data-box="entry.{box}"><label for="je">Your email</label>'
            f'<input id="je" type="email" autocomplete="email" inputmode="email" placeholder="you@email.com" maxlength="200" required>'
            f'<button class="go" id="js">Show me the games</button></form><p class="s" id="jm" role="status"></p>'
            f'<button class="skip" id="jn" hidden>Go to the games anyway</button>'
            f'<p class="s">21+ only. We only email about Worth It? and never sell your email. Ask to be removed anytime.</p></dialog>')


def live_calls():
    """Save every live Worth it call and grade it, so live has a real record too."""
    f = HOME / "live_calls.json"
    try: book = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError): book = []
    if LOCAL_CALLS:
        new = LOCAL_CALLS()
        have = {c["id"] for c in book}
        for c in new if isinstance(new, list) else []:
            if isinstance(c, dict) and {"id", "ticker", "team", "price", "worth", "t"} <= c.keys() and c["id"] not in have:
                book.append({k: c[k] for k in ("id", "ticker", "team", "price", "worth", "t")} | {"r": ""})
    for c in book:
        if not c["r"]: c["r"] = {"yes": "won", "no": "lost", "": ""}.get(market_result(str(c["ticker"])), "void")
    f.write_text(json.dumps(book, indent=1), encoding="utf-8")
    return book


def payout(legs):
    """What $10 would pay if every leg wins, using the prices when it was picked."""
    p = 100.0
    for l in legs: p *= l["price"] / 100
    return 1000 / (p + fee(p))


def report(rows, log, notes, left, book, results):
    e = html.escape
    clock = lambda t: t.astimezone().strftime("%a %b %d, %I:%M %p").replace(" 0", " ")
    games = {}
    for r in rows:
        if r["group"] != "winner": continue
        g = games.setdefault((r["start"], *sorted((r["team"], r["opponent"]))),
                             dict(t=int(r["start"].timestamp() * 1000), when=clock(r["start"]), sport=r["sport"], teams=[]))
        g["teams"].append([r["team"], round(r["price"], 2), round(r["worth"], 2), r["opponent"], r["ticker"]])
    for r in rows:
        if r["group"] == "winner": continue
        away, _, home = r["opponent"].partition(" vs ")
        g = games.get((r["start"], *sorted((away, home))))
        if g: g.setdefault("lines", []).append([r["team"], round(r["price"], 2), round(r["worth"], 2), r["group"], r["ticker"]])
    data = [games[k] for k in sorted(games)]
    add_why(data)
    done = [p for p in log if p["result"] in ("won", "lost")]
    won = sum(p["result"] == "won" for p in done)
    net = 100 * won - sum(float(p["price"]) + float(p["fee"]) for p in done)
    stats = [("Finished", f"{won} won, {len(done) - won} lost" if done else "None yet"),
             ("Profit if you bought one of each", f"{'-' if net < 0 else '+'}${abs(net) / 100:.2f}" if done else "None yet")]
    calls = [c for c in live_calls() if c["r"] in ("won", "lost")]
    if calls:
        lw = sum(c["r"] == "won" for c in calls); ln = 100 * lw - sum(c["price"] + fee(c["price"]) for c in calls)
        stats += [("Live calls finished", f"{lw} won, {len(calls) - lw} lost"),
                  ("Live profit, one of each", f"{'-' if ln < 0 else '+'}${abs(ln) / 100:.2f}")]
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
        "@@LIVE@@": esc_js(live_url()),
        "@@SIGNUP@@": signup_html(),
        "@@RES@@": esc_js(results),
        "@@STARTED@@": esc_js(STARTED),
        "@@BUILT@@": str(int(NOW.timestamp())),
        "@@TIME@@": clock(NOW) + NOW.astimezone().strftime(" %Z"),
        "@@STATS@@": "".join(f'<div><span class="s">{a}</span><span class="big">{b}</span></div>' for a, b in stats),
        "@@HIST@@": "".join(f'<li><span><b>{e(p["team"])}</b> {"in" if " vs " in p["opponent"] else "to beat"} {e(p["opponent"])}<br><span class="s">'
                            f'{clock(when(p["start_utc"]))}, priced at {float(p["price"]):.0f}¢</span></span>'
                            f'<b>{e(p["result"] or "waiting")}</b></li>' for p in reversed(log[-50:])) or "<li>None yet. We only add one when the price is really good.</li>",
        "@@NOTES@@": f"<p>We compared {len(data)} games in the next {DAYS} days. Games show up here once enough "
                     "sportsbooks have posted odds, so more appear closer to game time.</p>",
        "@@DATA@@": json.dumps(data).replace("<", "\\u003c")}
    found = [dict(id=r["ticker"], n=r["team"], g=" vs ".join(sorted((r["team"], r["opponent"]))) if r["group"] == "winner" else r["opponent"], p=round(r["price"], 1))
             for r in rows if r["kind"] == "good"]
    (HOME / "deals.json").write_text(json.dumps(dict(t=int(NOW.timestamp()), deals=found)), encoding="utf-8")
    REPORT.write_text(re.sub("|".join(fill), lambda m: fill[m[0]], PAGE), encoding="utf-8")


MOVED = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Worth It?</title>
<meta http-equiv="refresh" content="0;url=@@"><style>body{font:18px/1.5 system-ui,sans-serif;background:#fffdf5;color:#17120a;display:grid;place-items:center;min-height:100vh;margin:0;text-align:center}a{color:inherit}</style></head>
<body><p><b>Worth It? has moved.</b><br><a href="@@">Go to the new site</a></p></body></html>"""


def moved():
    """GitHub no longer checks prices or shows picks. It only sends people to the member site on Railway."""
    HOME.mkdir(parents=True, exist_ok=True)
    url = live_url() or stop("live_url.txt is missing, so there's nowhere to send people.")
    REPORT.write_text(MOVED.replace("@@", html.escape(url + "/")), encoding="utf-8")
    (HOME / "deals.json").write_text('{"t":0,"deals":[]}', encoding="utf-8")
    print("Old address now points to", url)


def main():
    if os.environ.get("GITHUB_ACTIONS"): return moved()
    HOME.mkdir(parents=True, exist_ok=True)
    key = get_key(new="newkey" in sys.argv[1:])
    print("\nChecking prices...")
    try:
        rows, notes, left = check(key)
        log = keep_score(rows)
        book = daily_parlays(rows)
        results = game_results(rows)
    except urllib.error.HTTPError as e: stop(f"A website answered with error {e.code}. Try again in a few minutes.")
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLError):
            stop("Python needs its security files. Open Applications, open the Python folder,\n"
                 "double-click 'Install Certificates.command', then run this again.")
        stop("Couldn't connect. Check your internet and try again.")
    except TimeoutError: stop("A website took too long. Try again.")
    report(rows, log, notes, left, book, results)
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
header{background:var(--y);position:sticky;top:0;z-index:4}header .w{display:flex;justify-content:space-between;align-items:center;min-height:66px}
#mb{border:0;background:none;width:52px;height:52px;padding:0;margin-right:-10px;display:grid;place-items:center}#mb svg{display:block}
#menu{position:absolute;inset:100% 0 auto;background:var(--paper);border-bottom:2px solid var(--ink);box-shadow:0 14px 30px rgba(23,18,10,.18);max-height:calc(100dvh - 66px);overflow:auto}#menu .w{display:block;padding-block:6px 14px}
#menu a{display:flex;align-items:center;gap:12px;min-height:54px;border-top:2px dashed var(--line);font-size:20px;font-weight:800;color:var(--ink);text-decoration:none}#menu a:first-child{border-top:0}#menu [aria-current]::before{content:"";width:8px;height:26px;border-radius:4px;background:var(--red)}
.jump{display:grid;grid-template-columns:1fr 1fr;gap:10px}.jump button{min-height:56px;background:var(--y)}.g,#live{scroll-margin-top:86px}
.upd{margin:8px 0 22px}main section>h2:first-child{margin-top:0}
.logo{display:inline-block;font-weight:900;font-stretch:115%;font-size:22px;background:var(--red);color:#fff;padding:4px 12px;border-radius:8px;transform:rotate(-2deg)}
h1{font-size:clamp(36px,9vw,60px);margin:18px 0 8px}
main{padding-block:26px 48px}
.go2{display:inline-flex;align-items:center;min-height:44px;font-weight:700;color:var(--ink)}.t .go2{margin:0 14px 8px}
.how{background:#fff;border:2px solid var(--ink);border-radius:16px;padding:18px;margin-bottom:20px}.how ol{margin:12px 0 14px;padding:0;list-style:none;counter-reset:n;display:grid;gap:10px}.how li{counter-increment:n;display:flex;gap:12px;align-items:center}.how li::before{content:counter(n);flex:none;width:34px;height:34px;border-radius:50%;background:var(--y);font-weight:900;display:grid;place-items:center}.how h2{font-size:26px}
.sports{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}.sports [aria-pressed=true]{background:var(--y)}
.plan{background:#fff;border:2px solid var(--line);border-radius:16px;padding:18px;margin:16px 0}.plan.pp{border-color:var(--ink)}.plan h3{font-size:24px;font-weight:900}.plan li{padding:10px 0;border-top:2px dashed var(--line)}.plan li:first-child{border-top:0}.plan li b{display:block}
.nextl{background:#fff;border:2px solid var(--line);border-radius:14px;padding:14px 16px}
#fresh{position:sticky;top:66px;z-index:3;background:var(--red);color:#fff}#fresh.calm{background:var(--ink)}#fresh .w{display:flex;justify-content:space-between;align-items:center;gap:12px;padding-block:10px;line-height:1.3}#fresh button{flex:none;border:0;background:#fff;color:var(--ink)}
.new{display:inline-block;background:var(--y);border-radius:6px;padding:0 8px;font-size:14px;font-weight:800;margin-left:8px;vertical-align:2px}
.key{display:grid;gap:8px;background:#fff;border:2px solid var(--line);border-radius:14px;padding:16px;margin-bottom:20px}.key li{display:flex;gap:10px;align-items:center}
.chip{flex:none;border-radius:8px;padding:4px 10px;font-weight:800;font-size:15px;white-space:nowrap}.key .chip{width:122px;text-align:center}
.good{background:var(--red);color:#fff}.fair{background:var(--tan)}.bad{background:var(--ink);color:#fff}.check{background:#0a4fd6;color:#fff}
.f{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:16px 0}.f label{font-weight:700;font-size:15px}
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
.sty{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:16px 0}.sty button{padding:10px 6px;line-height:1.25}.sty small{display:block;font-weight:400;font-size:14px}.sty [aria-pressed=true]{background:var(--y)}
.rec{background:#fff;border:2px solid var(--ink);border-radius:16px;padding:6px 18px 18px}.rec li,.hl li,#log li{display:flex;justify-content:space-between;gap:12px;border-bottom:2px dashed var(--line);padding:12px 0}.r{text-align:right;flex:none}
.nums{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:14px 0}.nums .big{display:block;font-size:40px}
.st{display:flex;flex-wrap:wrap;gap:12px 36px;margin:14px 0 6px}.st .big{display:block;font-size:30px}
details{border-top:2px solid var(--line);margin-top:4px}summary{cursor:pointer;font-weight:700;padding:13px 0}details p{padding-bottom:14px}.faq{margin-top:34px}
#log,.hl{margin-top:8px}#t-results h2+*{margin-top:12px}.sp{margin-top:40px}footer{background:var(--y);padding-block:22px}
.near{margin:12px 0 28px;border:2px solid var(--ink);border-radius:16px;overflow:hidden;background:#fff}.near button{display:flex;width:100%;justify-content:space-between;align-items:center;gap:12px;text-align:left;border:0;border-radius:0;border-top:2px dashed var(--line);padding:12px 16px;font-weight:400}.near button:first-child{border-top:0}.near b{font-size:18px;display:block;line-height:1.25}.near span span b{display:inline;font-size:inherit}.near b.new{display:inline-block;font-size:14px;margin:4px 0}
.dgs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin-top:14px}.dgs button{padding:6px 4px;line-height:1.2;font-size:15px;min-height:52px}.dgs [aria-pressed=true]{background:var(--y)}
.add{margin:0 14px 14px}.add.in{background:var(--y)}.more{width:100%;margin-top:12px}h3.sec{font-size:20px;margin:26px 0 0}
.old li{display:flex;justify-content:space-between;gap:12px;border-bottom:2px dashed var(--line);padding:10px 0}
#bar{position:sticky;bottom:0;background:var(--ink);color:#fff;padding:10px 0 calc(10px + env(safe-area-inset-bottom,0px));z-index:2}#bar .w{display:flex;justify-content:space-between;align-items:center;gap:12px;line-height:1.25}#bar button{background:var(--y);color:var(--ink);border:0;flex:none}
.x{min-height:44px;width:44px;padding:0;font-size:20px;line-height:1;border-color:var(--line);flex:none}@media(max-width:640px){.sty{grid-template-columns:1fr 1fr}}.act{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:14px}.act button:only-child{grid-column:1/-1}.act .m{background:var(--ink);color:#fff}
.g .seg3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;padding:0 14px 12px}.seg3 button{padding:0 2px;font-size:14px}.seg3 [aria-pressed=true]{background:var(--y)}.hot{display:inline-block;width:10px;height:10px;border-radius:50%;background:var(--red);margin-left:6px}.vh{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
.ln{padding:0 14px 16px}.ln li{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:center;border-top:2px dashed var(--line);padding:10px 0}.ln li:first-child{border-top:0}
#live{margin-bottom:30px}.lv{background:#fff;border:2px solid var(--ink);border-radius:16px;margin-top:12px;overflow:hidden}.lv .hd{display:flex;justify-content:space-between;gap:10px;padding:12px 16px 4px;font-size:15px;color:var(--soft)}
.lv .tm{display:grid;grid-template-columns:minmax(0,1fr) auto auto;gap:12px;align-items:center;padding:10px 16px;border-top:2px dashed var(--line)}.lv .tm b{font-size:19px;line-height:1.2;display:block}.lv .sc{font-size:28px;font-weight:900}.lv .news{background:var(--y);padding:10px 16px;font-weight:700}
.wait{background:#fff;border:2px solid var(--ink)}.dot{display:inline-block;width:12px;height:12px;border-radius:50%;background:var(--red);margin-right:8px}
.pro{background:var(--ink);color:#fff;border-radius:16px;padding:22px;margin-top:34px}.pro p{margin:8px 0 14px}.go{display:inline-block;background:var(--y);color:var(--ink);font-weight:800;padding:12px 20px;border-radius:10px;text-decoration:none}button.go{border:0;font:inherit;font-weight:800;cursor:pointer}
#join{width:min(420px,calc(100vw - 32px));margin:auto;border:2px solid var(--ink);border-radius:20px;padding:28px 22px 20px;background:#fff;color:var(--ink)}#join::backdrop{background:rgba(23,18,10,.6)}
#join h2{outline:0;margin:0 0 8px}
#jf{margin-top:16px}#jf label{display:block;font-weight:700;margin-bottom:6px}#jf input{width:100%;font:inherit;font-size:17px;padding:14px;border:2px solid var(--ink);border-radius:12px;background:#fff;color:var(--ink)}#jf .go{width:100%;margin-top:10px;padding:15px;font-size:18px}
#join .skip{display:block;width:100%;min-height:44px;border:0;background:none;font:inherit;text-decoration:underline;cursor:pointer;margin:6px 0;color:var(--ink)}#jm{font-weight:700}#jm:empty{display:none}
.whyb{margin:0 14px 16px;width:calc(100% - 28px)}.why{margin:0 14px 16px;border-top:2px dashed var(--line);padding-top:14px}.why .two{padding:0;margin-top:10px}.why h4{margin:0;font-size:18px}
.why li{display:flex;justify-content:space-between;gap:10px;padding:5px 0;font-size:16px}.why li b{flex:none}.case{background:var(--paper);border:2px solid var(--line);border-radius:12px;padding:12px 14px}.case p{margin-top:6px}
.w1{color:#0b6b2d}.l1{color:var(--red)}
.sim{margin-top:14px;border:2px solid var(--ink);border-radius:14px;padding:14px;background:var(--paper)}.dots{display:grid;grid-template-columns:repeat(20,1fr);gap:4px;margin:10px 0}.dots i{aspect-ratio:1;border-radius:50%;background:var(--line)}.dots .h{background:var(--red)}.dots .n{background:var(--ink)}
.sim .big{font-size:30px}.run{width:100%;margin-top:14px;background:var(--red);border-color:var(--red);color:#fff;min-height:54px;font-size:19px}
.note{background:var(--y);border-radius:10px;padding:10px 14px;margin-top:12px}.worst{color:var(--red);font-weight:700}
</style></head><body>
<header><div class="w"><span class="logo">Worth It?</span><button id="mb" aria-expanded="false" aria-controls="menu" aria-label="Menu"><svg width="30" height="22" viewBox="0 0 30 22" fill="none" stroke="currentColor" stroke-width="4" stroke-linecap="round"><path id="mi" d="M2 2h26M2 11h26M2 20h26"/></svg></button></div><nav id="menu" aria-label="Menu" hidden><div class="w"><a href="#deals">Good deals</a><a href="#dogs">Underdogs</a><a href="#games">All games</a><a href="#parlays">Parlays</a><a href="#results">Results</a><a href="#help">How it works</a><a href="#pro">Account</a></div></nav></header>
<div id="fresh" role="status" hidden><div class="w"><b id="freshm"></b><button id="freshb">See it</button></div></div>
<main class="w"><h1 class="vh">Worth It?</h1>
<section id="t-deals"><div class="how" id="how" hidden><h2>How it works</h2><ol><li>Pick a game.</li><li>See if the price is good.</li><li>Check the price on Kalshi before you do anything.</li></ol><button id="howb">Got it</button></div>
<div id="live" hidden></div><h2 id="nearh">Closest to a good deal</h2><div class="near" id="near"></div>
<div class="jump"><button data-v="dogs">See underdogs</button><button data-v="games">See all games</button></div><p class="s upd" style="margin-top:14px">Checked @@TIME@@.</p></section>
<section id="t-dogs"><h2>Underdogs</h2><p id="dogt"></p><div class="dgs" id="dgs" role="group" aria-label="Kind of spot"></div><div class="near" id="dogs"></div>
</section>
<section id="t-games"><h2>All games</h2><p>Tap one to see if the price is good.</p>
<div class="sports" id="sport" role="group" aria-label="Sport"></div><div class="f"><label>Show me<select id="show"><option value="all">Big games first</option><option value="soon">Starting soonest</option><option value="best">Best prices first</option><option value="good">Only Worth it</option></select></label><label>Your bet<select id="bet"></select></label></div>
<input type="search" id="q" placeholder="Or type a team" aria-label="Type a team"><div id="list"></div></section>
<section id="t-parlays"><h2>Parlays</h2><p>A parlay is a few bets in one. <b>All of them have to win.</b></p>
<div class="sty" id="sty"></div><div id="par"></div></section>
<section id="t-pro"><h2>Your account</h2><p>You're signed in with Whop.</p>
<div class="plan"><h3>Your membership</h3><p style="margin:8px 0 12px">$19.99 a month. To cancel or change your card, go to your memberships on Whop.</p><a class="go" href="https://whop.com/" target="_blank" rel="noopener">Open Whop</a></div>
<form method="post" action="/logout"><button>Sign out</button></form><p class="s" style="margin-top:14px">Good prices still lose a lot. Only bet money you can lose.</p></section>
<section id="t-results"><h2>Parlays that hit</h2>@@HITS@@<p class="s">We lock in one parlay of each kind every day, usually 3 picks, and count every one, win or lose. Payouts are estimates.</p>
<h2 class="sp">Single bets we called Worth it</h2><div class="st">@@STATS@@</div><p class="s">Still testing. A short winning streak proves nothing.</p><ul id="log">@@HIST@@</ul></section>
@@SIGNUP@@<section id="t-help"><h2>How it works</h2><p style="margin:8px 0 16px">We check the price of each bet and tell you one of these:</p><ul class="key"><li><span class="chip good">Worth it</span>Costs less than it should.</li><li><span class="chip fair">Close call</span>Fair price, but no deal.</li><li><span class="chip bad">Not worth it</span>Costs too much. Skip it.</li></ul><h2 class="sp">Questions</h2>
<details><summary>What does 74¢ mean?</summary><p>On Kalshi, you pay 74¢ and get $1 if that team wins. If they lose, you get nothing. A higher price means they're more likely to win.</p></details>
<details><summary>How do you know if it's a good deal?</summary><p>We look at what the sportsbooks think, take out their cut, and compare that with Kalshi's price plus its fee. If Kalshi is cheaper, it's Worth it.</p></details>
<details><summary>Does Worth it mean the team will win?</summary><p>No. It only means the price is good. Good prices still lose a lot.</p></details>
<details><summary>How fresh are the prices?</summary><p>Last checked @@TIME@@, and they update about every hour, 8 AM to midnight Central. Look at Kalshi for today's price, then use the − and + buttons to match it.</p></details>
<details><summary>Why can't I find my game?</summary>@@NOTES@@</details></section></main>
<div id="bar" hidden><div class="w"><span id="bart"></span><button id="barb">See it</button></div></div>
<footer><div class="w"><p><b>Information only, not betting advice.</b> 21+. Nothing here is a promise. Most parlays lose. If betting stops being fun, call 1-800-GAMBLER.</p><p class="s" style="margin-top:8px;color:inherit">Past scores: <a href="https://github.com/sportsdataverse/sportsdataverse-data">SportsDataverse</a> (CC BY 4.0) and <a href="https://github.com/nflverse/nfldata">nflverse</a>.</p></div></footer>
<script>{
const $=i=>document.getElementById(i),esc=s=>String(s).replace(/[&<>"]/g,c=>"&#"+c.charCodeAt()+";");
// each team: [name, Kalshi price, what it's worth, opponent] in cents. Games that have started are hidden.
const ALL=@@DATA@@,G=ALL.filter(g=>g.t>Date.now());
const OLD=[...ALL.filter(g=>g.t<=Date.now()).map(g=>({t:g.t,sport:g.sport,names:[g.teams[0][0],g.teams[0][3]]})),...@@STARTED@@].filter(g=>g.t>Date.now()-4*36e5);
const LIVE_AT=@@LIVE@@;
const RES=@@RES@@; // finished games: market -> won or lost
// today's parlays: [team, price, worth, sport, time, result]
const PAR=@@PAR@@,STY={Safer:"Wins more, pays less",Balanced:"In the middle","Long shot":"Rarely wins, pays big",Mine:"Build your own, up to 10"};
const S={sport:"All",show:"all",bet:10,q:"",open:0,px:{},st:Object.keys(STY).find(k=>PAR[k])||"Safer",n:3,msg:"",undo:null};
try{S.bet=+localStorage.getItem("bet")||10}catch{}
let cart=[]; // your own parlay, saved on this device
try{const x=JSON.parse(localStorage.getItem("cart"));if(Array.isArray(x))cart=x.filter(l=>l&&l.k&&l.n&&l.p>0&&l.f>0).slice(0,10)}catch{}
const LIVE={};G.forEach((g,i)=>g.teams.forEach(([n,p,f,o,k],j)=>LIVE[k]={i,j,p,f}));
for(const l of cart)if(LIVE[l.k]){l.p=LIVE[l.k].p;l.f=LIVE[l.k].f}
const keep=()=>{try{localStorage.setItem("cart",JSON.stringify(cart))}catch{}};
// big schools go first in college basketball
const BIG=new Set("Duke Blue Devils|North Carolina Tar Heels|Kansas Jayhawks|Kentucky Wildcats|UConn Huskies|Houston Cougars|Auburn Tigers|Alabama Crimson Tide|Tennessee Volunteers|Florida Gators|Arizona Wildcats|Gonzaga Bulldogs|UCLA Bruins|USC Trojans|Michigan Wolverines|Michigan State Spartans|Indiana Hoosiers|Purdue Boilermakers|Illinois Fighting Illini|Wisconsin Badgers|Ohio State Buckeyes|Iowa Hawkeyes|Iowa State Cyclones|Baylor Bears|Texas Longhorns|Texas Tech Red Raiders|Texas A&M Aggies|Arkansas Razorbacks|LSU Tigers|Oklahoma Sooners|Oklahoma State Cowboys|Kansas State Wildcats|BYU Cougars|Virginia Cavaliers|Virginia Tech Hokies|Louisville Cardinals|Syracuse Orange|Miami Hurricanes|Florida State Seminoles|Clemson Tigers|NC State Wolfpack|Notre Dame Fighting Irish|Villanova Wildcats|St. John's Red Storm|St John's Red Storm|Marquette Golden Eagles|Creighton Bluejays|Georgetown Hoyas|Xavier Musketeers|Providence Friars|Memphis Tigers|San Diego State Aztecs|Oregon Ducks|Washington Huskies|Maryland Terrapins|Penn State Nittany Lions|Rutgers Scarlet Knights|Nebraska Cornhuskers|Minnesota Golden Gophers|Northwestern Wildcats|Georgia Bulldogs|Mississippi State Bulldogs|Ole Miss Rebels|Missouri Tigers|South Carolina Gamecocks|Vanderbilt Commodores|TCU Horned Frogs|Cincinnati Bearcats|West Virginia Mountaineers|Colorado Buffaloes|Arizona State Sun Devils|Utah Utes|Pittsburgh Panthers|Wake Forest Demon Deacons|Georgia Tech Yellow Jackets|Boston College Eagles|Stanford Cardinal|California Golden Bears|SMU Mustangs|Butler Bulldogs|Seton Hall Pirates|Saint Mary's Gaels".split("|"));
const isBig=n=>BIG.has(n.replace(/(\w) St /,"$1 State "));
// 0 today, 1 tomorrow, 2 later (Central time, like the game times shown)
const ct=t=>new Date(t).toLocaleDateString("en-CA",{timeZone:"America/Chicago"}),D0=Date.parse(ct(Date.now())),day=g=>Math.max(0,Math.min(2,Math.round((Date.parse(ct(g.t))-D0)/864e5)));
const byBig=(a,b)=>day(G[a])-day(G[b])||rank(G[a])-rank(G[b])||G[a].t-G[b].t;
const rank=g=>g.sport=="NFL"?0:g.sport=="NBA"?1:g.sport=="College football"?2:5-[g.teams[0][0],g.teams[0][3]].filter(isBig).length;
const N={good:"Worth it",fair:"Close call",bad:"Not worth it",check:"Check the news"};
const WHY={good:"Good deal. It costs less than it should.",fair:"Fair price, but you're not getting a deal.",bad:"Costs too much. Skip it.",check:"Weirdly cheap. Look for an injury or other news first."};
const fee=p=>7*(p/100)*(1-p/100),edge=(p,f)=>f-p-fee(p),kind=(e,p)=>e>=6?"check":e>=1?"good":e>=-3&&e>=-.1*(p+fee(p))?"fair":"bad",c=n=>+n.toFixed(1);
const usd=n=>"$"+(n>=100?Math.round(n).toLocaleString("en-US"):n.toFixed(2)),pays=p=>S.bet*100/(p+fee(p));
const target=f=>{for(let p=Math.floor(f);p>0;p--)if(edge(p,f)>=1)return p;return 0};
const top=g=>Math.max(...g.teams.map(([,p,f])=>{const e=edge(p,f);return e>=6?-99:e}));
const link=k=>{const e=k.split("#")[0].split("-").slice(0,-1).join("-").toLowerCase();return`<a class="go2" href="https://kalshi.com/markets/${encodeURIComponent(e.split("-")[0])}/${encodeURIComponent(e)}" target="_blank" rel="noopener">See it on Kalshi</a>`};
const pay=p=>Math.round(p+fee(p)),say=(p,f)=>`Costs <b>${pay(p)}¢</b> with the fee. Should cost about <b>${Math.round(f)}¢</b>.`;
// what has to happen for a spread or total to win
const needs=n=>{const m=n.match(/^(Over|Under) ([\d.]+)$/),x=n.match(/ ([+-])([\d.]+)$/);if(m)return m[1]=="Over"?`Wins if both teams' points add up to ${Math.ceil(+m[2])} or more.`:`Wins if both teams' points add up to ${Math.floor(+m[2])} or less.`;
 if(!x)return"";const v=+x[2];return x[1]=="-"?`They have to win by ${Math.ceil(v)} or more.`:v<1?"They just can't lose.":`They can win, or lose by ${Math.floor(v)} or less.`};
const flip=(n,g)=>{let m=n.match(/^Under (.+)$/);if(m)return`Over ${m[1]}`;m=n.match(/^(.+) \+([\d.]+)$/);const o=m&&[g.teams[0][0],g.teams[0][3]].find(t=>t!=m[1]);return o?`${o} to win by over ${m[2]}`:""};
const noTip=(l,g)=>{const f=l[4]?.endsWith("#no")?flip(l[0],g):"";return f?` On Kalshi, this is <b>No</b> on "${esc(f)}."`:""};
function team(i,j){const[n,p0,f]=G[i].teams[j],p=S.px[i+"-"+j]??p0,k=kind(edge(p,f),p),t=target(f);
 return`<div class="t"><h3>${esc(n)}</h3><div class="pr"><button id="d${i}-${j}" data-i="${i}" data-j="${j}" data-d="-1" aria-label="Lower the price">−</button><span class="big">${c(p)}¢</span><button id="u${i}-${j}" data-i="${i}" data-j="${j}" data-d="1" aria-label="Raise the price">+</button></div>
 <p class="s hint">${p==p0?"Price changed? Tap − or +":`<button class="lnk" data-i="${i}" data-j="${j}" data-d="0">Back to ${c(p0)}¢</button>`}</p>
 <div class="v ${k}" aria-live="polite"><p class="big">${N[k]}</p><p>${say(p,f)}</p>${k=="check"?`<p>${WHY.check}</p>`:""}</div>
 <ul><li>Chance to win<b>about ${Math.round(f)}%</b></li><li>$${S.bet} bet pays<b>${usd(pays(p))} if they win</b></li><li>Good deal at<b>${t?t+"¢ or less":"no price"}</b></li></ul>${link(G[i].teams[j][4])}<button class="add ${cart.some(l=>l.k==G[i].teams[j][4])?"in":""}" id="a${i}-${j}" data-a="${i}-${j}">${cart.some(l=>l.k==G[i].teams[j][4])?"In your parlay. Tap to remove":"Add to my parlay"}</button></div>`}
const wl=(v)=>`Won ${v.w} of their last ${v.n}`;
function cases(g){const[x,y]=g.why,A=g.teams[0][0],B=g.teams[0][3],me=(a,b,o)=>{const L=[];
  if(a.w>b.w)L.push(`${wl(a)}. The other team won ${b.w} of ${b.n}.`);
  const da=a.f-a.a,db=b.f-b.a;if(da>db+1)L.push(da>0?`Outscoring teams by ${da.toFixed(1)} a game lately.`:`Losing by less lately: ${(-da).toFixed(1)} a game, compared to ${(-db).toFixed(1)}.`);
  if(a.beat>b.beat)L.push(`Beat them ${a.beat==1?"once":a.beat+" times"} already this season.`);
  if(b.rest<=4&&a.rest>=b.rest+1)L.push(`More rest: ${a.rest} days off, compared to ${b.rest}.`);
  return L.length?L:["Not much in the recent scores points their way."]};
 return[[A,me(x,y)],[B,me(y,x)]]}
function why(g){const row=([d,o,u,t])=>`<li><span>${d}, ${esc(o)}</span><b class="${u>t?"w1":"l1"}">${u>t?"Won":u<t?"Lost":"Tied"} ${u}-${t}</b></li>`;
 const names=[g.teams[0][0],g.teams[0][3]],k=Math.max(...g.teams.map(([,p,f])=>edge(p,f)));
 return`<div class="why"><div class="two">${g.why.map((v,i)=>`<div><h4>${esc(names[i])}</h4><p class="s">${wl(v)}</p><ul>${v.l.map(row).join("")}</ul><p class="s">Their last ${v.n} games averaged <b>${v.tot}</b> total points.</p></div>`).join("")}</div>
 <div class="two" style="margin-top:14px">${cases(g).map(([n,L])=>`<div class="case"><h4>Case for ${esc(n)}</h4>${L.map(x=>`<p>${x}</p>`).join("")}</div>`).join("")}</div>
 <p style="margin-top:12px"><b>Bottom line:</b> everyone can see these scores, so they're already in the price. ${k>=6?"The price looks weirdly cheap, so check the news.":k>=1?"One side still looks like a good deal.":"Neither side is a good deal right now."}</p></div>`}
const gp=i=>S.grp&&(G[i].lines||[]).some(l=>l[3]==S.grp)?S.grp:"winner";
const segs=i=>G[i].lines?`<div class="seg3">${[["winner","Winner"],["spread","Spread"],["total","Over/Under"]].map(([k,n])=>`<button id="k${i}${k}" data-k="${k}" data-g="${i}" aria-pressed="${gp(i)==k}"${k!="winner"&&!G[i].lines.some(l=>l[3]==k)?" disabled style='opacity:.4'":""}>${n}${deals(G[i]).some(d=>d[3]==k)?'<i class="hot" aria-hidden="true"></i><span class="vh"> has a Worth it price</span>':""}</button>`).join("")}</div>`:"";
const lines=(i,k)=>{const L=G[i].lines.filter(l=>l[3]==k).sort((a,b)=>edge(b[1],b[2])-edge(a[1],a[2])).slice(0,6);
 return`<div class="ln"><p class="s" style="padding-bottom:4px">Best prices first.</p><ul>${L.map(l=>{const[n,p,f,,t]=l,q=kind(edge(p,f),p);return`<li><span><b>${esc(n)}</b><br>${needs(n)}<br><span class="s">${say(p,f)} $${S.bet} pays ${usd(pays(p))}.${noTip(l,G[i])}</span><br>${link(t)}</span><span class="chip ${q}">${N[q]}</span></li>`}).join("")}</ul></div>`};
const TOP=5,deals=g=>[...g.teams.map(t=>[t[0],t[1],t[2],"winner",t[4]]),...(g.lines||[])].filter(([,p,f])=>kind(edge(p,f),p)=="good").sort((a,b)=>edge(b[1],b[2])-edge(a[1],a[2]));
const jump=i=>{const d=G[i]&&deals(G[i])[0];if(d)S.grp=d[3]};
function list(){const q=S.q.trim().toLowerCase();
 let L=G.map((g,i)=>i).filter(i=>(S.sport=="All"||G[i].sport==S.sport)&&(!q||G[i].teams.some(t=>(t[0]+" "+t[3]).toLowerCase().includes(q)))&&(S.show!="good"||deals(G[i]).length));
 if(S.show=="all")L.sort(byBig);
 if(S.show=="best")L.sort((a,b)=>top(G[b])-top(G[a]));
 const O=OLD.filter(g=>(S.sport=="All"||g.sport==S.sport)&&(!q||g.names.join(" ").toLowerCase().includes(q)));
 const card=i=>{const g=G[i],on=S.open==i,[a,,,o]=g.teams[0],good=deals(g).length;
  return`<div class="g ${on?"on":""}" id="g${i}"><button class="top" id="o${i}" data-o="${i}" aria-expanded="${on}"><span><b>${esc(a)} vs ${esc(o)}</b><span class="s">${esc(g.sport)}, ${g.when}</span></span>${good?`<span class="chip good">Worth it</span>`:""}<span class="arr"><svg width="16" height="10" viewBox="0 0 16 10" fill="none" stroke="currentColor" stroke-width="3"><path d="M2 2l6 6 6-6"/></svg></span></button>${on?segs(i)+(gp(i)!="winner"?lines(i,gp(i)):`<div class="two">${g.teams.map((_,j)=>team(i,j)).join("")}</div>`)+`${g.why?`<button class="whyb" id="w${i}" data-w="${i}" aria-expanded="${S.why==i}">${S.why==i?"Hide past scores":"Why? See past scores"}</button>${S.why==i?why(g):""}`:""}`:""}</div>`};
 const cut=S.more||q||L.length<=TOP+1?L:L.slice(0,TOP),left=L.length-cut.length;
 const sec=(d,name)=>{const A=cut.filter(i=>day(G[i])==d);return A.length?`<h3 class="sec">${name}</h3>${A.map(card).join("")}`:""};
 $("list").innerHTML=((S.show=="best"?cut.map(card).join(""):sec(0,"Today")+sec(1,"Tomorrow")+sec(2,"Later"))
  ||`<p style="padding:20px 0">${!G.length?"No games to check right now. Try again closer to game time.":S.show=="good"?"Nothing is worth it right now. That's normal, because real deals are rare.":"No games match. Try another team or sport."}</p>`)+(left?`<button class="more" data-l="1">Show ${left} more games</button>`:"")+(O.length&&!left&&S.show!="good"?`<h3 class="sec">Already started</h3><p class="s">${LIVE_AT?"NFL and NBA games show up under Live now while they're being played.":"We only price games before they start."}</p><ul class="old">${O.map(g=>`<li><b>${esc(g.names[0])} vs ${esc(g.names[1])}</b><span class="s">${esc(g.sport)}</span></li>`).join("")}</ul>`:"");bar()}
// deals this device hasn't seen before get a New tag, but not on the first visit
let SEEN=null;try{SEEN=JSON.parse(localStorage.getItem("deals"))}catch{}
const isNew=k=>Array.isArray(SEEN)&&!SEEN.includes(k);
try{const now=G.flatMap(g=>deals(g).map(d=>d[4]));localStorage.setItem("deals",JSON.stringify([...new Set([...now,...(Array.isArray(SEEN)?SEEN:[])])].slice(0,200)))}catch{}
function near(){const D=G.flatMap((g,i)=>deals(g).map(d=>({i,g,d}))).sort((a,b)=>edge(b.d[1],b.d[2])-edge(a.d[1],a.d[2])).slice(0,6);
 $("nearh").textContent=D.length?"Worth it bets":"Closest to a good deal";
 if(D.length){$("near").innerHTML=D.map(({i,g,d:[n,p,f,k,id]})=>`<button data-o="${i}" data-j="${k}"><span><b>${esc(n)}${k=="winner"?" to win":""}</b>${isNew(id)?`<b class="new">New</b>`:""}<span class="s">${esc(g.teams[0][0])} vs ${esc(g.teams[0][3])}<br>${esc(g.when)}</span><span style="display:block;margin-top:4px">${needs(n)} ${say(p,f)} <b style="display:inline;font-size:inherit">$${S.bet} pays ${usd(pays(p))} if it wins.</b></span></span><span class="chip good">Worth it</span></button>`).join("");return}
 const L=G.flatMap((g,i)=>{const b=g.teams.map((t,j)=>({i,t,j,e:edge(t[1],t[2])})).filter(x=>x.e<6&&kind(x.e,x.t[1])!="bad").sort((a,b)=>b.e-a.e)[0];return b?[b]:[]}).sort((a,b)=>b.e-a.e).slice(0,3);
 $("near").innerHTML=(L.length?`<p style="padding:14px 16px">Nothing is worth it right now. That's normal, because real deals are rare. These are the closest:</p>`:"")+(L.map(({i,t,e})=>`<button data-o="${i}"><span><b>${esc(t[0])}</b><span class="s">${c(t[1])}¢ now. ${kind(e,t[1])=="good"?"That's a good deal":target(t[2])?`Good deal at ${target(t[2])}¢ or less`:"Not a deal yet"}</span></span><span class="chip ${kind(e,t[1])}">${N[kind(e,t[1])]}</span></button>`).join("")||`<p style="padding:14px 16px">${G.length?"Nothing is close to a good deal right now. That's normal. Check back near game time.":"No games to check right now."}</p>`)}
// spots by type. Underdogs under 15% are left out, because they almost never win.
const DG={dog:["Underdogs","Teams that will probably lose, but the payout makes up for it. Expect to lose more of these than you win."],pts:["Underdogs with points","They don't have to win. They can lose and you still win, as long as it's close enough."],fav:["Favorites to skip","Teams that will probably win, but Kalshi charges too much for them."]};
let dk="dog";
const in10=f=>Math.max(1,Math.min(9,Math.round(f/10)));
const edgeFor=(g,n)=>{if(!g.why)return"";const w=cases(g).find(x=>x[0]==n);return w&&!w[1][0].startsWith("Not much")?w[1][0]:""};
function dogs(){$("dgs").innerHTML=Object.entries(DG).map(([k,d])=>`<button id="dg-${k}" data-k="${k}" aria-pressed="${k==dk}">${d[0]}</button>`).join("");$("dogt").textContent=DG[dk][1];
 const A=G.flatMap((g,i)=>dk=="pts"?(g.lines||[]).filter(l=>l[3]=="spread"&&/ \+[\d.]+$/.test(l[0])).map(l=>({i,g,n:l[0],p:l[1],f:l[2],k:"spread"})):g.teams.filter(t=>dk=="dog"?t[2]>=15&&t[2]<50:t[2]>50).map(t=>({i,g,n:t[0],p:t[1],f:t[2],k:"winner"}))).map(x=>({...x,e:edge(x.p,x.f),q:kind(edge(x.p,x.f),x.p)}));
 const fav=dk=="fav",one=new Set,hit=A.filter(x=>x.q==(fav?"bad":"good")).sort((a,b)=>fav?a.e-b.e:b.e-a.e).filter(x=>!one.has(x.i)&&one.add(x.i)).slice(0,5);
 const next=fav||hit.length?[]:A.filter(x=>x.q=="fair").sort((a,b)=>b.e-a.e).filter(x=>!one.has(x.i)&&one.add(x.i)).slice(0,3);
 const row=x=>{const why=fav?"":edgeFor(x.g,x.k=="winner"?x.n:x.n.replace(/ \+[\d.]+$/,"")),t=target(x.f);return`<button data-o="${x.i}" data-j="${x.k}"><span><b>${esc(x.n)}${x.k=="winner"&&!fav?" to win":""}</b><span class="s">${esc(x.g.teams[0][0])} vs ${esc(x.g.teams[0][3])}<br>${esc(x.g.when)}</span><span style="display:block;margin-top:4px">${x.k=="spread"?needs(x.n)+" ":""}${say(x.p,x.f)} ${fav?"":`Hits about ${in10(x.f)} in 10 times. $${S.bet} pays ${usd(pays(x.p))} if it wins.`}${x.q=="fair"&&t?` Good deal at ${t}¢ or less.`:""}</span>${why?`<span style="display:block;margin-top:4px"><b>Going for them:</b> ${why}</span>`:""}</span><span class="chip ${x.q}">${N[x.q]}</span></button>`};
 $("dogs").innerHTML=(hit.length?"":`<p style="padding:14px 16px">${fav?"No favorites look overpriced right now.":next.length?"None are a good deal right now. These are the closest:":"None are close to a good deal right now. Check back near game time."}</p>`)+[...hit,...next].map(row).join("")}
const val=l=>l.f/(l.p+fee(l.p)),stats=L=>{const m=k=>L.reduce((a,l)=>a*l[k]/100,1)*100,p=m("p"),f=m("f"),win=pays(p);return{f,win,back:win*f/100}};
const pct=f=>(f<0.1?"under 0.1":f<10?f.toFixed(1):Math.round(f))+"%",few=n=>n+(n==1?" pick":" picks");
const runBtn=`<button class="run" data-x="run">Run it 100 times</button><div id="sim"></div>`;
let simT=0,SIM=null;
const legsNow=()=>S.st=="Mine"?cart.map(l=>({n:l.n,p:l.p,f:l.f})):PAR[S.st].legs.slice(0,Math.max(2,Math.min(PAR[S.st].legs.length,S.n))).map(l=>({n:l[0],p:l[1],f:l[2]}));
function run(){cancelAnimationFrame(simT);const L=legsNow(),{f,win}=stats(L),R=Array.from({length:100},()=>Math.random()*100<f);
 SIM={L,f,win,R,bet:S.bet,hits:R.filter(Boolean).length};const calm=matchMedia("(prefers-reduced-motion:reduce)").matches,T=calm?1:3200;
 $("sim").innerHTML=`<div class="sim"><p class="big" id="sh">0 hits</p><p id="sm"></p><div class="dots">${"<i></i>".repeat(100)}</div><div id="se" aria-live="polite"></div></div>`;
 const D=$("sim").querySelectorAll("i"),t0=performance.now();let done=0,h=0;$("sim").scrollIntoView({block:"nearest"});
 const step=t=>{if(!$("sh"))return;const n=Math.min(100,Math.ceil((t-t0)/T*100));for(;done<n;done++){if(R[done])h++;D[done].className=R[done]?"h":"n"}
  $("sh").textContent=`${h} ${h==1?"hit":"hits"} out of ${done}`;$("sm").textContent=`Bet ${usd(S.bet*done)}. Got back ${usd(h*win)}.`;
  if(done<100){simT=requestAnimationFrame(step);return}
  const net=h*win-SIM.bet*100;SIM.net=net;
  $("se").innerHTML=`<p><b>${mood(SIM)}</b> You're ${net>=0?"up":"down"} ${usd(Math.abs(net))}.</p><p class="s" style="margin-top:4px">It's random, so every run is different. In the long run it hits about ${pct(f)} of the time.</p><div class="act"><button data-x="run">Run it again</button><button data-x="pic">Share a picture</button></div>`};
 simT=requestAnimationFrame(step)}
const mood=({hits,net,bet})=>!hits?"Never hit. Not once.":net<-bet*30?"Your parlay is cooked.":net<0?"Close, but the odds got you.":net<bet*40?"You got a little lucky.":"You got really lucky.";
async function pic(b){const c=document.createElement("canvas");c.width=1080;c.height=1350;const x=c.getContext("2d"),F=(w,z)=>x.font=`${w} ${z}px Archivo, system-ui, sans-serif`;await document.fonts?.ready;
 x.fillStyle="#ffd91a";x.fillRect(0,0,1080,1350);x.save();x.translate(70,60);x.rotate(-.035);x.fillStyle="#d6001c";x.beginPath();x.roundRect(0,20,360,96,20);x.fill();x.fillStyle="#fff";F(900,58);x.fillText("Worth It?",34,88);x.restore();
 x.fillStyle="#17130a";F(900,92);x.fillText(`Hit ${SIM.hits} out of 100`,70,290);F(700,44);x.fillText(mood(SIM),70,356);
 for(let i=0;i<100;i++){x.fillStyle=SIM.R[i]?"#d6001c":"#17130a";x.beginPath();x.arc(94+(i%20)*47,430+Math.floor(i/20)*47,18,0,7);x.fill()}
 x.fillStyle="#17130a";F(700,40);x.fillText(`Bet ${usd(SIM.bet*100)}. Got back ${usd(SIM.hits*SIM.win)}.`,70,712);
 x.fillStyle="#fff";const n=Math.min(SIM.L.length,6),extra=SIM.L.length-n,H=(n+(extra?1:0))*58+44;x.beginPath();x.roundRect(60,750,960,H,28);x.fill();x.fillStyle="#17130a";
 SIM.L.slice(0,n).forEach((l,i)=>{F(700,38);x.fillText(l.n,96,812+i*58,760);x.textAlign="right";x.fillText(Math.round(l.f)+"%",984,812+i*58);x.textAlign="left"});if(extra){F(500,34);x.fillText(`and ${extra} more`,96,812+n*58)}
 F(700,34);x.fillText(location.host+location.pathname.replace(/\/$/,""),70,1262,940);F(500,27);x.fillText("Just a simulation. 21+. Not betting advice.",70,1306);
 c.toBlob(async B=>{const f=new File([B],"worth-it.png",{type:"image/png"});try{if(navigator.canShare?.({files:[f]}))return await navigator.share({files:[f]});const a=document.createElement("a");a.href=URL.createObjectURL(B);a.download="worth-it.png";a.click();b.textContent="Saved to downloads"}catch(e){if(e.name!="AbortError")b.textContent="Couldn't share. Try a screenshot"}},"image/png")}
function sums(L){const{f,win,back}=stats(L),good=back>=S.bet*1.02;return`<div class="nums"><div><span class="s">Chance they all win</span><span class="big">${pct(f)}</span></div><div><span class="s">$${S.bet} could pay</span><span class="big">${usd(win)}</span></div></div>
 <p><span class="chip ${good?"good":"bad"}">${good?"Worth it":"Just for fun"}</span> ${good?"The price is good, but it can still lose.":`Not a good deal. On average, $${S.bet} gets back about ${usd(back)}.`}</p>`}
const betBox=()=>`<label>Your bet<select id="bet2">${bets()}</select></label>`;
function mine(){
 if(!cart.length)return`<div class="rec"><p style="padding-top:14px"><b>Your parlay is empty.</b> Open any game and tap Add to my parlay. You can add up to 10 teams, one from each game.</p><div class="act"><button class="m" data-x="games">Pick some games</button></div></div>`;
 const open=cart.filter(l=>!RES[l.k]&&l.t>Date.now()),worst=open.length>1&&cart.length>2?open.slice().sort((a,b)=>val(a)-val(b))[0]:null,R=cart.map(l=>RES[l.k]);
 const over=R.includes("lost")?"This one missed. One of your picks lost.":R.every(x=>x=="won")?"It hit! Every pick won.":"";
 return`<div class="f">${betBox()}</div><div class="rec"><ul>${cart.map((l,i)=>`<li><span><b>${esc(l.n)}</b> to win<br><span class="s">${esc(l.sp)}, ${esc(l.w)}${RES[l.k]?"":l.t<=Date.now()?", started":`, ${c(l.p)}¢, ${Math.round(l.f)}% chance`}</span>${l==worst?`<br><span class="worst">Worst price in your parlay</span>`:""}</span>${RES[l.k]?`<b>${{won:"Won",lost:"Lost"}[RES[l.k]]||"No result"}</b>`:`<button class="x" data-r="${i}" aria-label="Remove ${esc(l.n)}">×</button>`}</li>`).join("")}</ul>
 ${over?`<p class="note"><b>${over}</b></p>`:cart.length<2?`<p style="padding-top:12px">Add at least one more team to make it a parlay.</p>`:sums(cart)+runBtn}
 ${S.msg?`<p class="note" role="status">${S.msg} <button class="lnk" data-x="undo">Undo</button></p>`:""}
 <div class="act">${worst&&!over?`<button class="m" data-x="fix">Fix my parlay</button>`:""}${over?"":`<button data-x="games">Add more</button>`}${cart.length>1&&!over?`<button data-x="share">Share</button>`:""}<button data-x="clear">Start over</button></div><p class="s" style="margin-top:10px">Saved on this device. Real Kalshi prices may be different.</p></div>`}
function par(){$("sty").innerHTML=Object.entries(STY).map(([k,d],i)=>`<button id="y${i}" data-y="${k}" aria-pressed="${k==S.st}">${k=="Mine"?`My parlay${cart.length?` (${cart.length})`:""}`:k}<small>${d}</small></button>`).join("");
 if(S.st=="Mine"){$("par").innerHTML=mine();return}
 const P=PAR[S.st];if(!P){$("par").innerHTML="<p>Not enough games for this one today. Try another kind, or come back tomorrow.</p>";return}
 const M=P.legs.length,n=Math.max(2,Math.min(M,S.n)),L=P.legs.slice(0,n);
 $("par").innerHTML=`<div class="f"><label>How many picks?<select id="n">${Array.from({length:M-1},(_,i)=>`<option value="${i+2}"${i+2==n?" selected":""}>${i+2} picks</option>`).join("")}</select></label>${betBox()}</div>
 <div class="rec"><ul>${L.map(l=>`<li><span><b>${esc(l[0])}</b> to win<br><span class="s">${esc(l[3])}, ${l[4]}</span></span><span class="r">${l[5]?`<b>${l[5]}</b>`:`<b>${Math.round(l[2])}%</b><br><span class="s">chance</span>`}</span></li>`).join("")}</ul>
 ${sums(L.map(l=>({p:l[1],f:l[2]})))}${runBtn}<div class="act"><button data-x="share">Share</button></div><p class="s" style="margin-top:10px">Picked ${P.made}. The real price may be different.</p></div>`}
function bar(){const v=location.hash=="#parlays"&&S.st=="Mine";$("bar").hidden=!cart.length||v;if(!cart.length)return;
 if(cart.some(l=>RES[l.k]=="lost")||cart.every(l=>RES[l.k])){$("bart").innerHTML="<b>Your parlay is done.</b><br>See how it went";return}
 const{f,win}=stats(cart);$("bart").innerHTML=`<b>${few(cart.length)}</b>${cart.length>1?`, ${pct(f)} chance<br>$${S.bet} could pay ${usd(win)}`:"<br>Add another to make a parlay"}`}
function changed(){keep();list();par();bar()}
function toggle(i,j){const g=G[i],[n,p,f,o,k]=g.teams[j],at=cart.findIndex(l=>l.k==k);S.msg="";
 if(at>=0){cart.splice(at,1);return changed()}
 const other=cart.findIndex(l=>g.teams.some(t=>t[4]==l.k)||l.n==o&&l.t==g.t),pick={k,n,o,sp:g.sport,w:g.when,t:g.t,p,f};
 if(other>=0)cart[other]=pick;else if(cart.length>=10){$("a"+i+"-"+j).textContent="10 is the most you can add";return}else cart.push(pick);changed()}
async function share(b){const L=legsNow(),{f,win}=stats(L),url=location.origin+"/",text=`My ${L.length}-pick parlay: ${L.map(l=>l.n).join(", ")}. About ${pct(f)} chance to hit, $${S.bet} could pay ${usd(win)}. Check yours:`;
 try{if(navigator.share)await navigator.share({text,url});else{await navigator.clipboard.writeText(text+" "+url);b.textContent="Copied. Paste it in a text"}}catch(e){if(e.name!="AbortError")b.textContent="Couldn't share. Try a screenshot"}}
const bets=()=>[...new Set([5,10,20,50,100,S.bet])].sort((a,b)=>a-b).map(b=>`<option value="${b}"${b==S.bet?" selected":""}>$${b}</option>`).join("");
function setBet(v){S.bet=+v;try{localStorage.setItem("bet",v)}catch{}$("bet").innerHTML=bets();near();dogs();list();par();bar()}
const VIEWS={deals:"Good deals",dogs:"Underdogs",games:"All games",parlays:"Parlays",results:"Results",help:"How it works",pro:"Account"};
function menu(on){$("menu").hidden=!on;$("mb").setAttribute("aria-expanded",on);$("mi").setAttribute("d",on?"M5 1l20 20M25 1L5 21":"M2 2h26M2 11h26M2 20h26")}
function tab(){const h=location.hash.slice(1),v=VIEWS[h]?h:"deals";for(const x in VIEWS){$("t-"+x).hidden=x!=v;const a=document.querySelector(`#menu [href="#${x}"]`);if(x==v)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current")}menu(false);bar()}
const go=v=>{history.pushState(null,"","#"+v);tab();scrollTo(0,0)};
const order=["NFL","NBA","College football","College basketball"],sports=()=>$("sport").innerHTML=["All",...order.filter(x=>G.some(g=>g.sport==x)),...new Set(G.map(g=>g.sport).filter(x=>!order.includes(x)))].map((x,i)=>`<button id="sp${i}" data-s="${esc(x)}" aria-pressed="${x==S.sport}">${x=="All"?"All sports":esc(x)}</button>`).join("");sports();
$("sport").onclick=e=>{const b=e.target.closest("button");if(!b)return;S.sport=b.dataset.s;S.open=-1;S.more=false;sports();$(b.id).focus();list()};$("show").onchange=e=>{S.show=e.target.value;S.open=-1;S.more=false;list()};$("bet").onchange=e=>setBet(e.target.value);$("q").oninput=e=>{S.q=e.target.value;list()};
$("mb").onclick=()=>menu($("menu").hidden);$("menu").onclick=e=>{const a=e.target.closest("a");if(a){e.preventDefault();go(a.hash.slice(1));$("mb").focus({preventScroll:true})}};
document.addEventListener("keydown",e=>{if(e.key=="Escape"&&!$("menu").hidden){menu(false);$("mb").focus()}});document.addEventListener("click",e=>{if(!$("menu").hidden&&!e.target.closest("header"))menu(false)});
document.querySelector(".jump").onclick=e=>{const b=e.target.closest("button");if(b)go(b.dataset.v)};
$("list").onclick=e=>{const b=e.target.closest("button");if(!b)return;const{o,i,j,d,a}=b.dataset;
 if(b.dataset.l){S.more=true;list();return}
 if(b.dataset.k){S.grp=b.dataset.k;list();$("k"+b.dataset.g+b.dataset.k).focus({preventScroll:true});return}
 if(b.dataset.w){S.why=S.why==+b.dataset.w?-1:+b.dataset.w;list();$("w"+b.dataset.w).focus({preventScroll:true});return}
 if(a){toggle(...a.split("-").map(Number));$("a"+a)?.focus({preventScroll:true});return}
 if(o!=null){const was=b.getBoundingClientRect().top;S.open=S.open==+o?-1:+o;if(S.open>=0)jump(S.open);list();const n=$("o"+o);scrollBy(0,n.getBoundingClientRect().top-was);n.focus({preventScroll:true});return}
 const k=i+"-"+j,p=S.px[k]??G[i].teams[j][1];if(d=="0")delete S.px[k];else S.px[k]=Math.max(1,Math.min(99,(+d>0?Math.floor(p):Math.ceil(p))+ +d));list();$(b.id||"d"+k).focus({preventScroll:true})};
$("sty").onclick=e=>{const b=e.target.closest("button");if(b){S.st=b.dataset.y;S.msg="";par();bar();$(b.id).focus()}};
$("dgs").onclick=e=>{const b=e.target.closest("button");if(b){dk=b.dataset.k;dogs();$("dg-"+dk).focus({preventScroll:true})}};
$("dogs").onclick=$("near").onclick=e=>{const b=e.target.closest("button");if(!b)return;S.sport="All";sports();S.q=$("q").value="";if(S.show=="good")S.show=$("show").value="all";S.open=+b.dataset.o;if(b.dataset.j)S.grp=b.dataset.j;S.more=true;list();go("games");$("g"+S.open).scrollIntoView({block:"start"});$("o"+S.open).focus({preventScroll:true})};
$("barb").onclick=()=>{S.st="Mine";S.msg="";par();go("parlays")};
$("par").onclick=e=>{const b=e.target.closest("button");if(!b)return;const{x,r}=b.dataset;
 if(r!=null){S.undo=cart.slice();S.msg=`Took out ${esc(cart[r].n)}.`;cart.splice(+r,1);if(!cart.length)S.msg="";return changed()}
 if(x=="games")go("games");else if(x=="share")share(b);else if(x=="run")run();else if(x=="pic")pic(b);else if(x=="undo"){cart=S.undo;S.msg="";changed()}
 else if(x=="clear"){cart=[];S.msg="";changed()}
 else if(x=="fix"){const w=cart.filter(l=>!RES[l.k]&&l.t>Date.now()).sort((a,b)=>val(a)-val(b))[0],a=stats(cart);S.undo=cart.slice();cart=cart.filter(l=>l!=w);const z=stats(cart);
  S.msg=`Took out ${esc(w.n)}. Your chance went from ${pct(a.f)} to ${pct(z.f)}, and the payout went from ${usd(a.win)} to ${usd(z.win)}.`;changed()}};
$("par").onchange=e=>{const id=e.target.id;if(id=="n"){S.n=+e.target.value;par()}else setBet(e.target.value);$(id).focus()};
addEventListener("hashchange",tab);$("bet").innerHTML=bets();S.open=-1;near();dogs();list();par();tab();
try{$("how").hidden=localStorage.getItem("how")=="1"}catch{$("how").hidden=false}
$("howb").onclick=()=>{$("how").hidden=true;try{localStorage.setItem("how","1")}catch{}};
// tell people when a bet becomes Worth it while they're here
const BUILT=@@BUILT@@,HAVE=new Set(ALL.flatMap(g=>deals(g).map(d=>d[4]))),TOLD=new Set();let freshGo=null;
function tell(msg,btn,go,calm){$("freshm").textContent=msg;$("freshb").textContent=btn;freshGo=go;$("fresh").className=calm?"calm":"";$("fresh").hidden=false;document.title=calm?"Worth It?":"(1) Worth It?"}
$("freshb").onclick=()=>{$("fresh").hidden=true;document.title="Worth It?";freshGo?.()};
const reload=t=>()=>{location.replace(location.pathname+"?u="+t+"#deals")};
async function news(){if(document.hidden)return;try{const x=await fetch("deals.json?"+Date.now(),{cache:"no-store"});if(!x.ok)return;const d=await x.json();if(!(d.t>BUILT))return;
 const n=d.deals.filter(a=>!HAVE.has(a.id));
 if(n.length)tell(`New Worth it bet: ${n[0].n}, ${n[0].g}${n.length>1?` and ${n.length-1} more`:""}`,"See it",reload(d.t));else if($("fresh").hidden)tell("New prices are in.","Update",reload(d.t),true)}catch{}}
if(location.protocol!="file:"||window.TEST){setInterval(news,6e4);document.addEventListener("visibilitychange",news);if(window.TEST)news()}
// email sign-up, saved straight into the Google Form
const J=$("join");if(J){
 let ok=false;try{ok=localStorage.getItem("join")=="yes"}catch{}
 const enter=()=>{ok=true;J.close()};if(!ok)J.showModal();
 J.addEventListener("cancel",e=>{if(!ok)e.preventDefault()});J.addEventListener("close",()=>{if(!ok)J.showModal()});
 $("jn").onclick=enter;
 $("jf").onsubmit=async e=>{e.preventDefault();const b=$("js"),m=$("jm"),F=$("jf");b.disabled=true;b.textContent="One second";m.textContent="";
  try{await fetch(F.dataset.post,{method:"POST",mode:"no-cors",body:new URLSearchParams({[F.dataset.box]:$("je").value.trim()})});
   try{localStorage.setItem("join","yes")}catch{}enter()}
  catch{m.textContent="That didn't send. Try again, or go ahead without it.";$("jn").hidden=false;b.disabled=false;b.textContent="Try again"}}}
// live games, straight from the live server
const LN={wait:"Wait",good:"Worth it",fair:"Close call",bad:"Not worth it",check:"Check the news",none:"No price"};
const ago=t=>{const s=Math.max(0,Math.round((Date.now()-t)/1e3));return s<90?s+" seconds ago":Math.round(s/60)+" minutes ago"};
let LV=null;
function drawLive(){const box=$("live");if(!LV||!Array.isArray(LV.games)||!LV.games.length){
  const n=LIVE_AT&&ALL.filter(g=>(g.sport=="NFL"||g.sport=="NBA")&&g.t>Date.now()&&g.t<Date.now()+864e5).sort((a,b)=>a.t-b.t)[0];box.hidden=!n;
  if(n)box.innerHTML=`<p class="nextl"><b>Next live game:</b> ${esc(n.teams[0][0])} vs ${esc(n.teams[0][3])}, ${esc(n.when)}</p>`;return}
 const old=Date.now()-LV.t>18e4;box.hidden=false;
 box.innerHTML=`<h2><span class="dot"></span>Live now</h2><p class="s">${old?"Live prices are paused right now. Don't trust these.":`Checked ${ago(LV.t)}. Live prices move fast, so look at Kalshi before you do anything.`}</p>`+LV.games.map(g=>`<div class="lv"><div class="hd"><span>${esc(g.sport)}</span><span>${g.odds?`Sportsbooks: ${ago(+g.odds)}`:"Waiting on sportsbooks"}</span></div>${g.teams.map(t=>{const k=old?"none":LN[t.k]?t.k:"none";return`<div class="tm"><span><b>${esc(t.n)}</b><span class="s">${t.p==null?"No Kalshi price":`${c(+t.p)}¢ now${t.w==null?"":`, should be about ${Math.round(+t.w)}¢`}`}</span></span><span class="sc">${t.s==null?"":esc(t.s)}</span><span class="chip ${k=="none"?"fair":k}">${LN[k]}</span></div>`}).join("")}${g.news&&!old?`<p class="news">${esc(g.news)}</p>`:""}</div>`).join("")}
async function pull(){if(!LIVE_AT||document.hidden)return;try{const r=await fetch(LIVE_AT+"/live.json",{cache:"no-store"});if(r.ok)LV=await r.json()}catch{}drawLive();
 if(LV&&Date.now()-LV.t<18e4)for(const g of LV.games||[])for(const t of g.teams){const k=g.id+t.n;if(t.k!="good"){TOLD.delete(k);continue}if(!TOLD.has(k)){TOLD.add(k);tell(`Live: ${t.n} just became Worth it at ${c(+t.p)}¢`,"See it",()=>{go("deals");$("live").scrollIntoView({block:"start"})})}}}
if(LIVE_AT){drawLive();pull();setInterval(pull,15e3);document.addEventListener("visibilitychange",pull)}
}</script></body></html>'''


if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt: stop("Stopped.")
