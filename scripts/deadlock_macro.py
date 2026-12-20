"""
deadlock_macro.py - macro / map-awareness analysis for one player in one match.

Built on the per-second player paths in the match metadata. For every player and
every second the API records position, health (% - 0 means dead), a combat state
and a movement type (Valve's ECombatType / EMoveType):
  combat_type: 0 out of combat, 1 fighting heroes, 2 fighting enemy NPCs (lane troopers,
               guardians/walkers/base objectives), 3 fighting neutrals (jungle camps)
  move_type:   0 normal, 1 ability, 2 ability debuff, 3 ground dash, 4 slide,
               5 rope climbing, 6 ziplining, 7 in air, 8 air dash

From that this module derives, for the player and for the whole lobby:
  - time breakdown per phase: fighting heroes / lane & objectives / jungle /
    moving / idle / in base / dead
  - grouping: how often you were with a teammate, and how grouped each team was
  - "alone while they group" windows: enemy team grouped (4+) while you were away
    from your team, and what happened meanwhile
  - presence at each objective that fell (approximate location from who was hitting it)
  - lane phase: when your lane opponents left lane, and what you did meanwhile
"""
import math
from collections import Counter

import deadlock_review as dr

PHASES = [(0, 600, "0-10"), (600, 1200, "10-20"), (1200, 1800, "20-30"), (1800, 10 ** 6, "30+")]
GROUP_R = 3000      # units: "with a teammate" / cluster linkage
IDLE_SPEED = 60     # units per second: below this, out of combat, counts as idle
CATS = ["fighting heroes", "lane & objectives", "jungle", "moving", "idle", "in base", "dead"]


