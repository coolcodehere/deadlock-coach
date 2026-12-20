#!/usr/bin/env python3
"""
deadlock_compare.py - compare several Deadlock matches for one player to find
patterns (early farm, death timing/context, late-game throws).

Keep it in the same folder as deadlock_review.py (it reuses its helpers).

Usage:
  python deadlock_compare.py 34557552 URL_OR_MATCH_ID [URL_OR_MATCH_ID ...]
  python deadlock_compare.py 34557552 matches.txt      # one URL/id per line

Writes:
  compare_<account>.md      - per-game table, every death, and averages: paste into Claude
  <match>_review.md / .png  - the full single-match packet for each game
  <match>_meta.json         - cached raw data (re-runs are offline)
"""
import math
import re
import sys
from pathlib import Path

import deadlock_review as dr
import deadlock_events as de

CHECKPOINTS = [9, 15, 20, 25]   # minutes compared across games
LATE_MIN = 20                   # deaths after this count as "late"


def match_ids(args):
    out = []
    for a in args:
        if Path(a).is_file():
            out += match_ids([l.strip() for l in Path(a).read_text(encoding="utf-8").splitlines() if l.strip()])
            continue
        m = re.search(r"matches/(\d+)", a) or re.fullmatch(r"(\d+)", a.strip())
        if m:
            out.append(int(m.group(1)))
        else:
            print(f"[skip] can't read a match id from {a!r}", file=sys.stderr)
    return list(dict.fromkeys(out))  # dedupe, keep order


def interp(stats, key, t):
    """Linear interpolation of a stats field at time t (seconds)."""
    pts = [(s.get("time_stamp_s", 0), s.get(key, 0) or 0) for s in stats or []]
    if not pts:
        return None
    pts = [(0, 0)] + pts
    if t >= pts[-1][0]:
        return None  # game over before this checkpoint
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t0 <= t <= t1:
            return v0 + (v1 - v0) * (t - t0) / max(t1 - t0, 1)
    return None


def jungle_at(stats, t):
    a = interp(stats, "gold_neutral_creep", t) or 0
    b = interp(stats, "gold_neutral_creep_orbs", t) or 0
    return a + b


