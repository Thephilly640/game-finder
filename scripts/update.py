#!/usr/bin/env python3
"""Automatic data refresh for Game Finder. Runs on GitHub every 15 minutes (no one has to ask).
Pulls from ESPN's core data feed (standard library only) and writes data.json (+ rosters.json daily):
  * every run: finished scores + records, AP ranks, spreads for the next ~8 days
  * about every 3 hours: schedule sync (new games, time changes, TV channels) for NFL, college, NBA, NASCAR, F1
  * racing results (winner + top 10) as races finish
  * once a day: rosters for every NFL team (Fantasy)
Anything it cannot match is skipped, never guessed."""
import json, re, os, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = "https://sports.core.api.espn.com/v2/sports/"
FB = CORE + "football/leagues/"
RC = CORE + "racing/leagues/"
GF = CORE + "golf/leagues/"
BB = CORE + "basketball/leagues/"
SITE = "https://site.api.espn.com/apis/site/v2/sports/football/"
NBA_DAYS = 14  # NBA shows the next 14 days (about 12 games a day)
NBA_KEEP = 7   # and keeps 7 days of finished games
ALIAS = {"Massachusetts": "UMass", "Connecticut": "UConn", "Hawai'i": "Hawaii", "San José State": "San Jose State",
         "App State": "Appalachian State"}
NET = {"USA Net": "USA Network", "CBSSN": "CBS Sports Network", "FS1": "FS1", "BTN": "Big Ten Network",
       "SECN": "SEC Network", "ACCN": "ACC Network", "truTV": "TNT / truTV", "TNT": "TNT / truTV", "NFLN": "NFL Network",
       "NFL Net": "NFL Network", "Fox": "FOX", "Prime": "Prime Video", "CW": "The CW"}
NBA_NATIONAL = {"ABC", "ESPN", "ESPN2", "NBC", "NBC / Peacock", "Peacock", "NBCSN", "NBCSN / NBC", "NBA TV", "Prime Video"}
ERRORS = []
_n = datetime.now(ET)
SEASON = _n.year if _n.month >= 7 else _n.year - 1  # football season year
_cache = {}

def get(url, quiet=False):
    if not url:
        return None
    url = url.replace("http://", "https://")
    if url in _cache:
        return _cache[url]
    err = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 game-finder"})
            with urllib.request.urlopen(req, timeout=30) as r:
                _cache[url] = json.load(r)
                return _cache[url]
        except Exception as e:
            err = e
            if "404" in str(e):
                break
            time.sleep(1.5 * (attempt + 1))
    if not quiet:
        ERRORS.append(url.replace(CORE, "")[:90] + " -> " + str(err)[:70])
    return None

def ref(o): return (o or {}).get("$ref")
def pmap(fn, items, workers=12):
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))
def parse_dt(iso): return datetime.fromisoformat(iso.replace("Z", "+00:00"))
def et_date(iso): return parse_dt(iso).astimezone(ET).strftime("%Y-%m-%d")
def et_iso(iso): return parse_dt(iso).astimezone(ET).isoformat(timespec="seconds")
def split_teams(ev): return [t.strip() for t in re.split(r"\s+(?:at|vs\.)\s+", re.sub(r"\(.*?\)", "", ev))]
def tid_of(url):
    m = re.search(r"/teams/(\d+)", url or "")  # TBD / placeholder teams have no numeric id
    return m.group(1) if m else ""

def team_name(url, lg, names):
    tid = tid_of(url)
    if not tid:
        return ""
    key = lg + ":" + tid
    if key not in names:
        t = get(url) or {}
        n = (t.get("name") if lg in ("nfl", "nba") else t.get("location")) or ""
        if n:
            names[key] = ALIAS.get(n, n)
    return names.get(key, "")