def _d(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def phase_of(t):
    return next(lbl for a, b, lbl in PHASES if a <= t < b)


class Macro:
    def __init__(self, ev):
        """ev: deadlock_events.MatchEvents (shares players, zoner, deaths, objectives)."""
        self.ev = ev
        mp = ev.mi.get("match_paths") or {}
        self.ok = bool(mp.get("paths"))
        if not self.ok:
            return
        self.interval = mp.get("interval_s", 1) or 1
        xr, yr = mp.get("x_resolution", 16383) or 16383, mp.get("y_resolution", 16383) or 16383
        self.track = {}
        for p in mp["paths"]:
            n = len(p.get("x_pos", []))
            xs = [p["x_min"] + q / xr * (p["x_max"] - p["x_min"]) for q in p["x_pos"]]
            ys = [p["y_min"] + q / yr * (p["y_max"] - p["y_min"]) for q in p["y_pos"]]
            hp = p.get("health") or []
            alive = p.get("alive") or ([h > 0 for h in hp] if hp else [True] * n)
            self.track[p["player_slot"]] = dict(
                x=xs, y=ys, alive=alive,
                combat=p.get("combat_type") or [0] * n, move=p.get("move_type") or [0] * n, hp=hp)
        dur = ev.mi.get("duration_s") or 0
        self.n = max(len(t["x"]) for t in self.track.values())
        if dur:
            self.n = min(self.n, int(dur / self.interval) + 1)
        self.slots = list(self.track)
        self.team_of = ev.team_of
        self.me = ev.slot
        self.zoner = ev.zoner
        self._bases()

    # ------------------------------------------------------------ helpers
    def _bases(self):
        """Each team's base = where its players spend the first seconds (spawn)."""
        self.base = {}
        for team in set(self.team_of.values()):
            pts = [(self.track[s]["x"][0], self.track[s]["y"][0]) for s in self.slots
                   if self.team_of.get(s) == team and self.track[s]["x"]]
            if pts:
                self.base[team] = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

    def pos(self, s, i):
        t = self.track.get(s)
        if not t or i >= len(t["x"]):
            return None
        return (t["x"][i], t["y"][i])

    def alive(self, s, i):
        t = self.track.get(s)
        return bool(t and i < len(t["alive"]) and t["alive"][i])

    def in_own_base(self, s, i):
        b = self.base.get(self.team_of.get(s))
        p = self.pos(s, i)
        return bool(b and p and _d(p, b) < 2500)

    def category(self, s, i):
        t = self.track[s]
        if not self.alive(s, i):
            return "dead"
        c = t["combat"][i] if i < len(t["combat"]) else 0
        if c == 1:
            return "fighting heroes"
        if c == 2:
            return "lane & objectives"
        if c == 3:
            return "jungle"
        if self.in_own_base(s, i):
            return "in base"
        if (t["move"][i] if i < len(t["move"]) else 0) == 6:
            return "moving"
        if i > 0:
            p0, p1 = self.pos(s, i - 1), self.pos(s, i)
            if p0 and p1 and _d(p0, p1) / self.interval < IDLE_SPEED:
                return "idle"
        return "moving"

    # -------------------------------------------------------- time split
    def breakdown(self, s):
        """{phase: Counter(category -> seconds)} plus 'all'."""
        out = {lbl: Counter() for _, _, lbl in PHASES}
        out["all"] = Counter()
        for i in range(self.n):
            t = i * self.interval
            c = self.category(s, i)
            out[phase_of(t)][c] += self.interval
            out["all"][c] += self.interval
        return out

    def breakdown_table(self):
        mine = self.breakdown(self.me)
        others = {s: self.breakdown(s) for s in self.slots if s != self.me}
        team = [s for s in others if self.team_of[s] == self.team_of[self.me]]
        rows = []
        for ph in [lbl for _, _, lbl in PHASES] + ["all"]:
            tot = sum(mine[ph].values())
            if not tot:
                continue
            def share(c, sl):
                v = [others[x][ph][c] / max(sum(others[x][ph].values()), 1) for x in sl]
                return 100 * sum(v) / len(v) if v else 0
            rows.append((ph, {c: (100 * mine[ph][c] / tot, share(c, team), share(c, list(others))) for c in CATS}))
        return rows

    # ----------------------------------------------------------- grouping
    def clusters(self, team, i):
        """Groups (lists of slots) of alive players of a team, linked within GROUP_R."""
        pts = [s for s in self.slots if self.team_of[s] == team and self.alive(s, i) and self.pos(s, i)]
        groups, seen = [], set()
        for s in pts:
            if s in seen:
                continue
            g, stack = [], [s]
            seen.add(s)
            while stack:
                a = stack.pop()
                g.append(a)
                for b in pts:
                    if b not in seen and _d(self.pos(a, i), self.pos(b, i)) <= GROUP_R:
                        seen.add(b)
                        stack.append(b)
            groups.append(g)
        return sorted(groups, key=len, reverse=True)

    def grouping(self, step=5):
        my_team = self.team_of[self.me]
        enemy = next(t for t in set(self.team_of.values()) if t != my_team)
        res = {lbl: dict(with_mate=0, alive=0, team_big=[], enemy_big=[]) for _, _, lbl in PHASES}
        windows, cur = [], None
        for i in range(0, self.n, step):
            ph = phase_of(i * self.interval)
            mine_g = self.clusters(my_team, i)
            en_g = self.clusters(enemy, i)
            res[ph]["team_big"].append(len(mine_g[0]) if mine_g else 0)
            res[ph]["enemy_big"].append(len(en_g[0]) if en_g else 0)
            if not self.alive(self.me, i):
                cur = self._close(cur, windows, i)
                continue
            res[ph]["alive"] += 1
            my_group = next((g for g in mine_g if self.me in g), [self.me])
            if len(my_group) > 1:
                res[ph]["with_mate"] += 1
            # alone while the enemy is grouped (4+) somewhere other than on top of you
            big = en_g[0] if en_g else []
            if len(my_group) == 1 and len(big) >= 4 and i * self.interval >= 600:
                c = self._centroid(big, i)
                if _d(c, self.pos(self.me, i)) > 4000:
                    if cur is None:
                        cur = dict(start=i, end=i, enemy=len(big), where=c, dists=[])
                    cur["end"] = i
                    cur["enemy"] = max(cur["enemy"], len(big))
                    cur["where"] = c
                    near_team = [s for s in self.slots if self.team_of[s] == my_team and s != self.me
                                 and self.alive(s, i) and _d(self.pos(s, i), c) < 4000]
                    cur["dists"].append((_d(c, self.pos(self.me, i)), len(near_team),
                                         self.category(self.me, i)))
                    continue
            cur = self._close(cur, windows, i)
        self._close(cur, windows, self.n)
        return res, [w for w in windows if (w["end"] - w["start"]) * self.interval >= 15]

    def _close(self, cur, windows, i):
        if cur is not None:
            windows.append(cur)
        return None

    def _centroid(self, slots, i):
        ps = [self.pos(s, i) for s in slots]
        return (sum(p[0] for p in ps) / len(ps), sum(p[1] for p in ps) / len(ps))

    # ---------------------------------------------------------- objectives
    def objective_presence(self):
        """For each objective that fell: approximate where (centroid of attacking heroes
        hitting NPCs/objectives in the last seconds), and who was there."""
        out = []
        my_team = self.team_of[self.me]
        for o in sorted(self.ev.objectives, key=lambda o: o["destroyed_time_s"]):
            t = o["destroyed_time_s"]
            i = min(int(t / self.interval), self.n - 1)
            owner = self.ev.tk(o.get("team"))
            attackers = [s for s in self.slots if self.team_of[s] != owner]
            hitting = []
            for k in range(max(i - 4, 0), i + 1):
                for s in attackers:
                    tr = self.track[s]
                    if self.alive(s, k) and k < len(tr["combat"]) and tr["combat"][k] == 2:
                        hitting.append(self.pos(s, k))
            name = self.ev.obj_name(o)
            if not hitting:
                out.append(dict(t=t, name=name, ours=owner == my_team, where=None, me=None,
                                allies=None, enemies=None, note="no heroes hitting it (troopers/creeps)"))
                continue
            c = (sum(p[0] for p in hitting) / len(hitting), sum(p[1] for p in hitting) / len(hitting))
            mep = self.pos(self.me, i)
            me_alive = self.alive(self.me, i)
            allies = sum(1 for s in self.slots if self.team_of[s] == my_team and s != self.me
                         and self.alive(s, i) and _d(self.pos(s, i), c) < 3500)
            enemies = sum(1 for s in self.slots if self.team_of[s] != my_team
                          and self.alive(s, i) and _d(self.pos(s, i), c) < 3500)
            out.append(dict(t=t, name=name, ours=owner == my_team, where=self.ev.where(c),
                            me=(_d(mep, c) if (mep and me_alive) else None), me_dead=not me_alive,
                            me_doing=self.category(self.me, i), allies=allies, enemies=enemies, note=""))
        return out

    # -------------------------------------------------------------- laning
    def lane_roams(self):
        """When each lane opponent left the lane (incl. base trips) during 1:30-10:00."""
        ev = self.ev
        lane = ev.me.get("assigned_lane")
        opps = [p["player_slot"] for p in ev.P
                if lane is not None and p.get("assigned_lane") == lane and ev.team_of[p["player_slot"]] != ev.team]
        res = []
        a, b = int(90 / self.interval), min(int(600 / self.interval), self.n)
        for s in opps:
            seg = [self.pos(s, i) for i in range(a, min(int(240 / self.interval), self.n)) if self.alive(s, i)]
            if not seg:
                continue
            xs, ys = sorted(p[0] for p in seg), sorted(p[1] for p in seg)
            home = (xs[len(xs) // 2], ys[len(ys) // 2])
            cur = None
            for i in range(a, b):
                away = (not self.alive(s, i)) or _d(self.pos(s, i), home) > 4500
                if away and cur is None:
                    cur = [i, i, not self.alive(s, i), self.in_own_base(s, i)]
                elif away:
                    cur[1] = i
                    cur[2] = cur[2] or not self.alive(s, i)
                    cur[3] = cur[3] or self.in_own_base(s, i)
                elif cur is not None:
                    if (cur[1] - cur[0]) * self.interval >= 15:
                        res.append(self._roam(s, cur, home))
                    cur = None
            if cur is not None and (cur[1] - cur[0]) * self.interval >= 15:
                res.append(self._roam(s, cur, home))
        return sorted(res, key=lambda r: r["start"])

    def _roam(self, s, cur, home):
        i0, i1, died, base = cur
        why = "dead" if died else "went to base" if base else "left lane"
        my = Counter(self.category(self.me, i) for i in range(i0, i1 + 1))
        tot = sum(my.values()) or 1
        near_lane = sum(1 for i in range(i0, i1 + 1)
                        if self.alive(self.me, i) and _d(self.pos(self.me, i), home) < 4500) / tot
        return dict(hero=self.ev.hero(s), start=i0 * self.interval, end=i1 * self.interval, why=why,
                    me_lane_pct=100 * my["lane & objectives"] / tot, me_near_lane_pct=100 * near_lane,
                    me_top=my.most_common(1)[0][0])

    # -------------------------------------------------------------- report
    def time_md(self):
        L = ["\n### Time breakdown (you / team / lobby, % of time)",
             "From per-second health and combat state for all 12 players. 'team' = your 5 teammates' average, "
             "'lobby' = the other 11 players."]
        rows = self.breakdown_table()
        L.append("| phase | " + " | ".join(CATS) + " |")
        L.append("|" + "---|" * (len(CATS) + 1))
        for ph, d in rows:
            L.append(f"| {ph} | " + " | ".join(f"{d[c][0]:.0f} / {d[c][1]:.0f} / {d[c][2]:.0f}" for c in CATS) + " |")
        L.append("fighting heroes = in combat with enemy heroes; lane & objectives = hitting troopers/guardians/"
                 "walkers/base; jungle = neutral camps; moving = out of combat and moving (walking, ziplines, rotating); "
                 "idle = out of combat and nearly stationary outside base.")
        return "\n".join(L)

    def grouping_md(self):
        mm = dr.mmss
        res, windows = self.grouping()
        L = ["\n### Grouping"]
        L.append("| phase | you with a teammate (within 3,000) | your team's biggest group (avg) | enemy's biggest group (avg) |")
        L.append("|---|---|---|---|")
        for _, _, ph in PHASES:
            r = res[ph]
            if not r["team_big"] or r["alive"] == 0 and not any(r["team_big"]):
                continue
            avg = lambda v: sum(v) / len(v) if v else 0
            L.append(f"| {ph} | {100 * r['with_mate'] / max(r['alive'], 1):.0f}% of time alive | "
                     f"{avg(r['team_big']):.1f} | {avg(r['enemy_big']):.1f} |")

        L.append("\n### Alone while the enemy was grouped (after 10:00)")
        L.append("Stretches of 15s+ where you had no teammate within 3,000 units and 4+ enemies were grouped "
                 "more than 4,000 units away from you.")
        if not windows:
            L.append("- none")
        my_team = self.ev.team
        for w in windows:
            a, b = w["start"] * self.interval, w["end"] * self.interval
            ally_d, enemy_d, lost, won, boss = self.ev.window(a, b + 20)
            doing = Counter(x[2] for x in w["dists"]).most_common(2)
            mates = max(x[1] for x in w["dists"])
            dist = sum(x[0] for x in w["dists"]) / len(w["dists"])
            s = (f"- **{mm(a)}–{mm(b)}** ({b - a:.0f}s): {w['enemy']} enemies grouped at {self.ev.where(w['where'])}, "
                 f"~{dist:,.0f} units from you; up to {mates} of your teammates there. You were mostly "
                 f"{' / '.join(f'{c}' for c, _ in doing)}.")
            out = []
            if enemy_d or ally_d:
                out.append(f"kills {len(enemy_d)} - deaths {len(ally_d)} for your team")
            if won:
                out.append("took " + ", ".join(self.ev.obj_name(o) for o in won))
            if lost:
                out.append("**lost " + ", ".join(self.ev.obj_name(o) for o in lost) + "**")
            if out:
                s += " Meanwhile (+20s): " + "; ".join(out) + "."
            L.append(s)
        return "\n".join(L)

    def objectives_md(self):
        mm = dr.mmss
        L = ["\n### Where you were when each objective fell"]
        L.append("Location is approximate (where the attacking heroes were hitting it).")
        L.append("| time | objective | side | you | allies / enemies within 3,500 |")
        L.append("|---|---|---|---|---|")
        for o in self.objective_presence():
            side = "we lost it" if o["ours"] else "we took it"
            if o["where"] is None:
                L.append(f"| {mm(o['t'])} | {o['name']} | {side} | - ({o['note']}) | - |")
                continue
            you = ("dead" if o["me_dead"] else
                   "there" if o["me"] < 3500 else f"{o['me']:,.0f} away ({o['me_doing']})")
            L.append(f"| {mm(o['t'])} | {o['name']} | {side} | {you} | {o['allies']} / {o['enemies']} |")
        return "\n".join(L)

    def lane_md(self):
        mm = dr.mmss
        roams = self.lane_roams()
        L = ["\n### Lane opponents leaving lane (1:30–10:00)"]
        if not roams:
            L.append("- none detected")
        for r in roams:
            L.append(f"- {mm(r['start'])}–{mm(r['end'])}: **{r['hero']}** {r['why']} "
                     f"({r['end'] - r['start']:.0f}s). You meanwhile: {r['me_near_lane_pct']:.0f}% of the time in your lane, "
                     f"{r['me_lane_pct']:.0f}% hitting troopers/objectives, mostly {r['me_top']}.")
        return "\n".join(L)
