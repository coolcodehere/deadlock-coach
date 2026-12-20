#!/usr/bin/env python3
"""
deadlock_review.py - turn one Deadlock match into a Claude-ready review packet.

Pulls match metadata from the community Deadlock API (deadlock-api.com) and
writes, for one player:
  - <match>_review.md   : compact timeline (build, deaths w/ context, movement
                          by zone, soul curve vs lane opponent) to paste into Claude
  - <match>_map.png     : your path + death spots (+ minimap if available)
  - <match>_meta.json   : raw API response cache (re-runs are offline)

Usage:
  pip install requests matplotlib
  python deadlock_review.py 149326988 34557552
  python deadlock_review.py https://statlocker.gg/profile/34557552/matches/149326988

Options:
  --file meta.json   use a saved metadata JSON instead of downloading
  --radius 2500      world units counted as "nearby" at a death
  --dump-keys        print the JSON structure (for debugging schema changes)
"""
import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None

API = "https://api.deadlock-api.com"
ASSETS = "https://assets.deadlock-api.com"
# team_objective_id -> label (Deadlock's objective enum; 3-lane map uses lanes 1, 3, 4)
OBJECTIVES = {0: "Patron (game end)", 1: "Guardian lane 1", 2: "Guardian lane 2", 3: "Guardian lane 3",
              4: "Guardian lane 4", 5: "Walker lane 1", 6: "Walker lane 2", 7: "Walker lane 3",
              8: "Walker lane 4", 9: "Patron", 10: "Shrine 1", 11: "Shrine 2",
              12: "Base Guardians lane 1", 13: "Base Guardians lane 2", 14: "Base Guardians lane 3",
              15: "Base Guardians lane 4"}


# ---------------------------------------------------------------- fetching ---
def get_json(url, cache=None):
    if cache and Path(cache).exists():
        return json.loads(Path(cache).read_text(encoding="utf-8"))
    if requests is None:
        sys.exit("Install requests: pip install requests")
    hdr = {"User-Agent": "deadlock-review-script"}
    r = requests.get(url, timeout=60, headers=hdr)
    m = re.search(r"/v1/matches/(\d+)/metadata", url)
    if r.status_code == 404 and m:
        # Brand-new match: asking for its salts makes the API import it from Valve.
        import time
        print(f"[info] match {m.group(1)} not imported yet; requesting it...", file=sys.stderr)
        requests.get(f"{API}/v1/matches/{m.group(1)}/salts", timeout=60, headers=hdr)
        for _ in range(6):
            time.sleep(10)
            r = requests.get(url, timeout=60, headers=hdr)
            if r.status_code != 404:
                break
    r.raise_for_status()
    data = r.json()
    if cache:
        Path(cache).write_text(json.dumps(data), encoding="utf-8")
    return data


NAME_WARNINGS = []


def load_lookup(kind):
    """kind = 'heroes' or 'items' -> {id: record}. Tries v2 then v1; fails soft."""
    errors = []
    sources = {"api": f"{API}/v1/assets/{kind}", "v2": f"{ASSETS}/v2/{kind}", "v1": f"{ASSETS}/v1/{kind}"}
    for ver, url in sources.items():
        cache = Path(f".deadlock_{kind}_{ver}.json")
        try:
            data = get_json(url, cache)
            if isinstance(data, dict):  # some endpoints wrap the list
                data = next((v for v in data.values() if isinstance(v, list)), list(data.values()))
            out = {d["id"]: d for d in data if isinstance(d, dict) and "id" in d}
            if out:
                return out
            errors.append(f"{ver}: empty/unrecognized response")
            cache.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{ver}: {str(e)[:100]}")
    msg = f"couldn't load {kind} names ({'; '.join(errors)}) - showing ids"
    print(f"[WARN] {msg}", file=sys.stderr)
    NAME_WARNINGS.append(msg)
    return {}


def name_of(lookup, i, prefix):
    rec = lookup.get(i)
    return rec.get("name", f"{prefix}{i}") if rec else f"{prefix}{i}"


# ----------------------------------------------------------------- helpers ---
def mmss(sec):
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}"


def team_key(t):
    """Normalize team to 0/1 whether API gives int or 'Team0'."""
    if isinstance(t, str):
        m = re.search(r"(\d)", t)
        return int(m.group(1)) if m else t
    return t