def network(comp, lg="", teams=None):
    """Best TV network string for a competition."""
    b = get(ref(comp.get("broadcasts"))) if ref(comp.get("broadcasts")) else None
    items = sorted((b or {}).get("items", []), key=lambda x: x.get("priority", 99))
    tv = [i for i in items if (i.get("type") or {}).get("shortName") == "TV" and (i.get("market") or {}).get("type", "National") == "National"]
    pick = tv or [i for i in items if (i.get("type") or {}).get("shortName") != "TV"][:1]
    names = []
    for i in pick[:2]:
        n = i.get("station") or (i.get("media") or {}).get("shortName") or ""
        n = NET.get(n, n)
        if n and n not in names:
            names.append(n)
    if lg == "nba":  # ESPN also lists every team's local stream (Bucks App, DAZN, ClipperVision...): show national channels only
        names = [n for n in names if n in NBA_NATIONAL]
    if lg == "nba" and not names:  # no national channel: show the home and away local TV channels (not streaming apps)
        loc = {"Home": [], "Away": []}
        for i in items:
            m = (i.get("market") or {}).get("type")
            if (i.get("type") or {}).get("shortName") == "TV" and m in loc:
                n = i.get("station") or (i.get("media") or {}).get("shortName") or ""
                if n and n not in loc[m]:
                    loc[m].append(n)
        local = []
        for side, team in (("Home", (teams or ("", ""))[1]), ("Away", (teams or ("", ""))[0])):
            for n in loc[side][:1]:
                if n and n not in [x.split(": ")[-1] for x in local]:
                    local.append((team + ": " if team else "") + n)
        if local:  # home team first, each channel labeled with its team
            return " / ".join(reversed(local)) if len(local) == 2 and local[0].startswith((teams or ("", ""))[0] + ":") else " / ".join(local), False
    s = " / ".join(names)
    if lg in ("nfl", "nba") and s == "NBC":
        s = "NBC / Peacock"
    return s, bool(tv)

def fetch_weather(names, today):
    """ESPN's forecast for NFL and college games from the last 7 days to the next 9: {(date, teams): [temp F, text, condition id]} (dome games: [None, "Indoors", 0])."""
    out = {}
    jobs = [(lg, slug, extra, today + timedelta(days=i)) for lg, slug, extra in (("nfl", "nfl", ""), ("ncaa", "college-football", "&groups=80")) for i in range(-7, 10)]
    # ESPN's scoreboard takes one date at a time (a date range gets HTTP 400)
    boards = pmap(lambda j: get(SITE + f"{j[1]}/scoreboard?dates={j[3]:%Y%m%d}&limit=500{j[2]}") or {}, jobs)
    for (lg, slug, extra, day), sb in zip(jobs, boards):
        for ev in sb.get("events", []):
            try:
                c = ev["competitions"][0]
                nm = []
                for x in c["competitors"]:
                    t = x["team"]
                    raw = (t.get("name") if lg == "nfl" else t.get("location")) or ""
                    nm.append(names.get(lg + ":" + str(t.get("id"))) or ALIAS.get(raw, raw))
                if len(nm) != 2 or not all(nm):
                    continue
                w = ev.get("weather") or c.get("weather") or {}
                if (c.get("venue") or ev.get("venue") or {}).get("indoor"):
                    val = [None, "Indoors", 0]
                elif w.get("temperature") is not None:
                    val = [round(w["temperature"]), w.get("displayValue") or "", int(w.get("conditionId") or 0)]
                else:
                    continue
                out[(et_date(ev["date"]), frozenset(nm))] = val
            except Exception:
                continue
    return out

def read_event(url, lg, names):
    ev = get(url)
    if not ev:
        return None
    try:
        c = ev["competitions"][0]
        comp = {x["homeAway"]: x for x in c["competitors"]}
        out = dict(lg=lg, iso=et_iso(ev["date"]), date=et_date(ev["date"]), neutral=bool(c.get("neutralSite")), c=c, comp=comp,
                   turl={k: ref(v["team"]) for k, v in comp.items()})
        out["away"] = team_name(out["turl"]["away"], lg, names)
        out["home"] = team_name(out["turl"]["home"], lg, names)
        return out
    except Exception as e:
        ERRORS.append("event parse " + url[-40:] + ": " + str(e)[:60])
        return None

def detail(e):
    c, comp = e["c"], e["comp"]
    st = get(ref(c.get("status"))) or {}
    done = bool((st.get("type") or {}).get("completed"))
    e["completed"], e["ot"] = done, int((st.get("period") or 4) > 4)
    def sc(side):
        j = get(ref(comp[side].get("score"))) or {}
        return int(float(j.get("value") or 0))
    def rc(side):
        j = get(ref(comp[side].get("record"))) or {}
        for it in j.get("items", []):
            if it.get("name") == "overall" or it.get("type") == "total":
                return it.get("summary") or ""
        return ""
    e["ascore"], e["hscore"] = (sc("away"), sc("home")) if done else (0, 0)
    e["arec"], e["hrec"] = rc("away"), rc("home")
    e["spread"] = None
    if not done and not e.get("far") and c.get("odds") and ref(c["odds"]):
        o = None
        for n in range(3):  # the odds feed sometimes comes back empty on the first try
            o = get(ref(c["odds"]) + ("&" if "?" in ref(c["odds"]) else "?") + "r=%d" % n)
            if o and o.get("items"):
                break
        items = (o or {}).get("items") or []
        if items:
            d = (items[0].get("details") or "").strip()
            m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*$", d)
            if d.upper() in ("EVEN", "PK", "PICK"):
                e["spread"] = "PK"
            elif m:
                line = re.sub(r"\.0+$", "", "-" + m.group(1).lstrip("+-"))
                fav = "home" if (items[0].get("homeTeamOdds") or {}).get("favorite") else "away" if (items[0].get("awayTeamOdds") or {}).get("favorite") else None
                if fav:
                    e["spread"] = e[fav] + " " + line
    note = ""
    if e["neutral"]:
        addr = (c.get("venue") or {}).get("address") or {}
        note = "Neutral site: " + ", ".join(x for x in (addr.get("city"), addr.get("state") or addr.get("country")) if x)
    e["note"] = note
    return e