def analyze(meta, account_id, heroes, radius):
    mi = meta.get("match_info", meta)
    players = mi["players"]
    me = next((p for p in players if p.get("account_id") == account_id), None)
    if me is None:
        return None
    tk = dr.team_key
    my_team = tk(me["team"])
    allies = [p for p in players if tk(p["team"]) == my_team and p is not me]
    enemies = [p for p in players if tk(p["team"]) != my_team]
    lane = me.get("assigned_lane")
    opps = [e for e in enemies if lane is not None and e.get("assigned_lane") == lane]
    hero = lambda p: dr.name_of(heroes, p.get("hero_id"), "hero#")
    slot = {p["player_slot"]: p for p in players}
    dur = mi.get("duration_s", 0)

    g = dict(match_id=mi.get("match_id"), hero=hero(me), won=tk(mi.get("winning_team")) == my_team,
             dur=dur, kda=f"{me.get('kills')}/{me.get('deaths')}/{me.get('assists')}",
             opps=", ".join(hero(p) for p in opps) or "-")
    g["cp"] = {}
    for m in CHECKPOINTS:
        t = m * 60
        mine = interp(me.get("stats"), "net_worth", t)
        if mine is None:
            continue
        team = [interp(p.get("stats"), "net_worth", t) or 0 for p in allies + [me]]
        opp = [interp(p.get("stats"), "net_worth", t) or 0 for p in opps]
        lobby = sorted([interp(p.get("stats"), "net_worth", t) or 0 for p in players], reverse=True)
        g["cp"][m] = dict(mine=mine, vs_team=mine - sum(team) / len(team),
                          vs_opp=(mine - sum(opp) / len(opp)) if opp else None,
                          rank=1 + sum(1 for v in lobby if v > mine))
    g["jungle12"] = jungle_at(me.get("stats"), 12 * 60)
    team_j = [jungle_at(p.get("stats"), 12 * 60) for p in allies]
    g["team_jungle12"] = sum(team_j) / len(team_j) if team_j else 0
    s = me.get("stats") or [{}]
    cs15 = next((x for x in s if x.get("time_stamp_s", 0) >= 900), s[-1])
    g["cs15"] = (cs15.get("creep_kills", 0), cs15.get("possible_creeps", 0))
    last = s[-1]
    hit, miss = last.get("shots_hit", 0) or 0, last.get("shots_missed", 0) or 0
    g["acc"] = hit / (hit + miss) if hit + miss else None
    g["dmg"] = last.get("player_damage")
    g["dmg_rank"] = 1 + sum(1 for p in allies if ((p.get("stats") or [{}])[-1].get("player_damage") or 0) > (g["dmg"] or 0))

    # deaths with context
    paths = dr.Paths(mi.get("match_paths"))
    zoner = None
    if paths.ok:
        def spawn(team):
            pts = [paths.series(p["player_slot"])[0] for p in players
                   if tk(p["team"]) == team and paths.series(p["player_slot"])]
            return (sum(p[1] for p in pts) / len(pts), sum(p[2] for p in pts) / len(pts)) if pts else None
        a, b = spawn(my_team), spawn(tk(enemies[0]["team"])) if enemies else None
        if a and b and a != b:
            zoner = dr.Zoner(a, b)
    g["deaths"] = []
    for d in me.get("death_details", []):
        t = d.get("game_time_s", 0)
        pos = d.get("death_pos") or {}
        x, y = pos.get("x"), pos.get("y")
        near_e = near_a = None
        if paths.ok and x is not None:
            near_e = near_a = 0
            for p in players:
                if p is me:
                    continue
                q = paths.pos_at(p["player_slot"], t)
                if q and q[3] and math.hypot(q[1] - x, q[2] - y) <= radius:
                    if tk(p["team"]) == my_team:
                        near_a += 1
                    else:
                        near_e += 1
        lost = [dr.OBJECTIVES.get(o.get("team_objective_id"), o.get("team_objective_id"))
                for o in mi.get("objectives") or []
                if tk(o.get("team")) == my_team and o.get("destroyed_time_s")
                and t - 10 <= o["destroyed_time_s"] <= t + (d.get("death_duration_s") or 0) + 15]
        rank = None
        if t / 60 >= 1:
            nw = sorted([interp(p.get("stats"), "net_worth", t) or 0 for p in players], reverse=True)
            mine = interp(me.get("stats"), "net_worth", t)
            rank = (sum(1 for v in nw if v > (mine or 0)) + 1) if mine is not None else None
        kp = d.get("killer_pos") or {}
        g["deaths"].append(dict(
            t=t, where=zoner.label(x, y) if zoner and x is not None else "?",
            killer=hero(slot[d["killer_player_slot"]]) if d.get("killer_player_slot") in slot else "?",
            near_e=near_e, near_a=near_a, timer=d.get("death_duration_s") or 0, lost=lost, rank=rank,
            high=(kp.get("z") is not None and pos.get("z") is not None and kp["z"] - pos["z"] > 400)))
    try:
        ev = de.MatchEvents(meta, account_id, heroes, radius)
        D, K, F = ev.my_deaths(), ev.my_kills(), ev.teamfights()
        mine = [f for f in F if f["in_fight"]]
        g["ev"] = dict(
            ok=sum(d["verdict"] == "ok" for d in D), check=sum(d["verdict"] == "check" for d in D),
            bad=sum(d["verdict"] == "bad" for d in D),
            trades=sum(any("trade" in x for x in d["tags"]) for d in D), pulls=sum("pull" in d["tags"] for d in D),
            isolated=sum("isolated" in d["tags"] for d in D), first=sum("first to die" in d["tags"] for d in D),
            costly=sum(any(x.startswith("COSTLY") for x in d["tags"]) for d in D),
            dead_s=sum(d["timer"] for d in D), kills=len(K), picks=sum(k["kind"] == "pick" for k in K),
            fights=len(F), in_fights=len(mine), fights_won=sum(f["result"] == "won" for f in mine),
            missed_alive=sum(1 for f in F if not f["in_fight"] and not f["was_dead"]),
            fight_kills=sum(f["kills"] for f in mine), fight_first=sum(bool(f["you_first"]) for f in mine))
        g["death_tags"] = {d["t"]: f"{d['verdict']}: {', '.join(d['tags'])}" for d in D}
    except Exception as e:  # noqa: BLE001
        print(f"[warn] event analysis failed for {g['match_id']}: {e}", file=sys.stderr)
    return g


