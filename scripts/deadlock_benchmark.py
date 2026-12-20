#!/usr/bin/env python3
"""
deadlock_benchmark.py - compare a player's recent games on one hero against
players of a target rank on the same hero.

Keep it in the same folder as deadlock_review.py (it reuses its helpers).

Usage:
  python deadlock_benchmark.py ACCOUNT_ID --badge 115-116
  python deadlock_benchmark.py ACCOUNT_ID --badge 65-66 --hero Shiv --games 10
  python deadlock_benchmark.py ACCOUNT_ID --badge 115-116 --match-ids 149448878 149326988

--badge   lobby average rank range. badge = tier*10 + subrank, tiers:
          1 Initiate, 2 Seeker, 3 Alchemist, 4 Arcanist, 5 Ritualist, 6 Emissary,
          7 Archon, 8 Oracle, 9 Phantom, 10 Ascendant, 11 Eternus
          (Eternus 6 = 116, Emissary 6 = 66). High-rank lobbies are rare: widen the range if few games come back.
--hero    hero name or id (default: the player's most-played hero in recent games)
--games   how many of the player's recent games on that hero to use (default 7)
--deep    how many benchmark games to download in full for phase/position/build
          comparison (default 16; each is ~1-2 MB)
--days    how far back to look for benchmark games (default 45)

Writes benchmark_<account>_<hero>.md - paste into Claude.
"""
import argparse
import json
import math
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import deadlock_review as dr

TIERS = ["", "Initiate", "Seeker", "Alchemist", "Arcanist", "Ritualist", "Emissary", "Archon",
         "Oracle", "Phantom", "Ascendant", "Eternus"]


def badge_name(b):
    t, s = divmod(int(b), 10)
    return f"{TIERS[t]} {s}" if 0 < t < len(TIERS) else str(b)


def pct(values, ps=(25, 50, 75, 90)):
    v = sorted(values)
    if not v:
        return {p: None for p in ps}
    return {p: v[min(int(len(v) * p / 100), len(v) - 1)] for p in ps}


def percentile_of(values, x):
    v = sorted(values)
    return 100 * sum(1 for y in v if y < x) / len(v) if v else None


def at(p, t):
    best = {}
    for s in p.get("stats") or []:
        if s.get("time_stamp_s", 0) <= t:
            best = s
    return best


def per_min(p, a, b, key):
    A, B = at(p, a), at(p, b)
    m = (B.get("time_stamp_s", 0) - A.get("time_stamp_s", 0)) / 60
    return None if m < 3 else (B.get(key, 0) - A.get(key, 0)) / m