def ap_ranks(names):
    for wk in range(16, 0, -1):  # newest AP poll of the season
        j = get(CORE + f"football/leagues/college-football/seasons/{SEASON}/types/2/weeks/{wk}/rankings/1", quiet=True)
        if j and j.get("ranks"):
            return {team_name(ref(r["team"]), "ncaa", names): r.get("current") for r in j["ranks"] if team_name(ref(r["team"]), "ncaa", names)}, (j.get("date") or "")[:10]
    return {}, ""

# ---------------------------------------------------------------- schedule sync
NATIONAL_OK = {"ABC", "CBS", "NBC / Peacock", "NBC", "FOX", "ESPN", "ESPN2", "ESPNU", "FS1", "FS2", "Big Ten Network", "SEC Network",
               "ACC Network", "CBS Sports Network", "The CW", "TNT / truTV", "USA Network", "ESPN / ABC"}

FOX_FIX = re.compile(r"\bFox\b")
NATIONAL_PARTS = {p for n in NATIONAL_OK for p in n.split(" / ")}  # "ABC / ESPN" and "ESPN / ABC" are the same pair of channels
def carried(net, is_tv):
    """College games are listed only when they are on national TV."""
    return bool(is_tv and net and all(p in NATIONAL_PARTS for p in FOX_FIX.sub("FOX", net).split(" / ")))

RANKED = {}  # AP rank by college team, filled before the schedule sync
TBD_NOTE = "Kickoff time TBD"

def tbd_row(e, lg):
    """ESPN has no kickoff time yet. Still list NFL games and games with an AP-ranked team in the next 8 days, as 'TBD'."""
    d = parse_dt(e["iso"]).date()
    today = datetime.now(ET).date()
    if lg not in ("nfl", "ncaa") or not (today <= d <= today + timedelta(days=8)):
        return None
    if lg == "ncaa" and not any(RANKED.get(x) for x in (e["away"], e["home"])):
        return None
    ev = e["away"] + (" vs. " if e["neutral"] else " at ") + e["home"]
    return ["", datetime(d.year, d.month, d.day, 12, 0, tzinfo=ET).isoformat(), {"nfl": 195}.get(lg, 210), lg, ev, TBD_NOTE, "", ""]

def placeholder(iso):
    """ESPN uses 00:00 / 23:59 ET when the real kickoff time is not set yet."""
    return iso[11:16] in ("00:00", "23:59", "00:01")

def sync_football(lg, slug, days, names, static_rows, base=FB):
    today = datetime.now(ET).date()
    rng = f"{today:%Y%m%d}-{today + timedelta(days=days):%Y%m%d}"
    lst = get(base + f"{slug}/events?dates={rng}&limit=600")
    urls = [ref(i) for i in (lst or {}).get("items", []) if ref(i)]
    evs = [x for x in pmap(lambda u: read_event(u, lg, names), urls) if x]
    out = []
    by_teams = {}
    for g in static_rows:
        if g[2] == lg:
            by_teams.setdefault(frozenset(split_teams(g[3])), []).append(g)
    have_day = {(t, parse_dt(g[0]).date()) for g in static_rows if g[2] == lg for t in split_teams(g[3])}
    def one(e):
        net, is_tv = network(e["c"], lg, (e["away"], e["home"]))
        teams = frozenset((e["away"], e["home"]))
        if "" in teams:
            return None
        cands = by_teams.get(teams, [])
        cands = [g for g in cands if abs((parse_dt(g[0]).date() - parse_dt(e["iso"]).date()).days) <= 10]
        if cands:
            g = min(cands, key=lambda g: abs((parse_dt(g[0]) - parse_dt(e["iso"])).total_seconds()))
            ph = placeholder(e["iso"])
            new_iso = g[0] if ph or parse_dt(g[0]) == parse_dt(e["iso"]) else e["iso"]
            new_net = net if (net and net != "TBD" and not ph and (is_tv or not g[5]) and net != g[5]) else g[5]
            if new_iso != g[0] or new_net != g[5]:
                note = "" if "TBD" in g[4] and not ph and new_net not in ("", "TBD") else g[4]  # time and channel are set now
                return [g[0] + "|" + g[3], new_iso, g[1], lg, g[3], note, new_net, ""]
            return None
        # a game the app does not have yet (skip it if a team already has a game that day under another spelling)
        if any((t, parse_dt(e["iso"]).date()) in have_day for t in teams):
            return None
        if placeholder(e["iso"]):
            return tbd_row(e, lg)
        if lg == "ncaa":
            net = FOX_FIX.sub("FOX", net)  # ESPN spells it "Fox"; the allowlist and static rows use "FOX"
            if not carried(net, is_tv):
                return None
        sep = " vs. " if e["neutral"] else " at "
        ev = e["away"] + sep + e["home"]
        note = ""
        return ["", e["iso"], {"nfl": 195, "nba": 150}.get(lg, 210), lg, ev, note, net, ""]
    return [r for r in pmap(one, evs) if r]

