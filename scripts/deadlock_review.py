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
        return json.loads(Path(cache).read_text())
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
        Path(cache).write_text(json.dumps(data))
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
        p = self.by_slot.get(slot)
        if not p:
            return []
        xs, ys = p.get("x_pos", []), p.get("y_pos", [])
        alive = p.get("alive") or [True] * len(xs)
        out = []
        for i, (qx, qy) in enumerate(zip(xs, ys)):
            x = p["x_min"] + qx / self.xres * (p["x_max"] - p["x_min"])
            y = p["y_min"] + qy / self.yres * (p["y_max"] - p["y_min"])
            out.append((i * self.interval, x, y, bool(alive[i]) if i < len(alive) else True))
        return out

    def pos_at(self, slot, t):
        s = self.series(slot)
        if not s:
            return None
        i = min(int(t / self.interval), len(s) - 1)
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


def build_report(meta, account_id, radius, heroes, items):
    mi = meta.get("match_info", meta)
    players = mi["players"]
    me = next((p for p in players if p.get("account_id") == account_id), None)
    if me is None:
        ids = [p.get("account_id") for p in players]
        sys.exit(f"Account {account_id} not in match. Players: {ids}")

    my_team = team_key(me["team"])
    slot_info = {p["player_slot"]: p for p in players}
    hero = lambda p: name_of(heroes, p.get("hero_id"), "hero#")
    duration = mi.get("duration_s", 0)
    won = team_key(mi.get("winning_team")) == my_team

    allies = [p for p in players if team_key(p["team"]) == my_team and p is not me]
    enemies = [p for p in players if team_key(p["team"]) != my_team]
    lane = me.get("assigned_lane")
    lane_mates = [a for a in allies if lane is not None and a.get("assigned_lane") == lane]
    lane_opps = [e for e in enemies if lane is not None and e.get("assigned_lane") == lane]
    lane_opp = lane_opps[0] if lane_opps else None

    L = []
    L.append(f"# Deadlock match {mi.get('match_id', '')} review packet")
    L.append(f"- Player: account {account_id} on **{hero(me)}**  |  Result: **{'WIN' if won else 'LOSS'}**  |  Length: {mmss(duration)}")
    L.append(f"- Final K/D/A: {me.get('kills')}/{me.get('deaths')}/{me.get('assists')}  |  "
             f"Net worth: {me.get('net_worth')}  |  Last hits: {me.get('last_hits')}  |  Denies: {me.get('denies')}")
    L.append(f"- Allies: {', '.join(hero(p) for p in allies)}")
    L.append(f"- Enemies: {', '.join(hero(p) for p in enemies)}")
    if lane_opps:
        L.append(f"- Lane: you + {', '.join(hero(p) for p in lane_mates) or 'solo'} vs "
                 f"**{', '.join(hero(p) for p in lane_opps)}** (lane {lane})")
    for w in NAME_WARNINGS:
        L.append(f"- NOTE: {w}")

    # ---- souls / damage curve (at the API's actual snapshot times)
    L.append("\n## Economy over time (API snapshots)")
    L.append("| time | my souls | lane opps avg | team avg | enemy avg | K/D/A | hero dmg | dmg taken | lane CS | souls: lane/jungle/kills/objectives/urns+crates |")
    L.append("|" + "---|" * 10)
    def nw_at(p, t):
        x = snapshot_at(p.get("stats"), t / 60)
        return x.get("net_worth", 0) if x else 0
    for s_ in me.get("stats", []):
        t = s_.get("time_stamp_s", 0)
        team_avg = sum(nw_at(p, t) for p in allies + [me]) / (len(allies) + 1)
        enemy_avg = sum(nw_at(p, t) for p in enemies) / max(len(enemies), 1)
        opp = f"{sum(nw_at(p, t) for p in lane_opps) / len(lane_opps):.0f}" if lane_opps else "-"
        g = lambda *ks: sum(s_.get(k, 0) or 0 for k in ks)
        src = (f"{g('gold_lane_creep', 'gold_lane_creep_orbs')}/{g('gold_neutral_creep', 'gold_neutral_creep_orbs')}/"
               f"{g('gold_player', 'gold_player_orbs')}/{g('gold_boss', 'gold_boss_orb')}/{g('gold_treasure')}")
        cs = f"{s_.get('creep_kills', '?')}/{s_.get('possible_creeps', '?')}"
        L.append(f"| {mmss(t)} | {s_.get('net_worth', '?')} | {opp} | {team_avg:.0f} | {enemy_avg:.0f} | "
                 f"{s_.get('kills', '?')}/{s_.get('deaths', '?')}/{s_.get('assists', '?')} | "
                 f"{s_.get('player_damage', '?')} | {s_.get('player_damage_taken', '?')} | {cs} | {src} |")
    last = (me.get("stats") or [{}])[-1]
    hits, miss = last.get("shots_hit", 0) or 0, last.get("shots_missed", 0) or 0
    if hits + miss:
        L.append(f"\nFinal: accuracy {hits / (hits + miss):.0%}, damage taken {last.get('player_damage_taken', '?')}, "
                 f"healing {last.get('player_healing', '?')}, objective dmg {last.get('boss_damage', '?')}, "
                 f"souls lost to deaths {last.get('gold_death_loss', '?')}")

    # ---- build order
    L.append("\n## Build order (shop items)")
    buys = sorted(me.get("items", []), key=lambda i: i.get("game_time_s", 0))
    ability_ups = []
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
        cost = rec.get("cost")
        sold = it.get("sold_time_s")
        line = f"- {mmss(it.get('game_time_s'))}  {nm}" + (f" ({cost})" if cost else "")
        if sold:
            line += f"  — sold {mmss(sold)}"
        L.append(line)
    if ability_ups:
        L.append("\n**Ability points:** " + ", ".join(ability_ups))

    # ---- positions / zones
    paths = Paths(mi.get("match_paths"))
    zoner = None
    if paths.ok:
        my_series = paths.series(me["player_slot"])
        # Bases: average spawn position of each team (first path sample)
        def spawn(team):
            pts = [paths.series(p["player_slot"])[0] for p in players
                   if team_key(p["team"]) == team and paths.series(p["player_slot"])]
            return (sum(p[1] for p in pts) / len(pts), sum(p[2] for p in pts) / len(pts))
        enemy_team = team_key(enemies[0]["team"]) if enemies else None
        own_base, enemy_base = spawn(my_team), spawn(enemy_team)
        if own_base != enemy_base:
            zoner = Zoner(own_base, enemy_base)

    # ---- deaths / kills / teamfights (see deadlock_events.py)
    try:
        import deadlock_events
        ev_md, *_ = deadlock_events.MatchEvents(meta, account_id, heroes, radius).markdown()
        L.append(ev_md)
    except Exception as e:  # noqa: BLE001
        L.append(f"\n## Deaths\n(event analysis failed: {e})")

    # ---- movement timeline
    if paths.ok and zoner:
        L.append("\n## Movement timeline (dominant zone per 30s, merged)")
        L.append(f"(zones are relative to YOUR base; 'nearby' radius {radius} units)")
        buckets = {}
        for t, x, y, alive in my_series:
            b = int(t // 30)
            buckets.setdefault(b, []).append("DEAD" if not alive else zoner.label(x, y))
        merged = []
        for b in sorted(buckets):
            z = Counter(buckets[b]).most_common(1)[0][0]
            if merged and merged[-1][2] == z:
                merged[-1][1] = b
            else:
                merged.append([b, b, z])
        for start, end, z in merged:
            L.append(f"- {mmss(start * 30)}–{mmss((end + 1) * 30)}: {z}")
    else:
        L.append("\n## Movement timeline\n(no position data in this match's metadata)")

    # ---- objectives
    objs = mi.get("objectives") or []
    if objs:
        L.append("\n## Objectives destroyed")
        for o in sorted(objs, key=lambda o: o.get("destroyed_time_s") or 1e9):
            ts = o.get("destroyed_time_s")
            if not ts:
                continue
            side = "ours" if team_key(o.get("team")) == my_team else "theirs"
            oname = OBJECTIVES.get(o.get("team_objective_id"), o.get("team_objective", o.get("team_objective_id")))
            L.append(f"- {mmss(ts)} {oname} ({'we lost it' if side == 'ours' else 'we took it'})")

    L.append("\n---\nPrompt idea: *\"Here's a Deadlock match packet. Review my laning, rotations, "
             "deaths, and build timing. Point out the 3 highest-impact mistakes and what I should "
             "have done instead.\"* Attach the map image too.")
    return "\n".join(L), me, paths, zoner, players, my_team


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
    args = ap.parse_args()

    match_id, account_id = parse_target(args)
    cache = args.file or f"{match_id}_meta.json"
    meta = get_json(f"{API}/v1/matches/{match_id}/metadata", cache)
    if args.dump_keys:
        dump_keys(meta)
        return

    heroes, items = load_lookup("heroes"), load_lookup("items")
    report, me, paths, zoner, players, my_team = build_report(meta, account_id, args.radius, heroes, items)
    md = Path(f"{match_id}_review.md")
    md.write_text(report)
    print(f"Wrote {md}")
    png = Path(f"{match_id}_map.png")
    if draw_map(png, me, paths, players, my_team, heroes):
        print(f"Wrote {png}")


if __name__ == "__main__":
    main()
