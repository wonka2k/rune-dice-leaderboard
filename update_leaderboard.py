"""Rune Dice - leaderboard tops from Steam -> docs/*.json for the site (smartraven.studio/leaderboard).

Read-only towards Steam. Key: env STEAM_WEBAPI_KEY (publisher Web API key, General permission).
Only the nickname is published (no avatars - Kwalee legal, 09.11.2026).

Two sets of files (served by GitHub Pages from /docs):

1.4.1+ (current, page /leaderboard) - every day has two boards, Adventure_YYYY-MM-DD and Classic_YYYY-MM-DD:
  docs/v2/index.json               - list of available periods
  docs/v2/adventure/YYYY-MM-DD.json
  docs/v2/classic/YYYY-MM-DD.json
  docs/v2/monthly/YYYY-MM.json     - monthly standings (Adventure x1 + Classic x2)

1.4.0 archive (frozen after LEGACY_END, old page) - Daily_YYYY-MM-DD and Weekly_YYYY-Www boards:
  docs/index.json, docs/daily/, docs/weekly/, docs/monthly/  (Weekly x5; a Weekly runs Wed-Tue and belongs
  to the month of its last day). Boards after LEGACY_END are ignored; after that day every 1.4.0 file is final.

Monthly points per board: place 1-10 -> 25,18,15,12,10,8,6,4,2,1; outside the top 10 -> 1 point for taking part;
then x the board's multiplier. Ties: points, then wins, then top-10 finishes.
Closed periods are written once and never recalculated - except when blacklist.txt or prune.txt changes: then every
period still on Steam is recalculated, and blacklisted nicknames are removed from all files.
Anti-cheat cap: scores above the board cap are dropped (same limits as the game).
Adventure/Classic accept a run up to 24 h after its day ends, so a day board (and the last day of a month) stays
LIVE one extra day.
Every Adventure/Classic file carries "modifier" - the challenge name of the day, read from the run details on the board.
"""
import collections
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request

APP_ID = 3542380
TOP_N = 50
POINTS = [25, 18, 15, 12, 10, 8, 6, 4, 2, 1]
PARTICIPATION = 1
ROOT = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(ROOT, "docs")
BLACKLIST = os.path.join(ROOT, "blacklist.txt")
PRUNE = os.path.join(ROOT, "prune.txt")  # cut-off rules "<kind><<period>", e.g. adventure<2026-12-15 (see load_prune)
KEY = os.environ.get("STEAM_WEBAPI_KEY", "").strip()
NOW = dt.datetime.now(dt.timezone.utc)
if os.environ.get("FAKE_TODAY"):  # local tests only
    NOW = dt.datetime.fromisoformat(os.environ["FAKE_TODAY"] + "T12:00:00+00:00")

# 1.4.0 archive: last Daily day / last Weekly week that still counts (release of 1.4.1 = 15.12.2026)
LEGACY_END = os.environ.get("LEGACY_END", "2026-12-15")
LEGACY_END_WEEK = os.environ.get("LEGACY_END_WEEK", "2026-W50")  # Wed 09.12 - Tue 15.12
WEEK_SHIFT_DAYS = 2  # 1.4.0 weekly reset on Wednesday 00:00 UTC (Monday + 2 days)

# challenge modifiers: run details store effect * 100000 + value; names = in-game names (codex-challenges)
MODIFIERS = {0: "No modifier", 1: "Rich Baron", 2: "Tough Enemies", 3: "Weak Field", 4: "Fragile Hero", 5: "Brutal Enemies",
             6: "Small Hand", 7: "No Bonus Dice", 8: "No Runes", 10: "Rookie", 11: "Mighty Bosses"}
# effect 9 = start relic; the relic itself is not stored, so it is the one nearly every run carries (upgrades included)
START_RELICS = {"Dabble Run": {97, 135, 136}, "Mirror Run": {138}, "Trickster Run": {50, 119}}

SETS = [
    {   # 1.4.1+
        "dir": os.path.join(DOCS, "v2"),
        "boards": {
            "adventure": {"re": r"^Adventure_(\d{4}-\d{2}-\d{2})$", "type": "day", "mult": 1, "grace": 1,
                          "cap": int(os.environ.get("MAX_ADVENTURE", "100000"))},
            "classic": {"re": r"^Classic_(\d{4}-\d{2}-\d{2})$", "type": "day", "mult": 2, "grace": 1,
                        "cap": int(os.environ.get("MAX_CLASSIC", "500000"))},
        },
        "end": None,
    },
    {   # 1.4.0 archive
        "dir": DOCS,
        "boards": {
            "daily": {"re": r"^Daily_(\d{4}-\d{2}-\d{2})$", "type": "day", "mult": 1,
                      "cap": int(os.environ.get("MAX_DAILY", "100000"))},
            "weekly": {"re": r"^Weekly_(\d{4})-W(\d{2})$", "type": "week", "mult": 5,
                       "cap": int(os.environ.get("MAX_WEEKLY", "500000"))},
        },
        "end": {"daily": LEGACY_END, "weekly": LEGACY_END_WEEK},
    },
]