def sync_racing(names, static_rows, xup):
    today = datetime.now(ET).date()
    rng = f"{today - timedelta(days=1):%Y%m%d}-{today + timedelta(days=75):%Y%m%d}"
    out, races = [], []
    for slug, lg, sub in (("nascar-premier", "nascar", "cup"), ("nascar-secondary", "nascar", "oreilly"),
                          ("nascar-truck", "nascar", "truck"), ("f1", "f1", "")):
        lst = get(RC + f"{slug}/events?dates={rng}&limit=100")
        for it in (lst or {}).get("items", []):
            ev = get(ref(it))
            if not ev:
                continue
            comps = ev.get("competitions") or []
            comp = next((c for c in comps if (c.get("type") or {}).get("abbreviation") == "Race"), None) or (comps[0] if comps else None)
            if not comp or not comp.get("date"):
                continue
            iso = et_iso(comp["date"])
            if placeholder(iso):
                continue
            net, is_tv = network(comp)
            # find the matching row the app already has (same series, same ET day +/- 1)
            pool = [r for r in (static_rows if sub in ("cup", "") else xup) if (r[2] == lg if sub in ("cup", "") else r[1] == sub)]
            tgt = None
            for r in pool:
                rd = parse_dt(r[0] if sub in ("cup", "") else r[0]).date()
                if abs((rd - parse_dt(iso).date()).days) <= 1:
                    tgt = r
            if tgt:
                cur_iso, cur_net = tgt[0], (tgt[5] if sub in ("cup", "") else tgt[4])
                new_net = net if net and is_tv else cur_net
                if parse_dt(cur_iso) != parse_dt(iso) or new_net != cur_net:
                    event = tgt[3] if sub in ("cup", "") else tgt[2]
                    note = tgt[4] if sub in ("cup", "") else tgt[3]
                    out.append([cur_iso + "|" + event, iso, 210 if lg == "nascar" else 120, lg, event, note, new_net, "" if sub in ("cup", "") else sub])
            elif parse_dt(iso) > datetime.now(ET):
                venue = (get(ref((ev.get("venues") or [{}])[0])) or {}).get("fullName", "")
                out.append(["", iso, 210 if lg == "nascar" else 120, lg, ev.get("name", "Race"), venue, net, sub if lg == "nascar" else ""])
    return out

NASCAR_FEED = "https://cf.nascar.com/"
NASCAR_SERIES = {"cup": 1, "oreilly": 2, "truck": 3}

def lap_gap(n):
    return "+%d lap%s" % (n, "" if n == 1 else "s")

def nascar_gaps(sub, date):
    """{car number: gap string} for a finished NASCAR race, from NASCAR's own results feed (ESPN has no gaps for NASCAR)."""
    sid = NASCAR_SERIES.get(sub)
    if not sid:
        return {}
    rl = get(f"{NASCAR_FEED}cacher/2026/{sid}/race_list_basic.json", quiet=True)
    race = next((r for r in (rl if isinstance(rl, list) else []) if (r.get("race_date") or "")[:10] == date), None)
    if not race:
        return {}
    lf = get(f"{NASCAR_FEED}live/feeds/series_{sid}/{race['race_id']}/live_feed.json", quiet=True) or {}
    veh = sorted([v for v in lf.get("vehicles", []) if v.get("running_position")], key=lambda v: v["running_position"])
    if not veh:
        return {}
    lead_laps = veh[0].get("laps_completed") or 0
    out = {}
    for v in veh[1:]:
        down = lead_laps - (v.get("laps_completed") or 0)
        d = v.get("delta")
        if down > 0:
            out[str(v.get("vehicle_number"))] = lap_gap(down)
        elif isinstance(d, (int, float)) and d > 0:
            out[str(v.get("vehicle_number"))] = "+%.3f" % d
    return out