def dump_keys(obj, prefix="", depth=0, max_depth=4):
    if depth > max_depth:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            kind = type(v).__name__
            extra = f" (len {len(v)})" if isinstance(v, (list, dict)) else f" = {v!r}"[:60]
            print(f"{'  ' * depth}{prefix}{k}: {kind}{extra}")
            dump_keys(v, "", depth + 1, max_depth)
    elif isinstance(obj, list) and obj:
        dump_keys(obj[0], "[0].", depth, max_depth)


# -------------------------------------------------------------- positions ---
class Paths:
    """Decodes match_paths into world coordinates: pos(slot, t) -> (x, y)."""

    def __init__(self, mp):
        self.ok = bool(mp and mp.get("paths"))
        if not self.ok:
            return
        self.interval = mp.get("interval_s", 1) or 1
        self.xres = mp.get("x_resolution", 16383) or 16383
        self.yres = mp.get("y_resolution", 16383) or 16383
        self.by_slot = {p["player_slot"]: p for p in mp["paths"]}

    def series(self, slot):
        """[(t, x, y, alive)] - cached. 'alive' comes from the path's alive flags if present,
        otherwise from health (the API gives health in %, 0 = dead)."""
        cache = self.__dict__.setdefault("_cache", {})
        if slot in cache:
            return cache[slot]
        p = self.by_slot.get(slot)
        if not p:
            return []
        xs, ys = p.get("x_pos", []), p.get("y_pos", [])
        hp = p.get("health") or []
        alive = p.get("alive") or ([h > 0 for h in hp] if hp else [True] * len(xs))
        out = []
        for i, (qx, qy) in enumerate(zip(xs, ys)):
            x = p["x_min"] + qx / self.xres * (p["x_max"] - p["x_min"])
            y = p["y_min"] + qy / self.yres * (p["y_max"] - p["y_min"])
            out.append((i * self.interval, x, y, bool(alive[i]) if i < len(alive) else True))
        cache[slot] = out
        return out

    def pos_at(self, slot, t):
        s = self.series(slot)
        if not s:
            return None
        i = min(max(int(t / self.interval), 0), len(s) - 1)
        return s[i]


class Zoner:
    """
    Labels world positions relative to the player's own base, so it works
    regardless of which side they spawned on and doesn't hardcode lane geometry.
    Depth axis: own base -> enemy base. Width axis: perpendicular (left/center/right
    from the player's perspective looking at the enemy base).
    """

    def __init__(self, own_base, enemy_base):
        self.ox, self.oy = own_base
        dx, dy = enemy_base[0] - own_base[0], enemy_base[1] - own_base[1]
        self.length = math.hypot(dx, dy) or 1
        self.ux, self.uy = dx / self.length, dy / self.length
        self.half_width = self.length / 2  # map is roughly as wide as it is deep

    def coords(self, x, y):
        rx, ry = x - self.ox, y - self.oy
        depth = (rx * self.ux + ry * self.uy) / self.length       # 0 own base .. 1 enemy base
        side = (rx * -self.uy + ry * self.ux) / self.half_width   # -1 left .. +1 right (approx)
        return depth, side

    def label(self, x, y):
        d, s = self.coords(x, y)
        if d < 0.12:
            depth = "own base"
        elif d < 0.38:
            depth = "own side"
        elif d < 0.62:
            depth = "mid-map"
        elif d < 0.88:
            depth = "ENEMY side"
        else:
            depth = "ENEMY base"
        if "base" in depth:
            return depth
        lane = "left" if s > 0.33 else "right" if s < -0.33 else "center"
        return f"{depth} / {lane}"


# ------------------------------------------------------------------ report ---
def snapshot_at(stats, minute):
    """Last stats entry at or before minute."""
    best = None
    for s in stats or []:
        if s.get("time_stamp_s", 0) <= minute * 60:
            best = s
    return best


def _interp(stats, key, t):
    """Linear interpolation of a cumulative stat at time t (s); None past the last snapshot."""
    pts = [(0, 0)] + [(s.get("time_stamp_s", 0), s.get(key, 0) or 0) for s in stats or []]
    if t > pts[-1][0]:
        return None
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t0 <= t <= t1:
            return v0 + (v1 - v0) * (t - t0) / max(t1 - t0, 1)
    return None