def deep_analyze(meta, account_id, items):
    """Phase rates, distance to team, death context and build for one player."""
    mi = meta.get("match_info", meta)
    P = mi["players"]
    me = next((p for p in P if p.get("account_id") == account_id), None)
    if me is None or not me.get("stats"):
        return None
    tk = dr.team_key
    team = tk(me["team"])
    allies = [p for p in P if tk(p["team"]) == team and p is not me]
    f = me["stats"][-1]
    g = dict(won=tk(mi.get("winning_team")) == team, dur=mi.get("duration_s", 0),
             nw=me.get("net_worth", 0), dmg=f.get("player_damage", 0), deaths=me.get("deaths", 0))
    team_dmg = sum((p.get("stats") or [{}])[-1].get("player_damage", 0) for p in allies + [me]) or 1
    g["dmg_share"] = g["dmg"] / team_dmg
    for name, a, b in (("0-20", 0, 1200), ("20-35", 1200, 2100), ("35+", 2100, 10 ** 6)):
        g[f"dpm {name}"] = per_min(me, a, b, "player_damage")
        g[f"taken/min {name}"] = per_min(me, a, b, "player_damage_taken")
        g[f"souls/min {name}"] = per_min(me, a, b, "net_worth")
    paths = dr.Paths(mi.get("match_paths"))
    dists, far, late, outnum, alone = [], 0, 0, 0, 0
    if paths.ok:
        my = paths.series(me["player_slot"])
        aser = [paths.series(p["player_slot"]) for p in allies]
        for i, (t, x, y, alive) in enumerate(my):
            if t < 1200 or not alive or i % 5:
                continue
            ds = [math.hypot(s[i][1] - x, s[i][2] - y) for s in aser if i < len(s) and s[i][3]]
            if ds:
                d = min(ds)
                dists.append(d)
                far += d > 3000
        for d in me.get("death_details", []):
            t, pos = d.get("game_time_s", 0), d.get("death_pos") or {}
            late += t >= 1200
            ne = na = 0
            for p in P:
                if p is me:
                    continue
                q = paths.pos_at(p["player_slot"], t)
                if q and q[3] and math.hypot(q[1] - pos.get("x", 0), q[2] - pos.get("y", 0)) <= 2500:
                    if tk(p["team"]) == team:
                        na += 1
                    else:
                        ne += 1
            outnum += ne > na
            alone += na == 0
    g["ally dist (median, after 20m)"] = sorted(dists)[len(dists) // 2] if dists else None
    g["% time 3000+ from team"] = 100 * far / len(dists) if dists else None
    g["deaths after 20m"] = late
    g["deaths outnumbered"] = outnum
    g["deaths no ally near"] = alone
    final, spent = [], defaultdict(int)
    for it in me.get("items", []):
        rec = items.get(it.get("item_id"), {})
        if rec.get("type") != "upgrade" or it.get("sold_time_s"):
            continue
        final.append(rec.get("name", it.get("item_id")))
        spent[rec.get("item_slot_type", "?")] += rec.get("cost", 0) or 0
    g["final"], g["spent"] = final, dict(spent)
    return g


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("account", type=int)
    ap.add_argument("--badge", required=True, help="e.g. 115-116")
    ap.add_argument("--hero")
    ap.add_argument("--games", type=int, default=7)
    ap.add_argument("--match-ids", nargs="*", type=int)
    ap.add_argument("--deep", type=int, default=16)
    ap.add_argument("--days", type=int, default=45)
    a = ap.parse_args()
    lo, _, hi = a.badge.partition("-")
    lo, hi = int(lo), int(hi or lo)

    heroes, items = dr.load_lookup("heroes"), dr.load_lookup("items")
    by_name = {v.get("name", "").lower(): k for k, v in heroes.items()}

    # ---- the player's games
    history = dr.get_json(f"{dr.API}/v1/players/{a.account}/match-history")
    if a.hero:
        hero_id = int(a.hero) if a.hero.isdigit() else by_name.get(a.hero.lower())
        if hero_id is None:
            sys.exit(f"Unknown hero {a.hero!r}")
    else:
        hero_id = Counter(h["hero_id"] for h in history[:30]).most_common(1)[0][0]
    hero = dr.name_of(heroes, hero_id, "hero#")
    ids = a.match_ids or [h["match_id"] for h in history if h["hero_id"] == hero_id][:a.games]
    print(f"Player {a.account} on {hero}: {len(ids)} games")
    mine = []
    for mid in ids:
        try:
            meta = dr.get_json(f"{dr.API}/v1/matches/{mid}/metadata", f"{mid}_meta.json")
        except Exception as e:  # noqa: BLE001
            print(f"[skip] {mid}: {e}", file=sys.stderr)
            continue
        g = deep_analyze(meta, a.account, items)
        if g:
            g["match_id"] = mid
            mine.append(g)
    if not mine:
        sys.exit("No usable games for the player.")

    # ---- benchmark population (final stats only, cheap)
    since = int(time.time()) - a.days * 86400
    url = (f"{dr.API}/v1/matches/metadata?hero_ids={hero_id}&min_average_badge={lo}&max_average_badge={hi}"
           f"&min_unix_timestamp={since}&min_duration_s=900&include_info=true&include_player_info=true"
           f"&include_player_final_stats=true&limit=1000&order_by=match_id&order_direction=desc")
    print("Downloading benchmark games (can take a minute)...")
    bench = dr.get_json(url, f"bench_{hero_id}_{lo}-{hi}_{a.days}d.json")
    rows = []
    for m in bench:
        for p in m.get("players", []):
            fs = p.get("final_stats") or {}
            if p.get("hero_id") != hero_id or fs.get("player_damage") is None or p.get("account_id") == a.account:
                continue
            mins = m["duration_s"] / 60
            rows.append(dict(match_id=m["match_id"], account=p["account_id"], won=m["winning_team"] == p["team"],
                             dur=m["duration_s"], badge=m.get("average_badge"),
                             dpm=fs["player_damage"] / mins,
                             per1k=fs["player_damage"] / max(p.get("net_worth", 1), 1) * 1000,
                             spm=p.get("net_worth", 0) / mins,
                             dthpm=p.get("deaths", 0) / mins))
    if len(rows) < 30:
        print(f"[warn] only {len(rows)} benchmark players - widen --badge or --days", file=sys.stderr)
    if not rows:
        sys.exit("No benchmark games found.")

    # ---- deep benchmark sample: full metadata for the longest-ish recent games
    deep_rows = [r for r in rows if r["dur"] >= 1800][:a.deep] or rows[:a.deep]
    deep = []
    for r in deep_rows:
        try:
            meta = dr.get_json(f"{dr.API}/v1/matches/{r['match_id']}/metadata", f"bench_{r['match_id']}_meta.json")
        except Exception as e:  # noqa: BLE001
            print(f"[skip] bench {r['match_id']}: {e}", file=sys.stderr)
            continue
        g = deep_analyze(meta, r["account"], items)
        if g:
            deep.append(g)

    # ---- report
    badges = Counter(badge_name(r["badge"]) for r in rows)
    L = [f"# {hero} benchmark — account {a.account} vs lobbies averaging {badge_name(lo)}–{badge_name(hi)}", ""]
    L.append(f"Benchmark: {len(rows)} {hero} players from the last {a.days} days "
             f"(lobby averages: {', '.join(f'{k} ×{v}' for k, v in badges.most_common())}). "
             f"Benchmark win rate {100 * sum(r['won'] for r in rows) / len(rows):.0f}%. "
             f"Deep comparison: {len(deep)} of those games downloaded in full.")
    L.append(f"Player: {len(mine)} recent {hero} games, {sum(g['won'] for g in mine)}W-{sum(not g['won'] for g in mine)}L.\n")

    def f0(x):
        return "-" if x is None else (f"{x:.1f}" if abs(x) < 20 and x != int(x) else f"{x:,.0f}")

    L.append("## Whole-game percentiles")
    L.append("| metric | 25th | median | 75th | 90th | player avg | player percentile |")
    L.append("|---|---|---|---|---|---|---|")
    my_metrics = {
        "hero damage / min": sum(g["dmg"] / (g["dur"] / 60) for g in mine) / len(mine),
        "damage per 1k souls": sum(g["dmg"] / max(g["nw"], 1) * 1000 for g in mine) / len(mine),
        "souls / min": sum(g["nw"] / (g["dur"] / 60) for g in mine) / len(mine),
        "deaths / 10 min": sum(g["deaths"] / (g["dur"] / 60) for g in mine) / len(mine) * 10,
    }
    for label, key, scale in (("hero damage / min", "dpm", 1), ("damage per 1k souls", "per1k", 1),
                              ("souls / min", "spm", 1), ("deaths / 10 min", "dthpm", 10)):
        vals = [r[key] * scale for r in rows]
        q = pct(vals)
        mv = my_metrics[label]
        p_ = percentile_of(vals, mv)
        L.append(f"| {label} | {f0(q[25])} | {f0(q[50])} | {f0(q[75])} | {f0(q[90])} | {f0(mv)} | "
                 f"{p_:.0f}th{' (lower is better)' if 'deaths' in label else ''} |")
    L.append("\nMedian hero damage/min by game length and result:")
    for lab, sel in (("< 30 min", lambda r: r["dur"] < 1800), ("30–40 min", lambda r: 1800 <= r["dur"] < 2400),
                     ("40+ min", lambda r: r["dur"] >= 2400), ("wins", lambda r: r["won"]),
                     ("losses", lambda r: not r["won"])):
        v = [r["dpm"] for r in rows if sel(r)]
        L.append(f"- {lab}: {f0(pct(v)[50])} (n={len(v)})")

    def avg(gs, k):
        v = [g[k] for g in gs if g.get(k) is not None]
        return sum(v) / len(v) if v else None

    L.append("\n## Deep comparison (averages)")
    keys = ["dpm 0-20", "dpm 20-35", "dpm 35+", "taken/min 0-20", "taken/min 20-35", "taken/min 35+",
            "souls/min 0-20", "souls/min 20-35", "souls/min 35+", "ally dist (median, after 20m)",
            "% time 3000+ from team", "deaths", "deaths after 20m", "deaths outnumbered", "deaths no ally near"]
    dw, dl = [g for g in deep if g["won"]], [g for g in deep if not g["won"]]
    L.append(f"| metric | player ({len(mine)}) | benchmark ({len(deep)}) | bench wins ({len(dw)}) | bench losses ({len(dl)}) |")
    L.append("|---|---|---|---|---|")
    for k in keys:
        L.append(f"| {k} | {f0(avg(mine, k))} | {f0(avg(deep, k))} | {f0(avg(dw, k))} | {f0(avg(dl, k))} |")
    L.append(f"| damage share of team | {100 * avg(mine, 'dmg_share'):.0f}% | {100 * (avg(deep, 'dmg_share') or 0):.0f}% | | |")
    L.append(f"| avg game length (min) | {avg(mine, 'dur') / 60:.0f} | {(avg(deep, 'dur') or 0) / 60:.0f} | | |")

    L.append("\n## Builds (items still owned at game end)")
    for label, gs in (("Player", mine), ("Benchmark", deep)):
        if not gs:
            continue
        sp = defaultdict(int)
        for g in gs:
            for k, v in g["spent"].items():
                sp[k] += v
        tot = sum(sp.values()) or 1
        c = Counter(n for g in gs for n in g["final"])
        L.append(f"- **{label} souls by item color:** " +
                 ", ".join(f"{k} {100 * v / tot:.0f}%" for k, v in sorted(sp.items(), key=lambda kv: -kv[1])))
        L.append(f"- **{label} most common items:** " +
                 ", ".join(f"{n} {100 * v / len(gs):.0f}%" for n, v in c.most_common(15)))

    L.append("\n## Player's games")
    for g in mine:
        L.append(f"- {g['match_id']}: {'W' if g['won'] else 'L'} {g['dur'] // 60}m, "
                 f"{g['dmg'] / (g['dur'] / 60):,.0f} dmg/min, {g['dmg'] / max(g['nw'], 1) * 1000:,.0f} per 1k souls, "
                 f"{g['deaths']} deaths")
    L.append("\nNotes: damage = damage to enemy heroes. Benchmark lobbies are a different skill level; "
             "differences in game length shift per-minute numbers (longer games -> higher).")
    out = Path(f"benchmark_{a.account}_{hero.replace(' ', '_')}.md")
    out.write_text("\n".join(L), encoding="utf-8")
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