def f1_gap(c):
    """Gap to the winner for one F1 classification row, from ESPN's stats."""
    st = get(ref(c.get("statistics")), quiet=True) or {}
    stats = {x.get("name"): x for cat in (st.get("splits") or {}).get("categories", []) for x in cat.get("stats", [])}
    laps = (stats.get("behindLaps") or {}).get("value") or 0
    if laps > 0:
        return lap_gap(int(laps))
    t = stats.get("behindTime") or {}
    if (t.get("value") or 0) > 0:
        dv = str(t.get("displayValue") or "")
        return dv if dv.startswith("+") else "+" + dv
    return ""

def racing_results(names, known, back=14):
    """Winner + top 10 for races that have finished and are not already in the app."""
    today = datetime.now(ET).date()
    rng = f"{today - timedelta(days=back):%Y%m%d}-{today:%Y%m%d}"
    res = []
    for slug, lg, sub in (("nascar-premier", "nascar", "cup"), ("nascar-secondary", "nascar", "oreilly"),
                          ("nascar-truck", "nascar", "truck"), ("f1", "f1", "")):
        lst = get(RC + f"{slug}/events?dates={rng}&limit=100")
        for it in (lst or {}).get("items", []):
            ev = get(ref(it))
            if not ev:
                continue
            comps = ev.get("competitions") or []
            comp = next((c for c in comps if (c.get("type") or {}).get("abbreviation") == "Race"), None) or (comps[0] if comps else None)
            if not comp:
                continue
            st = get(ref(comp.get("status"))) or {}
            if not (st.get("type") or {}).get("completed"):
                continue
            d = et_date(comp["date"])
            if (lg, sub, d) in known:
                continue
            cc = comp.get("competitors")
            if isinstance(cc, list) and cc:
                items = cc
            else:
                cl = get(ref(cc)) if ref(cc) else get(f"{RC}{slug}/events/{ev.get('id')}/competitions/{comp.get('id')}/competitors?limit=60")
                items = (cl or {}).get("items", [])
            rows = [c for c in items if c.get("order")]
            rows.sort(key=lambda c: c["order"])
            top = []
            gaps = nascar_gaps(sub, d) if lg == "nascar" else {}
            for c in rows[:10]:
                a = get(ref(c.get("athlete"))) or {}
                v = c.get("vehicle") or {}
                if lg == "nascar":
                    team = ("#" + str(v.get("number")) if v.get("number") else "") + (" " + v["team"] if v.get("team") else "") + (" " + v["manufacturer"] if v.get("manufacturer") else "")
                else:
                    team = v.get("manufacturer") or v.get("team") or ""
                if c.get("order") == 1:
                    gap = ""
                elif lg == "nascar":
                    gap = gaps.get(str(v.get("number")), "")
                else:
                    gap = f1_gap(c)
                top.append([a.get("fullName") or a.get("displayName") or "?", team.strip(), gap])
            if len(top) < 3:
                continue
            venue = (get(ref((ev.get("venues") or [{}])[0])) or {}).get("fullName", "")
            res.append([d, lg, sub, ev.get("name", "Race"), venue, top])
    return res


# ---------------------------------------------------------------- golf (PGA Tour and LIV)
def golf_net(comp):
    b = get(ref(comp.get("broadcasts"))) if ref(comp.get("broadcasts")) else None
    out = []
    for i in sorted((b or {}).get("items", []), key=lambda x: x.get("priority", 99)):
        if (i.get("market") or {}).get("type", "National") != "National":
            continue
        n = i.get("station") or (i.get("media") or {}).get("shortName") or ""
        n = NET.get(n, n)
        if n and n not in out:
            out.append(n)
    out.sort(key=lambda n: n == "ESPN+")  # streaming last
    return " / ".join(out[:3])

def golf_top(slug, ev, comp):
    cc = comp.get("competitors")
    if isinstance(cc, list) and cc:
        items = cc
    else:
        cl = get(ref(cc)) if ref(cc) else get(f"{GF}{slug}/events/{ev.get('id')}/competitions/{comp.get('id')}/competitors?limit=200")
        items = (cl or {}).get("items", [])
    rows = sorted([c for c in items if c.get("order")], key=lambda c: c["order"])[:10]
    def one(c):
        a = get(ref(c.get("athlete"))) or {}
        sc = get(ref(c.get("score"))) or {}
        return [c["order"], a.get("fullName") or a.get("displayName") or "?", str(sc.get("displayValue") or sc.get("value") or "")]
    return pmap(one, rows, 6)