def _rate(p, a, b, key):
    """Per-minute rate of a cumulative stat between a and b (b clipped to the last snapshot)."""
    stats = p.get("stats") or []
    if not stats:
        return None
    end = min(b, stats[-1].get("time_stamp_s", 0))
    if end - a < 120:
        return None
    va, vb = _interp(stats, key, a), _interp(stats, key, end)
    return None if va is None or vb is None else (vb - va) / ((end - a) / 60)


def _benchmark(hero_id, badge, days=45):
    """Whole-game percentiles for this hero in lobbies of the given badge range (cached)."""
    lo, _, hi = str(badge).partition("-")
    lo, hi = int(lo), int(hi or lo)
    import time
    since = int(time.time()) - days * 86400
    since -= since % 86400  # stable cache key for the day
    url = (f"{API}/v1/matches/metadata?hero_ids={hero_id}&min_average_badge={lo}&max_average_badge={hi}"
           f"&min_unix_timestamp={since}&min_duration_s=900&include_info=true&include_player_info=true"
           f"&include_player_final_stats=true&limit=1000&order_by=match_id&order_direction=desc")
    data = get_json(url, f".bench_{hero_id}_{lo}-{hi}_{since}.json")
    rows = []
    for m in data:
        for p in m.get("players", []):
            fs = p.get("final_stats") or {}
            if p.get("hero_id") != hero_id or fs.get("player_damage") is None:
                continue
            mins = m["duration_s"] / 60
            rows.append(dict(dpm=fs["player_damage"] / mins,
                             per1k=fs["player_damage"] / max(p.get("net_worth", 1), 1) * 1000,
                             spm=p.get("net_worth", 0) / mins, dthpm=p.get("deaths", 0) / mins * 10))
    return rows