def get(url, params):
    req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}",
                                 headers={"x-webapi-key": KEY, "User-Agent": "rune-dice-leaderboard"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def list_boards():
    r = get("https://partner.steam-api.com/ISteamLeaderboards/GetLeaderboardsForGame/v2/", {"appid": APP_ID})
    return r.get("response", {}).get("leaderboards", []) or []


def run_modifier(details):
    # details v1: 24 little-endian int32 (0 = version, 7 = modifier), then relic IDs as bytes (id + 1)
    try:
        b = bytes.fromhex(details)
    except (TypeError, ValueError):
        return None
    if len(b) < 96 or int.from_bytes(b[:4], "little") != 1:
        return None
    return int.from_bytes(b[28:32], "little") // 100000, {x - 1 for x in b[96:] if x}


def modifier_name(entries):
    # majority of the board, so one odd entry cannot change it; "" = unknown, the page then shows nothing
    runs = [r for r in (run_modifier(e.get("detailData")) for e in entries) if r]
    if not runs:
        return ""
    effect = collections.Counter(r[0] for r in runs).most_common(1)[0][0]
    if effect != 9:
        return MODIFIERS.get(effect, "")
    relics = [r[1] for r in runs if r[0] == 9]
    top = collections.Counter({n: sum(bool(ids & r) for r in relics) for n, ids in START_RELICS.items()}).most_common(2)
    return top[0][0] if top[0][1] > max(top[1][1], 0.6 * len(relics)) else ""


_modifiers = {}  # board name -> modifier name


def board_entries(board, cap):
    total = max(int(board.get("entries", 0)), 0)
    out, start = [], 0
    while total > 0 and start <= total:
        end = min(start + 999, total)
        r = get("https://partner.steam-api.com/ISteamLeaderboards/GetLeaderboardEntries/v1/",
                {"appid": APP_ID, "leaderboardid": board["id"], "rangestart": start, "rangeend": end, "datarequest": 0})
        out += r.get("leaderboardEntryInformation", {}).get("leaderboardEntries", []) or []
        start = end + 1
    _modifiers[board["name"]] = modifier_name(out)
    seen, clean = set(), []
    for e in sorted(out, key=lambda e: -int(e["score"])):  # re-rank after filtering
        sid = str(e["steamID"])
        if sid in seen or sid in BANNED or (cap > 0 and int(e["score"]) > cap):
            continue
        seen.add(sid)
        clean.append((sid, int(e["score"])))
    return clean


_names = {}


def resolve(ids):
    ids = [i for i in ids if i not in _names]
    for i in range(0, len(ids), 100):
        r = get("https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/", {"steamids": ",".join(ids[i:i + 100])})
        for p in r.get("response", {}).get("players", []):
            _names[p["steamid"]] = {"name": p.get("personaname", "")}
    for i in ids:
        _names.setdefault(i, {"name": ""})


def person(sid):
    return _names.get(sid, {"name": ""})


def write(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def is_final(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f).get("final", False)
    except (OSError, ValueError):
        return False


def week_last_day(year, week):
    # last day of a Wednesday-Tuesday week whose shifted ISO week is (year, week)
    return dt.date.fromisocalendar(year, week, 7) + dt.timedelta(days=WEEK_SHIFT_DAYS)


def load_lines(p):
    if not os.path.exists(p):
        return []
    return sorted(l.strip() for l in open(p, encoding="utf-8") if l.strip() and not l.startswith("#"))


def load_prune(lines):
    # periods BEFORE the cut-off are ignored even if the boards still exist on Steam; their files are deleted.
    # Used to drop pre-release / QA test boards. Lines: adventure<YYYY-MM-DD, classic<YYYY-MM-DD,
    # daily<YYYY-MM-DD, weekly<YYYY-Www. Changing the file recalculates everything.
    cuts = {}
    for l in lines:
        m = re.match(r"^([a-z]+)\s*<\s*(\S+)$", l, re.I)
        if m:
            cuts[m.group(1).lower()] = m.group(2)
    return cuts


def run_set(cfg, boards, bl_lines, prune_lines, banned_names, stamp):
    base, kinds = cfg["dir"], cfg["boards"]
    # only this set's prune lines count, so a new 1.4.1 cut-off does not recalculate the frozen 1.4.0 archive
    prune_lines = [l for l in prune_lines if re.split(r"\s*<", l)[0].lower() in kinds]
    cuts = load_prune(prune_lines)
    bl_hash = hashlib.sha1("|".join(bl_lines + ["prune:" + l for l in prune_lines]).encode()).hexdigest()[:12]
    path = lambda kind, key: os.path.join(base, kind, f"{key}.json")
    today = NOW.date()
    cur_year, cur_week, _ = (today - dt.timedelta(days=WEEK_SHIFT_DAYS)).isocalendar()
    cur_week_key = f"{cur_year}-W{cur_week:02d}"
    end = cfg["end"] or {}
    ended = bool(end) and today.isoformat() > min(v for k, v in end.items() if kinds[k]["type"] == "day")
    try:
        with open(os.path.join(base, "index.json"), encoding="utf-8") as f:
            force = json.load(f).get("blacklistHash", "") != bl_hash
    except (OSError, ValueError):
        force = True

    periods = {}  # (kind, key) -> dict(board, final, month)
    for b in boards:
        for kind, k in kinds.items():
            m = re.match(k["re"], b["name"])
            if not m:
                continue
            if k["type"] == "day":
                key = m.group(1)
                d = dt.date.fromisoformat(key)
                if d > today:  # future board (debug date / wrong clock) - ignore
                    break
                # the game accepts a run up to 24 h after its day ends -> the board stays open for "grace" days
                final, month = d < today - dt.timedelta(days=k.get("grace", 0)), d.strftime("%Y-%m")
            else:
                y, w = int(m.group(1)), int(m.group(2))
                key = f"{y}-W{w:02d}"
                if key > cur_week_key:  # future board - ignore
                    break
                final, month = key < cur_week_key, week_last_day(y, w).strftime("%Y-%m")
            if kind in cuts and key < cuts[kind]:  # before the prune cut-off
                break
            if kind in end and key > end[kind]:  # after the 1.4.0 archive end
                break
            periods[(kind, key)] = {"board": b, "final": final, "month": month}
            break

    first_of_month = today.replace(day=1).strftime("%Y-%m")
    # a month is final once it is over and every board in it is closed (late uploads for its last day included)
    month_final = lambda mo: ended or (mo < first_of_month and all(p["final"] for p in periods.values() if p["month"] == mo))

    # months that still need (re)calculation: not yet written as final
    months = sorted({p["month"] for p in periods.values()})
    open_months = [mo for mo in months if force or not is_final(path("monthly", mo))]

    # which boards to fetch: open boards, missing files, and every board of an open month
    need = {k for k, p in periods.items()
            if force or not p["final"] or not is_final(path(*k)) or p["month"] in open_months}
    fetched = {k: board_entries(periods[k]["board"], kinds[k[0]]["cap"]) for k in sorted(need)}
    if banned_names:  # "name:<nickname>" lines -> drop those players by their current Steam nickname
        resolve({sid for rows in fetched.values() for sid, _ in rows})
        for k in fetched:
            fetched[k] = [(sid, sc) for sid, sc in fetched[k] if person(sid)["name"].strip().lower() not in banned_names]

    # per-board tops (only those not yet final on disk)
    board_keys = [k for k in fetched if force or not (periods[k]["final"] and is_final(path(*k)))]
    month_rows = {}
    for mo in open_months:
        rows = {}
        for k, p in periods.items():
            if p["month"] != mo:
                continue
            mult = kinds[k[0]]["mult"]
            for place, (sid, score) in enumerate(fetched[k], 1):
                r = rows.setdefault(sid, {"points": 0, **{f"{kind}Points": 0 for kind in kinds},
                                          "wins": 0, "top10": 0, "played": 0,
                                          **{f"{kind}{x}": 0 for kind in kinds for x in ("Wins", "Top10")}})
                pts = (POINTS[place - 1] if place <= 10 else PARTICIPATION) * mult
                r["points"] += pts
                r[f"{k[0]}Points"] += pts
                r["played"] += 1
                r["top10"] += place <= 10
                r["wins"] += place == 1
                r[f"{k[0]}Top10"] += place <= 10
                r[f"{k[0]}Wins"] += place == 1
        month_rows[mo] = sorted(rows.items(), key=lambda kv: (-kv[1]["points"], -kv[1]["wins"], -kv[1]["top10"]))[:TOP_N]

    resolve({sid for k in board_keys for sid, _ in fetched[k][:TOP_N]} |
            {sid for rows in month_rows.values() for sid, _ in rows})

    for k in board_keys:
        p = periods[k]
        write(path(*k), {"kind": k[0], "period": k[1], "final": p["final"], "updatedUtc": stamp,
                         "players": len(fetched[k]), "modifier": _modifiers.get(p["board"]["name"], ""),
                         "top": [dict(place=i, score=s, **person(sid)) for i, (sid, s) in enumerate(fetched[k][:TOP_N], 1)]})
    for k in fetched:  # closed boards written before the modifier existed: add only the name, results stay as they are
        name = _modifiers.get(periods[k]["board"]["name"], "")
        if k not in board_keys and name:
            with open(path(*k), encoding="utf-8") as f:
                data = json.load(f)
            if "modifier" not in data:
                top = data.pop("top", [])
                write(path(*k), {**data, "modifier": name, "top": top})
    rules = {"points": POINTS, "participation": PARTICIPATION, "multipliers": {kind: k["mult"] for kind, k in kinds.items()}}
    for mo, ranked in month_rows.items():
        write(path("monthly", mo), {"kind": "monthly", "period": mo, "final": month_final(mo), "updatedUtc": stamp,
                                    "rules": rules,
                                    "top": [dict(place=i, **person(sid), **r) for i, (sid, r) in enumerate(ranked, 1)]})

    # delete files of periods outside the window: before the prune cut-off, after the archive end, in the future
    limits = {"day": today.isoformat(), "week": cur_week_key}
    for kind, k in kinds.items():
        folder = os.path.join(base, kind)
        if not os.path.isdir(folder):
            continue
        for f in os.listdir(folder):
            key = f[:-5]
            if f.endswith(".json") and ((kind in cuts and key < cuts[kind]) or (kind in end and key > end[kind])
                                        or key > limits[k["type"]]):
                os.remove(os.path.join(folder, f))
    day_cuts = [c for kind, c in cuts.items() if kinds[kind]["type"] == "day"]
    mfolder = os.path.join(base, "monthly")
    if os.path.isdir(mfolder):
        for f in os.listdir(mfolder):
            mo = f[:-5]
            # month with no period left: future, or before every prune cut-off (never delete archive months)
            if f.endswith(".json") and mo not in months and (
                    mo > first_of_month or (day_cuts and all(mo < c[:7] for c in day_cuts))):
                os.remove(os.path.join(mfolder, f))

    # strip avatars / blacklisted names from files written by older runs (closed periods are never recalculated)
    for kind in list(kinds) + ["monthly"]:
        folder = os.path.join(base, kind)
        if not os.path.isdir(folder):
            continue
        for f in os.listdir(folder):
            fp = os.path.join(folder, f)
            if not f.endswith(".json"):
                continue
            with open(fp, encoding="utf-8") as fh:
                data = json.load(fh)
            rows = data.get("top", [])
            keep = [r for r in rows if str(r.get("name", "")).strip().lower() not in banned_names]
            if any("avatar" in r for r in rows) or len(keep) != len(rows):
                for i, r in enumerate(keep, 1):
                    r.pop("avatar", None)
                    r["place"] = i
                data["top"] = keep
                write(fp, data)

    if fetched or force or not os.path.exists(os.path.join(base, "index.json")):  # frozen archive: index untouched
        index = {kind: sorted(f[:-5] for f in os.listdir(os.path.join(base, kind)) if f.endswith(".json"))
                 if os.path.isdir(os.path.join(base, kind)) else [] for kind in list(kinds) + ["monthly"]}
        write(os.path.join(base, "index.json"), {"updatedUtc": stamp, "blacklistHash": bl_hash, "frozen": ended, **index})
    print(f"{os.path.relpath(base, ROOT)}: boards {len(periods)}, fetched {len(fetched)}, "
          f"written {len(board_keys)} boards + {len(month_rows)} months{' (archive frozen)' if ended else ''}")


def main():
    if not KEY:
        sys.exit("STEAM_WEBAPI_KEY is not set")
    global BANNED
    lines = load_lines(BLACKLIST)
    BANNED = {l for l in lines if not l.lower().startswith("name:")}
    banned_names = {l[5:].strip().lower() for l in lines if l.lower().startswith("name:")}
    prune_lines = load_lines(PRUNE)
    stamp = NOW.replace(microsecond=0).isoformat()
    boards = list_boards()
    for cfg in SETS:
        run_set(cfg, boards, lines, prune_lines, banned_names, stamp)


if __name__ == "__main__":
    main()