def sync_golf(old_rows):
    """PGA Tour and LIV tournaments: dates, TV, and (once play starts) the top 10 / winner."""
    today = datetime.now(ET).date()
    rng = f"{today - timedelta(days=8):%Y%m%d}-{today + timedelta(days=150):%Y%m%d}"
    prev = {(r[0], r[3]): r for r in old_rows}
    out = []
    for slug, tour in (("pga", "pga"),):
        lst = get(GF + f"{slug}/events?dates={rng}&limit=100")
        for it in (lst or {}).get("items", []):
            ev = get(ref(it))
            if not ev:
                continue
            comps = ev.get("competitions") or []
            comp = comps[0] if comps else None
            if not comp or not ev.get("date"):
                continue
            # ESPN dates golf by day (midnight UTC-ish): take the calendar date as given
            start = parse_dt(ev["date"]).astimezone(ET).date()
            end = parse_dt(ev.get("endDate") or ev["date"]).astimezone(ET).date()
            name = ev.get("name") or ev.get("shortName") or "Tournament"
            if name.startswith("TBD"):
                continue
            old = prev.get((tour, name))
            st = get(ref(comp.get("status")), quiet=True) or {}
            ty = st.get("type") or {}
            # ESPN also reports "post" after each round, so only trust it once the last day is done
            if today > end or (today == end and (ty.get("completed") or ty.get("state") == "post")):
                state = "post"
            elif today >= start:
                state = "in"
            else:
                state = "pre"
            net = golf_net(comp)
            venue = ""
            vref = (ev.get("venues") or [{}])[0]
            if ref(vref):
                venue = (get(ref(vref), quiet=True) or {}).get("fullName", "")
            top = []
            if state == "post" and old and old[6] == "post" and old[7]:
                top = old[7]
            elif state in ("in", "post"):
                top = golf_top(slug, ev, comp)
            if top and sum(1 for t in top if t[1] == "?") > len(top) // 2:
                top = []  # team events (Presidents Cup) have no per-player leaderboard here
            if state == "post" and old and old[6] == "post" and old[7] and not top:
                top = old[7]
            if state == "post" and not top and today <= end:
                state = "in" if today <= end else "post"
            out.append([tour, start.isoformat(), end.isoformat(), name, venue or (old[4] if old else ""), net or (old[5] if old else ""), state, top])
    return out

# ---------------------------------------------------------------- rosters
POS = {"OT": "OL", "G": "OL", "C": "OL", "OG": "OL", "T": "OL", "DE": "DL", "DT": "DL", "NT": "DL", "OLB": "LB", "ILB": "LB", "MLB": "LB",
       "CB": "DB", "S": "DB", "FS": "DB", "SS": "DB", "SAF": "DB", "PK": "K", "H": "LS"}

def roster(team_id):
    base = FB + f"nfl/seasons/{SEASON}/teams/{team_id}/athletes?limit=200"
    lst = get(base)
    urls = [ref(i) for i in (lst or {}).get("items", []) if ref(i)]
    def ath(u):
        a = get(u, quiet=True) or {}
        n = a.get("fullName") or a.get("displayName")
        p = ((a.get("position") or {}).get("abbreviation")) or ""
        return [n, POS.get(p, p)] if n else None
    return [x for x in pmap(ath, urls, 6) if x]

def refresh_rosters(names):
    lst = get(FB + f"nfl/seasons/{SEASON}/teams?limit=40")
    out = {}
    for t in (lst or {}).get("items", []):
        n = team_name(ref(t), "nfl", names)
        if not n:
            continue
        r = roster(tid_of(ref(t)))
        if len(r) >= 40:
            out[n] = r
    return out