def fmt_signed(v):
    return "-" if v is None else f"{v:+.0f}"


def write_compare(games, account_id):
    L = [f"# Deadlock multi-match comparison — account {account_id}", ""]
    wins = sum(g["won"] for g in games)
    L.append(f"{len(games)} games, {wins}W-{len(games) - wins}L. Souls figures interpolated between API snapshots.\n")

    L.append("## Per game")
    hdr = ["match", "hero", "result", "len", "K/D/A", "lane vs"] + \
          [f"souls Δ team @{m}" for m in CHECKPOINTS] + [f"Δ lane opps @{m}" for m in (9, 15)] + \
          ["jungle souls @12 (team avg)", "CS @15", "acc", "dmg rank (team)"]
    L.append("| " + " | ".join(hdr) + " |")
    L.append("|" + "---|" * len(hdr))
    for g in games:
        row = [str(g["match_id"]), g["hero"], "W" if g["won"] else "L", dr.mmss(g["dur"]), g["kda"], g["opps"]]
        row += [fmt_signed(g["cp"].get(m, {}).get("vs_team")) for m in CHECKPOINTS]
        row += [fmt_signed(g["cp"].get(m, {}).get("vs_opp")) for m in (9, 15)]
        row += [f"{g['jungle12']:.0f} ({g['team_jungle12']:.0f})",
                f"{g['cs15'][0]}/{g['cs15'][1]}",
                f"{g['acc']:.0%}" if g["acc"] is not None else "-",
                f"{g['dmg_rank']}/6"]
        L.append("| " + " | ".join(row) + " |")

    L.append("\n## Every death")
    L.append("| match | result | time | verdict / tags | where | killer | enemies/allies nearby | your souls rank in lobby | dead for | objectives lost meanwhile |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    all_deaths = []
    for g in games:
        for d in g["deaths"]:
            all_deaths.append((g, d))
            near = f"{d['near_e']}/{d['near_a']}" if d["near_e"] is not None else "?"
            L.append(f"| {g['match_id']} | {'W' if g['won'] else 'L'} | {dr.mmss(d['t'])} | "
                     f"{g.get('death_tags', {}).get(d['t'], '-')} | {d['where']} | "
                     f"{d['killer']}{' (from above)' if d['high'] else ''} | {near} | "
                     f"{d['rank'] or '?'}/12 | {d['timer']}s | {', '.join(map(str, d['lost'])) or '-'} |")

    # deaths / fights per game
    if any("ev" in g for g in games):
        L.append("\n## Deaths, kills and teamfights per game")
        L.append("Death verdicts are heuristics (ok = trade or pull; bad = isolated, costly, or first to die in a lost fight). "
                 "Ask the player about intent before calling a death a mistake.")
        L.append("| match | result | deaths ok/check/bad | trades | pulls | isolated | first to die | costly | time dead | kills (picks) | teamfights in/total | won | kills in fights | missed while alive |")
        L.append("|" + "---|" * 14)
        for g in games:
            e = g.get("ev")
            if not e:
                continue
            L.append(f"| {g['match_id']} | {'W' if g['won'] else 'L'} | {e['ok']}/{e['check']}/{e['bad']} | {e['trades']} | "
                     f"{e['pulls']} | {e['isolated']} | {e['first']} | {e['costly']} | {e['dead_s'] // 60}m{e['dead_s'] % 60:02d}s | "
                     f"{e['kills']} ({e['picks']}) | {e['in_fights']}/{e['fights']} | {e['fights_won']} | {e['fight_kills']} | {e['missed_alive']} |")

    # aggregates
    n = len(games)
    avg = lambda xs: sum(xs) / len(xs) if xs else float("nan")
    L.append("\n## Averages / patterns")
    for m in CHECKPOINTS:
        v = [g["cp"][m]["vs_team"] for g in games if m in g["cp"]]
        L.append(f"- Souls vs team average at {m}:00: {avg(v):+.0f} (behind in {sum(x < 0 for x in v)}/{len(v)} games)")
    for m in (9, 15):
        v = [g["cp"][m]["vs_opp"] for g in games if m in g["cp"] and g["cp"][m]["vs_opp"] is not None]
        if v:
            L.append(f"- Souls vs lane opponents at {m}:00: {avg(v):+.0f} (behind in {sum(x < 0 for x in v)}/{len(v)})")
    L.append(f"- Jungle souls by 12:00: you {avg([g['jungle12'] for g in games]):.0f} vs teammates "
             f"{avg([g['team_jungle12'] for g in games]):.0f}")
    accs = [g["acc"] for g in games if g["acc"] is not None]
    if accs:
        L.append(f"- Accuracy: {avg(accs):.0%}")
    late = [(g, d) for g, d in all_deaths if d["t"] >= LATE_MIN * 60]
    outnum = [(g, d) for g, d in all_deaths if d["near_e"] is not None and d["near_e"] > d["near_a"]]
    rich = [(g, d) for g, d in all_deaths if d["rank"] and d["rank"] <= 3]
    costly = [(g, d) for g, d in all_deaths if d["lost"]]
    L.append(f"- Deaths: {len(all_deaths)} total, {len(all_deaths) / n:.1f}/game; "
             f"{len(late)} after {LATE_MIN}:00 (avg timer {avg([d['timer'] for _, d in late]):.0f}s)")
    L.append(f"- Deaths while outnumbered (more enemies than allies nearby): {len(outnum)}/{len(all_deaths)}")
    L.append(f"- Deaths while top-3 richest in lobby: {len(rich)}/{len(all_deaths)}")
    L.append(f"- Deaths that coincided with losing objectives: {len(costly)}/{len(all_deaths)} "
             f"({sum(len(d['lost']) for _, d in costly)} objectives)")
    for label, sel in (("wins", True), ("losses", False)):
        gs = [g for g in games if g["won"] == sel]
        if gs:
            ds = [d for g in gs for d in g["deaths"]]
            L.append(f"- In {label}: {len(ds) / len(gs):.1f} deaths/game, "
                     f"{sum(d['t'] >= LATE_MIN * 60 for d in ds) / len(gs):.1f} late deaths/game")

    L.append("\n---\nPrompt idea: *\"These are my last few Deadlock games. What patterns repeat across them, "
             "which one costs me the most games, and what's one concrete habit to fix first?\"*")
    out = Path(f"compare_{account_id}.md")
    out.write_text("\n".join(L), encoding="utf-8")
    return out


def main():
    a = sys.argv[1:]
    radius = 2500.0
    if "--radius" in a:
        i = a.index("--radius"); radius = float(a[i + 1]); del a[i:i + 2]
    if len(a) < 2 or not a[0].isdigit():
        sys.exit(__doc__)
    account_id, ids = int(a[0]), match_ids(a[1:])
    heroes, items = dr.load_lookup("heroes"), dr.load_lookup("items")
    games = []
    for mid in ids:
        try:
            meta = dr.get_json(f"{dr.API}/v1/matches/{mid}/metadata", f"{mid}_meta.json")
        except Exception as e:  # noqa: BLE001
            print(f"[skip] {mid}: {e}", file=sys.stderr)
            continue
        g = analyze(meta, account_id, heroes, radius)
        if g is None:
            print(f"[skip] {mid}: account {account_id} not in match", file=sys.stderr)
            continue
        games.append(g)
        try:  # also write the full single-match packet + map
            report, me, paths, _, players, my_team = dr.build_report(meta, account_id, radius, heroes, items)[:6]
            Path(f"{mid}_review.md").write_text(report, encoding="utf-8")
            dr.draw_map(Path(f"{mid}_map.png"), me, paths, players, my_team, heroes)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] single-match packet failed for {mid}: {e}", file=sys.stderr)
        print(f"ok {mid}: {g['hero']} {'W' if g['won'] else 'L'}")
    if not games:
        sys.exit("No games analyzed.")
    print(f"Wrote {write_compare(games, account_id)}")


if __name__ == "__main__":
    main()