def build_report(meta, account_id, radius, heroes, items, badge=None):
    import deadlock_events
    import deadlock_macro

    mi = meta.get("match_info", meta)
    players = mi["players"]
    me = next((p for p in players if p.get("account_id") == account_id), None)
    if me is None:
        ids = [p.get("account_id") for p in players]
        sys.exit(f"Account {account_id} not in match. Players: {ids}")

    my_team = team_key(me["team"])
    hero = lambda p: name_of(heroes, p.get("hero_id"), "hero#")
    duration = mi.get("duration_s", 0)
    mins = max(duration / 60, 1)
    won = team_key(mi.get("winning_team")) == my_team
    allies = [p for p in players if team_key(p["team"]) == my_team and p is not me]
    enemies = [p for p in players if team_key(p["team"]) != my_team]
    lane = me.get("assigned_lane")
    lane_mates = [a for a in allies if lane is not None and a.get("assigned_lane") == lane]
    lane_opps = [e for e in enemies if lane is not None and e.get("assigned_lane") == lane]
    paths = Paths(mi.get("match_paths"))

    ev = deadlock_events.MatchEvents(meta, account_id, heroes, radius)
    D, K, F = ev.my_deaths(), ev.my_kills(), ev.teamfights()
    ev_sections = ev.sections()
    mac = deadlock_macro.Macro(ev)

    def fin(p, k):
        return ((p.get("stats") or [{}])[-1]).get(k, 0) or 0

    L = [f"# Deadlock match {mi.get('match_id', '')} — {hero(me)}, {'WIN' if won else 'LOSS'}, {mmss(duration)}"]
    L.append(f"Account {account_id}. Lane {lane}: you + {', '.join(hero(p) for p in lane_mates) or 'solo'} vs "
             f"{', '.join(hero(p) for p in lane_opps) or '?'}.")
    L.append(f"Allies: {', '.join(hero(p) for p in allies)}. Enemies: {', '.join(hero(p) for p in enemies)}.")
    for w in NAME_WARNINGS:
        L.append(f"NOTE: {w}")
    L.append("\nSections: 0 Summary · 1 Laning · 2 Economy & farm · 3 Fighting · 4 Macro & map awareness · "
             "5 Objectives · 6 Build · 7 Movement timeline. Maps: `_map.png` (your path, deaths, kills), "
             "`_fights.png` (all heroes' positions at each teamfight and each of your deaths).")

    # ------------------------------------------------------------ 0. Summary
    L.append("\n## 0. Summary")
    metrics = [
        ("Hero damage / min", lambda p: fin(p, "player_damage") / mins, True),
        ("Damage per 1k souls", lambda p: fin(p, "player_damage") / max(p.get("net_worth", 1), 1) * 1000, True),
        ("Souls / min", lambda p: (p.get("net_worth", 0) or 0) / mins, True),
        ("Deaths", lambda p: p.get("deaths", 0), False),
        ("Kills + assists", lambda p: (p.get("kills", 0) or 0) + (p.get("assists", 0) or 0), True),
        ("Damage taken / min", lambda p: fin(p, "player_damage_taken") / mins, None),
        ("Objective damage", lambda p: fin(p, "boss_damage"), True),
        ("Healing", lambda p: fin(p, "player_healing"), None),
    ]
    L.append("| metric | you | rank on team (of 6) | rank in lobby (of 12) | team avg | enemy avg |")
    L.append("|---|---|---|---|---|---|")
    team6 = allies + [me]
    for name, fn, higher in metrics:
        v = fn(me)
        if higher is None:
            tr = lr = "-"
        else:
            better = (lambda x: x > v) if higher else (lambda x: x < v)
            tr = 1 + sum(1 for p in team6 if p is not me and better(fn(p)))
            lr = 1 + sum(1 for p in players if p is not me and better(fn(p)))
        ta = sum(fn(p) for p in team6) / len(team6)
        ea = sum(fn(p) for p in enemies) / max(len(enemies), 1)
        L.append(f"| {name} | {v:,.0f} | {tr} | {lr} | {ta:,.0f} | {ea:,.0f} |")
    hits, miss = fin(me, "shots_hit"), fin(me, "shots_missed")
    acc = f"{hits / (hits + miss):.0%}" if hits + miss else "?"
    verdicts = Counter(d["verdict"] for d in D)
    mine_f = [f for f in F if f["in_fight"]]
    L.append(f"\nK/D/A {me.get('kills')}/{me.get('deaths')}/{me.get('assists')} · accuracy {acc} · "
             f"time dead {sum(d['timer'] for d in D) // 60}m{sum(d['timer'] for d in D) % 60:02d}s · "
             f"deaths OK/CHECK/BAD {verdicts.get('ok', 0)}/{verdicts.get('check', 0)}/{verdicts.get('bad', 0)} · "
             f"costly deaths (objective lost while dead) {sum(any(t.startswith('COSTLY') for t in d['tags']) for d in D)} · "
             f"teamfights joined {len(mine_f)}/{len(F)}, won {sum(f['result'] == 'won' for f in mine_f)}")
    if badge:
        try:
            rows = _benchmark(me.get("hero_id"), badge)
            if rows:
                L.append(f"\n**vs {hero(me)} players in lobbies with average badge {badge}** "
                         f"({len(rows)} players, last 45 days): percentile (higher = better)")
                mine_v = dict(dpm=fin(me, "player_damage") / mins,
                              per1k=fin(me, "player_damage") / max(me.get("net_worth", 1), 1) * 1000,
                              spm=(me.get("net_worth", 0) or 0) / mins, dthpm=(me.get("deaths", 0) or 0) / mins * 10)
                for k, lbl, hi_good in (("dpm", "hero damage/min", True), ("per1k", "damage per 1k souls", True),
                                        ("spm", "souls/min", True), ("dthpm", "deaths per 10 min", False)):
                    vals = sorted(r[k] for r in rows)
                    below = sum(1 for x in vals if x < mine_v[k]) / len(vals) * 100
                    pct = below if hi_good else 100 - below
                    med = vals[len(vals) // 2]
                    fmt = (lambda x: f"{x:.1f}") if k == "dthpm" else (lambda x: f"{x:,.0f}")
                    n = round(pct)
                    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
                    L.append(f"- {lbl}: you {fmt(mine_v[k])} vs median {fmt(med)} → {n}{suf} percentile")
                if len(rows) < 60:
                    L.append(f"- (small sample: only {len(rows)} players - widen --badge, e.g. 114-117)")
        except Exception as e:  # noqa: BLE001
            L.append(f"\n(benchmark unavailable: {str(e)[:120]})")

    # ------------------------------------------------------------ 1. Laning
    L.append("\n## 1. Laning (0–10 min)")
    lane_people = [me] + lane_mates + lane_opps
    hdr = ["time"] + [("you (" + hero(me) + ")") if p is me else hero(p) + (" (ally)" if p in lane_mates else " (enemy)")
                      for p in lane_people] + ["your CS", "your dmg dealt / taken", "your K/D"]
    L.append("Souls at each snapshot:")
    L.append("| " + " | ".join(hdr) + " |")
    L.append("|" + "---|" * len(hdr))
    for s_ in me.get("stats", []):
        t = s_.get("time_stamp_s", 0)
        if t > 660:
            break
        cells = [mmss(t)]
        for p in lane_people:
            x = snapshot_at(p.get("stats"), t / 60) or {}
            cells.append(f"{x.get('net_worth', 0):,}")
        cells += [f"{s_.get('creep_kills', 0)}/{s_.get('possible_creeps', 0)}",
                  f"{s_.get('player_damage', 0):,} / {s_.get('player_damage_taken', 0):,}",
                  f"{s_.get('kills', 0)}/{s_.get('deaths', 0)}"]
        L.append("| " + " | ".join(cells) + " |")
    lane_d = [d for d in D if d["t"] < 600]
    lane_k = [k for k in K if k["t"] < 600]
    lk = ", ".join(mmss(k["t"]) + " " + k["victim"] for k in lane_k) or "none"
    ld = ", ".join(mmss(d["t"]) + " to " + d["killer"] + " (" + d["verdict"] + ")" for d in lane_d) or "none"
    L.append(f"\nLane kills: {lk}. Lane deaths: {ld}.")
    if mac.ok:
        L.append(mac.lane_md())

    # ------------------------------------------------------------ 2. Economy
    L.append("\n## 2. Economy & farm")
    L.append("Souls per minute by phase (interpolated between snapshots):")
    L.append("| phase | you | lane opponents avg | your team avg | enemy team avg | your lane creep / jungle souls per min |")
    L.append("|---|---|---|---|---|---|")
    for a, b, lbl in deadlock_macro.PHASES:
        if a >= duration:
            break
        mine_r = _rate(me, a, b, "net_worth")
        if mine_r is None:
            continue
        avg = lambda ps: (lambda v: sum(v) / len(v) if v else None)([x for x in (_rate(p, a, b, "net_worth") for p in ps) if x is not None])
        opp, tm, en = avg(lane_opps), avg(allies + [me]), avg(enemies)
        lc = (_rate(me, a, b, "gold_lane_creep") or 0) + (_rate(me, a, b, "gold_lane_creep_orbs") or 0)
        jg = (_rate(me, a, b, "gold_neutral_creep") or 0) + (_rate(me, a, b, "gold_neutral_creep_orbs") or 0)
        f0 = lambda x: "-" if x is None else f"{x:,.0f}"
        L.append(f"| {lbl} | {f0(mine_r)} | {f0(opp)} | {f0(tm)} | {f0(en)} | {lc:,.0f} / {jg:,.0f} |")
    L.append("\nSnapshot detail:")
    L.append("| time | your souls | team avg | enemy avg | lane CS | souls from lane / jungle / kills / objectives / urns+crates |")
    L.append("|---|---|---|---|---|---|")
    for s_ in me.get("stats", []):
        t = s_.get("time_stamp_s", 0)
        nw = lambda p: (snapshot_at(p.get("stats"), t / 60) or {}).get("net_worth", 0)
        g = lambda *ks: sum(s_.get(k, 0) or 0 for k in ks)
        L.append(f"| {mmss(t)} | {s_.get('net_worth', 0):,} | {sum(nw(p) for p in team6) / 6:,.0f} | "
                 f"{sum(nw(p) for p in enemies) / max(len(enemies), 1):,.0f} | "
                 f"{s_.get('creep_kills', 0)}/{s_.get('possible_creeps', 0)} | "
                 f"{g('gold_lane_creep', 'gold_lane_creep_orbs'):,} / {g('gold_neutral_creep', 'gold_neutral_creep_orbs'):,} / "
                 f"{g('gold_player', 'gold_player_orbs'):,} / {g('gold_boss', 'gold_boss_orb'):,} / {g('gold_treasure'):,} |")
    L.append(f"Souls lost to deaths: {fin(me, 'gold_death_loss'):,}.")

    # ------------------------------------------------------------ 3. Fighting
    L.append("\n## 3. Fighting")
    L.append("Damage dealt to heroes per minute by phase: " + ", ".join(
        f"{lbl} {(_rate(me, a, b, 'player_damage') or 0):,.0f} (team avg "
        f"{sum((_rate(p, a, b, 'player_damage') or 0) for p in team6) / 6:,.0f})"
        for a, b, lbl in deadlock_macro.PHASES if a < duration and _rate(me, a, b, "player_damage") is not None) + ".")
    for key in ("deaths", "kills", "teamfights", "head-to-head"):
        if key in ev_sections:
            L.append(ev_sections[key])

    # ------------------------------------------------------------ 4. Macro
    L.append("\n## 4. Macro & map awareness")
    if mac.ok:
        L.append(mac.time_md())
        L.append(mac.grouping_md())
    else:
        L.append("(no position data in this match)")

    # ------------------------------------------------------------ 5. Objectives
    L.append("\n## 5. Objectives")
    L.append(f"Objective damage: you {fin(me, 'boss_damage'):,}; your team {sum(fin(p, 'boss_damage') for p in team6):,} "
             f"vs enemy team {sum(fin(p, 'boss_damage') for p in enemies):,}.")
    if mac.ok:
        L.append(mac.objectives_md())
    if "mid boss" in ev_sections:
        L.append(ev_sections["mid boss"])

    # ------------------------------------------------------------ 6. Build
    L.append("\n## 6. Build")
    buys = sorted(me.get("items", []), key=lambda i: i.get("game_time_s", 0))
    ability_ups = []
    spent = Counter()
    for it in buys:
        rec = items.get(it.get("item_id"), {})
        typ = rec.get("type")
        nm = name_of(items, it.get("item_id"), "item#")
        is_ability = typ == "ability" or (typ is None and it.get("upgrade_id", 1) != 1)
        if is_ability:
            ability_ups.append(f"{mmss(it.get('game_time_s'))} {nm}")
            continue
        if typ not in (None, "upgrade"):
            continue
        cost, sold = rec.get("cost"), it.get("sold_time_s")
        slot_t = rec.get("item_slot_type", "")
        if not sold:
            spent[slot_t] += cost or 0
        L.append(f"- {mmss(it.get('game_time_s'))}  {nm}" + (f" ({slot_t}, {cost})" if cost else "") +
                 (f"  — sold {mmss(sold)}" if sold else ""))
    if spent:
        tot = sum(spent.values()) or 1
        L.append("\nFinal build souls by color: " + ", ".join(f"{k} {100 * v / tot:.0f}%" for k, v in spent.most_common()))
    if ability_ups:
        L.append("\n**Ability points:** " + ", ".join(ability_ups))

    # ------------------------------------------------------------ 7. Movement
    zoner = ev.zoner
    L.append("\n## 7. Movement timeline (dominant zone per 30s, merged)")
    if paths.ok and zoner:
        L.append("(zones are relative to YOUR base)")
        buckets = {}
        for t, x, y, alive in paths.series(me["player_slot"]):
            buckets.setdefault(int(t // 30), []).append("DEAD" if not alive else zoner.label(x, y))
        merged = []
        for b in sorted(buckets):
            z = Counter(buckets[b]).most_common(1)[0][0]
            if merged and merged[-1][2] == z:
                merged[-1][1] = b
            else:
                merged.append([b, b, z])
        L.append("; ".join(f"{mmss(a * 30)}–{mmss((b + 1) * 30)} {z}" for a, b, z in merged))
    else:
        L.append("(no position data)")

    L.append("\n---\nPrompt idea: *\"Here's a Deadlock match packet. Using each section, tell me what decided this "
             "game, my 3 highest-impact mistakes, and one habit to practice.\"* Attach both map images.")
    return "\n".join(L), me, paths, zoner, players, my_team, ev, D, K, F


# --------------------------------------------------------------------- map ---
def draw_map(out_png, me, paths, players, my_team, heroes):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("[warn] matplotlib not installed; skipping map", file=sys.stderr)
        return False
    if not paths.ok:
        return False

    fig, ax = plt.subplots(figsize=(9, 9), dpi=110)
    bounds = None
    try:  # minimap background from the assets API, if available
        m = get_json(f"{ASSETS}/v1/map", ".deadlock_map.json")
        img_url = (m.get("images") or {}).get("minimap")
        radius = m.get("radius")
        if img_url and radius:
            from io import BytesIO
            import matplotlib.image as mpimg
            raw = requests.get(img_url, timeout=60).content
            img = mpimg.imread(BytesIO(raw), format=img_url.rsplit(".", 1)[-1])
            ax.imshow(img, extent=[-radius, radius, -radius, radius], alpha=0.75, zorder=0)
            bounds = radius
    except Exception as e:  # noqa: BLE001
        print(f"[info] no minimap background ({e})", file=sys.stderr)

    s = paths.series(me["player_slot"])
    xs = [p[1] for p in s if p[3]]
    ys = [p[2] for p in s if p[3]]
    ts = [p[0] for p in s if p[3]]
    sc = ax.scatter(xs, ys, c=[t / 60 for t in ts], cmap="viridis", s=6, zorder=2)
    fig.colorbar(sc, ax=ax, fraction=0.04, label="minute")

    for i, d in enumerate(me.get("death_details", []), 1):
        pos = d.get("death_pos") or {}
        x, y = pos.get("x"), pos.get("y")
        if x is None:
            p = paths.pos_at(me["player_slot"], d.get("game_time_s", 0))
            if not p:
                continue
            x, y = p[1], p[2]
        ax.scatter([x], [y], marker="X", s=180, c="red", edgecolors="white", zorder=4)
        ax.annotate(f"{i}: {mmss(d.get('game_time_s'))}", (x, y), xytext=(6, 6),
                    textcoords="offset points", color="white", fontsize=9, weight="bold",
                    bbox=dict(boxstyle="round,pad=0.2", fc="black", alpha=0.6), zorder=5)

    # kills: green stars where victims died
    tk = team_key
    for p in players:
        if tk(p["team"]) == my_team:
            continue
        for d in p.get("death_details", []):
            if d.get("killer_player_slot") != me["player_slot"]:
                continue
            pos = d.get("death_pos") or {}
            if pos.get("x") is None:
                continue
            ax.scatter([pos["x"]], [pos["y"]], marker="*", s=170, c="lime", edgecolors="black", zorder=4)
    ax.scatter([], [], marker="X", c="red", label="your deaths (numbered)")
    ax.scatter([], [], marker="*", c="lime", edgecolors="black", label="your kills")
    ax.legend(loc="lower right", fontsize=8)

    if bounds:
        ax.set_xlim(-bounds, bounds)
        ax.set_ylim(-bounds, bounds)
    ax.set_aspect("equal")
    ax.set_title(f"{name_of(heroes, me.get('hero_id'), 'hero#')} — path (color = time), deaths (X), kills (*)")
    ax.set_xticks([]); ax.set_yticks([])
    fig.tight_layout()
    fig.savefig(out_png)
    plt.close(fig)
    return True


def draw_fights(out_png, ev, D, F, heroes, max_panels=15, alone=None):
    """Grid of snapshots: positions of all 12 heroes just before key moments - teamfights,
    your deaths (not already inside a teamfight) and stretches where you were alone while
    the enemy grouped. If there are too many, the most important are kept (bad deaths,
    lost fights, alone-while-grouped first), shown in time order.
    Allies blue, enemies red, you gold star."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return False
    paths = ev.paths
    if not paths.ok:
        return False
    cands = []  # (priority, time, title)
    for f in F:
        pr = 3 if (f["result"] == "lost" and f["in_fight"]) or f["you_first"] else 2 if f["in_fight"] else 1
        cands.append((pr, f["t0"], f"teamfight {mmss(f['t0'])}: {f['result']} {f['enemy_dead']}-{f['ally_dead']}"
                      + (" (you died first)" if f["you_first"] else "") + ("" if f["in_fight"] else " (you not in it)")))
    fight_ts = [f["t0"] for f in F]
    for d in D:
        if not any(abs(d["t"] - ft) < 20 for ft in fight_ts):
            pr = {"bad": 3, "check": 2}.get(d["verdict"], 1)
            cands.append((pr, d["t"] - 5, f"your death {mmss(d['t'])} [{d['verdict']}] to {d['killer']}"))
    for w in alone or []:
        a = w["start"] * paths.interval
        cands.append((3, a + 5, f"alone while {w['enemy']} enemies grouped {mmss(a)}"))
    if not cands:
        return False
    keep = sorted(cands, key=lambda c: (-c[0], c[1]))[:max_panels]
    events = sorted((c[1], c[2]) for c in keep)
    # map outline from everyone's positions
    bg_x, bg_y = [], []
    for p in ev.P:
        for i, (_, x, y, a) in enumerate(paths.series(p["player_slot"])):
            if a and i % 7 == 0:
                bg_x.append(x)
                bg_y.append(y)
    cols = 3 if len(events) > 4 else 2 if len(events) > 1 else 1
    rows = math.ceil(len(events) / cols)
    fig, axes = plt.subplots(rows, cols, figsize=(5.2 * cols, 5.2 * rows), dpi=90, squeeze=False)
    for ax in axes.flat:
        ax.axis("off")
    for ax, (t, title) in zip(axes.flat, events):
        ax.axis("on")
        ax.scatter(bg_x, bg_y, s=1, c="#dddddd", zorder=0)
        snap = max(t - 3, 0)
        for p in ev.P:
            s = p["player_slot"]
            q = paths.pos_at(s, snap)
            if not q or not q[3]:
                continue
            name = dr_short(dr_name(heroes, p))
            if s == ev.slot:
                ax.scatter([q[1]], [q[2]], marker="*", s=320, c="gold", edgecolors="black", zorder=4)
                ax.annotate("YOU", (q[1], q[2]), xytext=(6, 6), textcoords="offset points", fontsize=8, weight="bold")
                continue
            ally = ev.team_of[s] == ev.team
            ax.scatter([q[1]], [q[2]], s=90, c="#2f6fdb" if ally else "#d9363e", edgecolors="white", zorder=3)
            ax.annotate(name, (q[1], q[2]), xytext=(5, -9), textcoords="offset points", fontsize=7,
                        color="#1d3f7a" if ally else "#8a1c21")
        dead_a = sum(1 for p in ev.P if ev.team_of[p["player_slot"]] == ev.team
                     and not (paths.pos_at(p["player_slot"], snap) or (0, 0, 0, True))[3])
        dead_e = sum(1 for p in ev.P if ev.team_of[p["player_slot"]] != ev.team
                     and not (paths.pos_at(p["player_slot"], snap) or (0, 0, 0, True))[3])
        ax.set_title(f"{title}\nsnapshot {mmss(snap)} · dead: {dead_a} ally / {dead_e} enemy", fontsize=9)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_aspect("equal")
    fig.suptitle("Where everyone was just before key moments (blue = your team, red = enemies, star = you)",
                 fontsize=12)
    fig.tight_layout(rect=[0, 0, 1, 0.97])
    fig.savefig(out_png)
    plt.close(fig)
    return True


def dr_name(heroes, p):
    return name_of(heroes, p.get("hero_id"), "hero#")


def dr_short(n):
    return n if len(n) <= 9 else n[:8] + "."


# -------------------------------------------------------------------- main ---
def parse_target(args):
    if args.match and "statlocker" in args.match:
        m = re.search(r"profile/(\d+)/matches/(\d+)", args.match)
        if not m:
            sys.exit("Couldn't parse statlocker URL")
        return int(m.group(2)), int(m.group(1))
    if not args.match or not args.account:
        sys.exit("Usage: deadlock_review.py MATCH_ID ACCOUNT_ID  (or a statlocker match URL)")
    return int(args.match), int(args.account)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("match", nargs="?", help="match id or statlocker match URL")
    ap.add_argument("account", nargs="?", help="your account id (Steam32)")
    ap.add_argument("--file", help="use a saved metadata JSON")
    ap.add_argument("--radius", type=float, default=2500)
    ap.add_argument("--dump-keys", action="store_true")
    ap.add_argument("--badge", help="compare with this hero at a rank, e.g. 115-116 (badge = tier*10 + subrank; "
                                    "Eternus 6 = 116). Downloads ~1000 games' summary stats once, then cached.")
    args = ap.parse_args()

    match_id, account_id = parse_target(args)
    cache = args.file or f"{match_id}_meta.json"
    meta = get_json(f"{API}/v1/matches/{match_id}/metadata", cache)
    if args.dump_keys:
        dump_keys(meta)
        return

    heroes, items = load_lookup("heroes"), load_lookup("items")
    report, me, paths, zoner, players, my_team, ev, D, K, F = build_report(
        meta, account_id, args.radius, heroes, items, badge=args.badge)
    md = Path(f"{match_id}_review.md")
    md.write_text(report, encoding="utf-8")
    print(f"Wrote {md}")
    png = Path(f"{match_id}_map.png")
    if draw_map(png, me, paths, players, my_team, heroes):
        print(f"Wrote {png}")
    fpng = Path(f"{match_id}_fights.png")
    alone = None
    try:
        import deadlock_macro
        mac = deadlock_macro.Macro(ev)
        alone = mac.grouping()[1] if mac.ok else None
    except Exception:  # noqa: BLE001
        pass
    if draw_fights(fpng, ev, D, F, heroes, alone=alone):
        print(f"Wrote {fpng}")


if __name__ == "__main__":
    main()