# ---------------------------------------------------------------- main
def main():
    html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    G = json.loads(re.search(r"^const G=(.*);$", html, re.M).group(1))
    XUP = json.loads(re.search(r"^const XUP=(.*);$", html, re.M).group(1))
    static_races = set()
    for blk, shape in (("RACES", "g"), ("XRES", "x")):
        m = re.search(rf"^const {blk}=(.*);$", html, re.M)
        for r in (json.loads(m.group(1)) if m else []):
            static_races.add(("nascar" if shape == "x" else r[1], r[1] if shape == "x" else ("cup" if r[1] == "nascar" else ""), r[0]))
    path, npath, rpath = (os.path.join(ROOT, f) for f in ("data.json", "teams.json", "rosters.json"))
    def load(p, d):
        try: return json.load(open(p))
        except Exception: return d
    names, old = load(npath, {}), load(path, {})
    now = datetime.now(ET)
    stamp = lambda: now.strftime("%b %-d, %Y %-I:%M %p ET")
    older = lambda key, hrs: (not old.get(key)) or (now - datetime.fromisoformat(old[key])).total_seconds() > hrs * 3600

    sched = old.get("sched", [])
    sched_at = old.get("schedAt", "")
    sched_ran = False
    if older("schedAt", 2.9) or "nba2" not in old.get("schedLg", []) or "tbd" not in old.get("schedLg", []) or "nba4" not in old.get("schedLg", []) or "cfp" not in old.get("schedLg", []) or "keep" not in old.get("schedLg", []):  # also runs once to pick up a newly added league
        base_rows = G
        RANKED.update(ap_ranks(names)[0])
        new = []
        new += sync_football("nfl", "nfl", 100, names, base_rows)
        new += sync_football("ncaa", "college-football", 45, names, base_rows)
        new += sync_football("nba", "nba", NBA_DAYS, names, base_rows, BB)
        new += sync_racing(names, base_rows, XUP)
        if new or not sched:
            # the sync only looks from today on: keep moved games, and games from the last 2 days that may still need a final
            row_key = lambda r: (r[3], et_date(r[1]), frozenset(split_teams(r[4])))
            have, orig = {row_key(r) for r in new}, {r[0] for r in new if r[0]}
            yday, old_cut = ((now - timedelta(days=n)).strftime("%Y-%m-%d") for n in (2, 60))
            today_d = now.strftime("%Y-%m-%d")
            for r in sched:
                d = et_date(r[1])
                if r[3] in ("nfl", "ncaa", "nba") and d < today_d and (r[0] not in orig and d >= old_cut if r[0] else row_key(r) not in have and d >= yday):
                    new.append(r)
            sched = new
        sched_at = now.isoformat()
        sched_ran = True

    # effective game list (static + schedule changes) used to match scores and spreads
    changed = {r[0]: r for r in sched if r[0]}
    eff = []
    for g in G:
        r = changed.get(g[0] + "|" + g[3])
        eff.append([r[1], g[1], g[2], g[3], g[4], r[6]] if r else g)
    eff += [[r[1], r[2], r[3], r[4], r[5], r[6]] for r in sched if not r[0]]
    games = {}
    for g in eff:
        if g[2] in ("nfl", "ncaa", "nba"):
            t = split_teams(g[3])
            if len(t) == 2:
                games[(et_date(g[0]), frozenset(t))] = g

    today = now.date()
    backfill = "keep" not in old.get("schedLg", [])  # once: recover finals that were missed before
    evs = []
    for lg, slug, base in (("nfl", "nfl", FB), ("ncaa", "college-football", FB), ("nba", "nba", BB)):
        back = 3 if not backfill else NBA_KEEP if lg == "nba" else 45
        ahead = 30 if sched_ran and lg != "nba" else 8  # the long look keeps records right on games weeks away
        urls, d0, last = [], today - timedelta(days=back), today + timedelta(days=ahead)
        while d0 <= last:
            d1 = min(d0 + timedelta(days=9), last)
            lst = get(base + f"{slug}/events?dates={d0:%Y%m%d}-{d1:%Y%m%d}&limit=600")
            urls += [ref(i) for i in (lst or {}).get("items", []) if ref(i) and ref(i) not in urls]
            d0 = d1 + timedelta(days=1)
        evs += [x for x in pmap(lambda u: read_event(u, lg, names), urls) if x]
    evs.sort(key=lambda e: e["iso"])  # oldest first, so the newest record wins
    ekey = lambda e: (e["date"], frozenset((e["away"], e["home"])))
    def wanted(e):
        """In the app, or an already started game that belongs in it (so a final is never missed)."""
        if ekey(e) in games:
            return True
        if not e["away"] or not e["home"] or parse_dt(e["iso"]) > now:
            return False
        return e["lg"] in ("nfl", "nba") or carried(*network(e["c"], "ncaa"))
    matched = [e for e, ok in zip(evs, pmap(wanted, evs)) if ok]
    for e in matched:
        e["far"] = e["date"] > (today + timedelta(days=8)).isoformat()
    pmap(detail, matched)

    finals = old.get("finals", [])
    seen = {(f[0], frozenset((f[2], f[4]))) for f in finals}
    spreads = {}
    R = {lg: {k: list(v) for k, v in old.get("R", {}).get(lg, {}).items()} for lg in ("nfl", "ncaa", "nba")}  # keep the last known record
    for e in matched:
        key = (e["date"], frozenset((e["away"], e["home"])))
        g = games.get(key)
        for team, rec in ((e["away"], e["arec"]), (e["home"], e["hrec"])):
            if rec:
                R[e["lg"]][team] = [rec, None]
        if e["completed"]:
            if key not in seen:
                finals.append([e["date"], e["lg"], e["away"], e["ascore"], e["home"], e["hscore"], e["ot"], e["note"], e["arec"], e["hrec"]])
                seen.add(key)
        elif e["spread"] and g:
            spreads[g[0] + "|" + g[3]] = e["spread"]
    # weather forecast on NFL and college games (refreshed about every 3 hours, and whenever the schedule is)
    wx_at = old.get("wxAt", "")
    today_s = today.isoformat()
    keep_s = (today - timedelta(days=14)).isoformat()  # finished games keep the weather they had
    weather = {k: v for k, v in old.get("W", {}).items() if k[:10] >= keep_s}
    if sched_ran or older("wxAt", 2.9) or old.get("wxv") != 3:
        try:
            wx = fetch_weather(names, today)
            if wx:  # an empty answer (ESPN down, or no games yet) keeps the last forecast
                for key, g in games.items():
                    if g[2] in ("nfl", "ncaa") and key in wx and key[0] >= keep_s:
                        weather[g[0] + "|" + g[3]] = wx[key]
                wx_at = now.isoformat()
        except Exception as e:  # weather must never break the rest of the update
            ERRORS.append("weather: " + repr(e)[:80])
    ranks, poll = ap_ranks(names)
    for team, v in R["ncaa"].items():
        if ranks:  # keep the old ranks if the poll could not be read
            v[1] = ranks.get(team)
    cutoff = (today - timedelta(days=45)).strftime("%Y-%m-%d")
    nba_cut = (today - timedelta(days=NBA_KEEP)).strftime("%Y-%m-%d")
    finals = [f for f in finals if f[0] >= (nba_cut if f[1] == "nba" else cutoff)]

    races = old.get("races", [])
    redo_from = (today - timedelta(days=14)).strftime("%Y-%m-%d")
    races = [r for r in races if not (r[0] >= redo_from and r[5] and len(r[5][0]) < 3)]  # recent races saved before gaps existed: fetch again
    known = set(static_races) | {(r[1], r[2], r[0]) for r in races}
    races += racing_results(names, known, 14 if "races" in old.get("schedLg", []) else 90)  # once: look back 90 days for missed races
    races = [r for r in races if r[0] >= (today - timedelta(days=200)).isoformat()]  # keep the season of race results

    cutoff_g = (today - timedelta(days=21)).isoformat()
    try:
        golf = [r for r in sync_golf(old.get("golf", [])) if r[2] >= cutoff_g]
    except Exception as e:  # golf must never break the rest of the update
        ERRORS.append("golf: " + repr(e)[:80])
        golf = old.get("golf", [])

    data = dict(updated=stamp(), schedAt=sched_at, schedLg=["nba2", "tbd", "nba4", "cfp", "keep", "races"], sched=sched, finals=finals, spreads=spreads, W=weather, wxAt=wx_at, wxv=3, R=R, races=races, golf=golf,
                stats=dict(events=len(evs), matched=len(matched), finals=len(finals), spreads=len(spreads), sched=len(sched),
                           races=len(races), golf=len(golf), poll=poll), errors=ERRORS[:12])
    json.dump(names, open(npath, "w"), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    data["updatedAt"] = now.isoformat()
    cmp = lambda d: json.dumps({k: v for k, v in d.items() if k not in ("updated", "updatedAt", "stats", "errors", "schedAt")}, sort_keys=True)
    fresh = old.get("updatedAt") and (now - datetime.fromisoformat(old["updatedAt"])).total_seconds() < 50 * 60
    # nothing changed: skip the commit, but still stamp the file about once an hour so the app's "Updated" time is honest
    if not (old and old.get("stats", {}).get("events") and cmp(old) == cmp(data) and old.get("schedAt") == data["schedAt"] and fresh):
        json.dump(data, open(path, "w"), ensure_ascii=False, separators=(",", ":"))
        print("wrote data.json", data["stats"], ERRORS[:5])
    else:
        print("no changes", data["stats"])

    # rosters: once a day
    rosters = load(rpath, {})
    if not rosters or (now - datetime.fromisoformat(rosters.get("_at", "2000-01-01T00:00:00-05:00"))).total_seconds() > 20 * 3600:
        r = refresh_rosters(names)
        if len(r) >= 30:
            r["_at"] = now.isoformat()
            json.dump(r, open(rpath, "w"), ensure_ascii=False, separators=(",", ":"))
            print("wrote rosters.json", len(r) - 1, "teams")
        else:
            print("roster refresh incomplete, kept old file", len(r), ERRORS[-3:])
            json.dump(names, open(npath, "w"), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

if __name__ == "__main__":
    main()
