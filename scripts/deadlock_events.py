"""
deadlock_events.py - death / kill / teamfight analysis for one player in one match.

Used by deadlock_review.py (and deadlock_compare.py). Everything works from the
API's match metadata: death_details (time, position, killer), match_paths
(sampled positions of all 12 players), objectives and mid_boss.

Death categories (heuristics - the player's intent is the final word):
  trade         you or a teammate killed an enemy near you within ~10s of your death
  pull          you were alone and drew 2+ enemies away from where your team was,
                and your team didn't lose objectives while you were dead
  teamfight     died in a fight with 2+ allies close by
  isolated      no ally near, outnumbered, no trade - the classic bad death
  even/other    everything else (e.g. 1v1 lost)
"""
import math

import deadlock_review as dr

NEAR = 2500        # "nearby" radius (world units)
TRADE_WINDOW = 10  # seconds either side of a death that count as a trade
PRESSURE_RADIUS = 3500


def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


class MatchEvents:
    def __init__(self, meta, account_id, heroes, radius=NEAR):
        mi = meta.get("match_info", meta)
        self.mi = mi
        self.radius = radius
        self.P = mi["players"]
        self.me = next(p for p in self.P if p.get("account_id") == account_id)
        self.tk = dr.team_key
        self.team = self.tk(self.me["team"])
        self.slot = self.me["player_slot"]
        self.by_slot = {p["player_slot"]: p for p in self.P}
        self.team_of = {p["player_slot"]: self.tk(p["team"]) for p in self.P}
        self.hero = lambda s: dr.name_of(heroes, self.by_slot[s].get("hero_id"), "hero#") if s in self.by_slot else "?"
        self.paths = dr.Paths(mi.get("match_paths"))
        self.dur = mi.get("duration_s", 0)
        self.deaths = []  # every hero death in the match
        for p in self.P:
            for d in p.get("death_details", []):
                pos = d.get("death_pos") or {}
                xy = (pos.get("x"), pos.get("y"))
                if xy[0] is None and self.paths.ok:
                    q = self.paths.pos_at(p["player_slot"], d.get("game_time_s", 0))
                    xy = (q[1], q[2]) if q else (0, 0)
                self.deaths.append(dict(t=d.get("game_time_s", 0), victim=p["player_slot"],
                                        killer=d.get("killer_player_slot"), xy=xy,
                                        timer=d.get("death_duration_s") or 0,
                                        ttk=d.get("time_to_kill_s"), raw=d))
        self.deaths.sort(key=lambda d: d["t"])
        self.objectives = [o for o in mi.get("objectives") or [] if o.get("destroyed_time_s")]
        self.zoner = self._zoner()

    # ---------------------------------------------------------------- utils
    def _zoner(self):
        if not self.paths.ok:
            return None
        def spawn(team):
            pts = [self.paths.series(p["player_slot"])[0] for p in self.P
                   if self.tk(p["team"]) == team and self.paths.series(p["player_slot"])]
            return (sum(p[1] for p in pts) / len(pts), sum(p[2] for p in pts) / len(pts)) if pts else None
        a = spawn(self.team)
        b = spawn(next((self.tk(p["team"]) for p in self.P if self.tk(p["team"]) != self.team), None))
        return dr.Zoner(a, b) if a and b and a != b else None

    def where(self, xy):
        return self.zoner.label(*xy) if self.zoner and xy[0] is not None else "?"

    def pos(self, slot, t):
        if not self.paths.ok:
            return None
        q = self.paths.pos_at(slot, t)
        return (q[1], q[2], q[3]) if q else None

    def around(self, xy, t, radius=None, exclude=()):
        """(allies_near, enemies_near) as lists of slots, relative to the player's team."""
        radius = radius or self.radius
        a, e = [], []
        for p in self.P:
            s = p["player_slot"]
            if s in exclude:
                continue
            q = self.pos(s, t)
            if q and q[2] and _dist(q, xy) <= radius:
                (a if self.team_of[s] == self.team else e).append(s)
        return a, e

    def nearest(self, xy, t, team_mine=True, exclude=()):
        best = None
        for p in self.P:
            s = p["player_slot"]
            if s in exclude or (self.team_of[s] == self.team) != team_mine:
                continue
            q = self.pos(s, t)
            if q and q[2]:
                d = _dist(q, xy)
                if best is None or d < best[1]:
                    best = (s, d)
        return best

    def souls_rank(self, t):
        if not dr.snapshot_at(self.me.get("stats"), t / 60):
            return None, None  # before the first stats snapshot
        nw = {p["player_slot"]: (dr.snapshot_at(p.get("stats"), t / 60) or {}).get("net_worth", 0) for p in self.P}
        mine = nw[self.slot]
        return 1 + sum(1 for v in nw.values() if v > mine), mine

    def window(self, a, b):
        """What happened between a and b: kills/deaths per side, objectives."""
        ally_d = [d for d in self.deaths if a < d["t"] <= b and self.team_of[d["victim"]] == self.team and d["victim"] != self.slot]
        enemy_d = [d for d in self.deaths if a < d["t"] <= b and self.team_of[d["victim"]] != self.team]
        obj_lost = [o for o in self.objectives if a < o["destroyed_time_s"] <= b and self.tk(o.get("team")) == self.team]
        obj_won = [o for o in self.objectives if a < o["destroyed_time_s"] <= b and self.tk(o.get("team")) != self.team]
        boss = [m for m in self.mi.get("mid_boss") or [] if a < (m.get("destroyed_time_s") or -1) <= b]
        return ally_d, enemy_d, obj_lost, obj_won, boss

    @staticmethod
    def obj_name(o):
        return dr.OBJECTIVES.get(o.get("team_objective_id"), str(o.get("team_objective_id")))

    # ------------------------------------------------------------- teamfights
    def teamfights(self):
        """Clusters of 3+ hero deaths close in time and space."""
        clusters, cur = [], []
        for d in self.deaths:
            if cur and (d["t"] - cur[-1]["t"] > 15 or _dist(d["xy"], cur[0]["xy"]) > 5000):
                clusters.append(cur)
                cur = []
            cur.append(d)
        if cur:
            clusters.append(cur)
        fights = []
        for c in clusters:
            if len(c) < 3:
                continue
            cx = sum(d["xy"][0] for d in c) / len(c)
            cy = sum(d["xy"][1] for d in c) / len(c)
            t0, t1 = c[0]["t"], c[-1]["t"]
            q = self.pos(self.slot, max(t0 - 3, 0))
            mine_d = _dist(q, (cx, cy)) if q and q[2] else None
            ally_ds = []
            for p in self.P:
                s = p["player_slot"]
                if s == self.slot or self.team_of[s] != self.team:
                    continue
                r = self.pos(s, max(t0 - 3, 0))
                if r and r[2]:
                    dd = _dist(r, (cx, cy))
                    if dd < 5000:
                        ally_ds.append(dd)
            died = [d for d in c if d["victim"] == self.slot]
            kills = [d for d in c if d["killer"] == self.slot and self.team_of[d["victim"]] != self.team]
            in_fight = (mine_d is not None and mine_d < PRESSURE_RADIUS) or died or kills
            was_dead = any(x["victim"] == self.slot and x["t"] <= t0 - 3 < x["t"] + x["timer"] for x in self.deaths)
            ally_dead = [d for d in c if self.team_of[d["victim"]] == self.team]
            enemy_dead = [d for d in c if self.team_of[d["victim"]] != self.team]
            _, _, lost, won, boss = self.window(t1, t1 + 60)
            ally_ds.sort()
            fights.append(dict(
                t0=t0, t1=t1, where=self.where((cx, cy)), in_fight=bool(in_fight),
                ally_dead=len(ally_dead), enemy_dead=len(enemy_dead),
                result="won" if len(enemy_dead) > len(ally_dead) else "lost" if len(ally_dead) > len(enemy_dead) else "even",
                you_died=bool(died), was_dead=was_dead, you_first=bool(died) and ally_dead and ally_dead[0]["victim"] == self.slot,
                died_at=(died[0]["t"] - t0) / max(t1 - t0, 1) if died else None,
                kills=len(kills),
                behind=(mine_d - ally_ds[len(ally_ds) // 2]) if (mine_d is not None and ally_ds) else None,
                followup_won=[self.obj_name(o) for o in won], followup_lost=[self.obj_name(o) for o in lost],
                boss=boss))
        return fights

    # ------------------------------------------------------------------ deaths
    def my_deaths(self):
        out = []
        for d in [x for x in self.deaths if x["victim"] == self.slot]:
            t, xy = d["t"], d["xy"]
            allies, enemies = self.around(xy, t, exclude=(self.slot,))
            na = self.nearest(xy, t, team_mine=True, exclude=(self.slot,))
            # trades: enemies killed near you within the window (by anyone on your team)
            trades = [x for x in self.deaths
                      if self.team_of[x["victim"]] != self.team and abs(x["t"] - t) <= TRADE_WINDOW
                      and _dist(x["xy"], xy) <= PRESSURE_RADIUS]
            my_trades = [x for x in trades if x["killer"] == self.slot]
            # who was pulled: enemies near you 15s before death that were far from you 45s before
            pulled = []
            for s in enemies:
                then = self.pos(s, max(t - 45, 0))
                if then and _dist(then, xy) > 6000:
                    pulled.append(s)
            # team situation while you were dead
            ally_d, enemy_d, lost, won, boss = self.window(t, t + d["timer"] + 10)
            rank, souls = self.souls_rank(t)
            team_far = na is None or na[1] > 5000
            # local fight balance: hero deaths within +-12s and PRESSURE_RADIUS of your death
            local = [x for x in self.deaths if abs(x["t"] - t) <= 12 and _dist(x["xy"], xy) <= PRESSURE_RADIUS]
            local_enemy = sum(self.team_of[x["victim"]] != self.team for x in local)
            local_ally = sum(self.team_of[x["victim"]] == self.team for x in local)  # includes you
            first = bool(local) and next((x for x in local if self.team_of[x["victim"]] == self.team), None) is d
            tags = []
            if t < 600:
                tags.append("lane")
            if local_enemy >= local_ally and local_enemy:
                tags.append("favorable trade" if local_enemy > local_ally else "even trade")
            elif local_ally >= 2 and local_ally > local_enemy:
                tags.append("lost fight")
            if pulled and not allies and team_far and not lost:
                tags.append("pull")
            if not allies and len(enemies) >= 2 and not local_enemy:
                tags.append("isolated")
            if first and local_ally >= 2:
                tags.append("first to die")
            if lost:
                tags.append("COSTLY: objective lost while dead")
            if not tags:
                tags.append("1v1 lost" if len(enemies) <= 1 else
                            "teamfight death" if len(allies) >= 2 else "outnumbered")
            cat = tags[0]
            verdict = ("bad" if ("COSTLY: objective lost while dead" in tags or "isolated" in tags
                                 or ("lost fight" in tags and "first to die" in tags))
                       else "ok" if any(x in tags for x in ("favorable trade", "even trade", "pull")) else "check")
            out.append(dict(
                t=t, where=self.where(xy), killer=self.hero(d["killer"]) if d["killer"] in self.by_slot else "?",
                ttk=d["ttk"], timer=d["timer"], allies=[self.hero(s) for s in allies],
                enemies=[self.hero(s) for s in enemies], nearest_ally=(self.hero(na[0]), na[1]) if na else None,
                trades=[(self.hero(x["victim"]), x["t"] - t, x["killer"] == self.slot) for x in trades],
                my_trade=bool(my_trades), pulled=[self.hero(s) for s in pulled],
                while_dead=dict(ally_deaths=len(ally_d), enemy_deaths=len(enemy_d),
                                lost=[self.obj_name(o) for o in lost], won=[self.obj_name(o) for o in won],
                                boss=len(boss)),
                souls_rank=rank, souls=souls, category=cat, tags=tags, verdict=verdict,
                local=(local_enemy, local_ally),
                killer_above=self._killer_above(d["raw"])))
        return out

    @staticmethod
    def _killer_above(raw):
        kp, dp = raw.get("killer_pos") or {}, raw.get("death_pos") or {}
        if kp.get("z") is not None and dp.get("z") is not None and kp["z"] - dp["z"] > 400:
            return round(kp["z"] - dp["z"])
        return None

    # ------------------------------------------------------------------- kills
    def my_kills(self):
        out = []
        my_death_times = [x["t"] for x in self.deaths if x["victim"] == self.slot]
        for d in [x for x in self.deaths if x["killer"] == self.slot and self.team_of[x["victim"]] != self.team]:
            t, xy = d["t"], d["xy"]
            allies, enemies = self.around(xy, t, exclude=(self.slot, d["victim"]))  # around the victim
            q = self.pos(self.slot, t)
            vic = self.by_slot[d["victim"]]
            vs = (dr.snapshot_at(vic.get("stats"), t / 60) or {}).get("net_worth", 0)
            ms = (dr.snapshot_at(self.me.get("stats"), t / 60) or {}).get("net_worth", 0)
            _, _, lost, won, boss = self.window(t, t + 60)
            posthumous = any(0 < t - mt <= 12 for mt in my_death_times)
            kind = ("pick" if not enemies else "fight" if len(enemies) >= 2 or len(allies) >= 2 else "skirmish")
            out.append(dict(t=t, victim=self.hero(d["victim"]), where=self.where(xy), kind=kind,
                            victim_souls=vs, my_souls=ms, victim_timer=d["timer"],
                            enemies_near_victim=len(enemies), allies_near=len(allies),
                            posthumous=posthumous, followup_won=[self.obj_name(o) for o in won],
                            followup_lost=[self.obj_name(o) for o in lost], boss=len(boss)))
        return out

    # ----------------------------------------------------------------- report
    def markdown(self):
        L = []
        D, K, F = self.my_deaths(), self.my_kills(), self.teamfights()
        mm = dr.mmss
        cats = {}
        for d in D:
            cats[d["verdict"]] = cats.get(d["verdict"], 0) + 1
        dead_s = sum(d["timer"] for d in D)
        L.append("\n## Deaths (classified)")
        L.append(f"{len(D)} deaths, {dead_s // 60}m{dead_s % 60:02d}s total time dead. Rough verdicts: " +
                 ", ".join(f"{k} {v}" for k, v in sorted(cats.items(), key=lambda kv: -kv[1])) +
                 ". Tags are heuristics from positions and nearby kills (trade = enemies died near you within ~12s; "
                 "pull = you drew enemies from elsewhere while your team was far and nothing was lost). "
                 "The player's intent overrides them - ask before calling a death a mistake.")
        for i, d in enumerate(D, 1):
            s = (f"{i}. **{mm(d['t'])}** [{d['verdict'].upper()}: {', '.join(d['tags'])}] at {d['where']}, "
                 f"killed by {d['killer']}")
            if d["ttk"]:
                s += f" (took {d['ttk']:.0f}s)"
            if d["killer_above"]:
                s += f", killer ~{d['killer_above']} units above you"
            s += f". Near you: {len(d['enemies'])} enemies ({', '.join(d['enemies']) or '-'}) vs {len(d['allies'])} allies"
            if d["allies"]:
                s += f" ({', '.join(d['allies'])})"
            elif d["nearest_ally"]:
                s += f"; nearest ally {d['nearest_ally'][0]} ~{d['nearest_ally'][1]:,.0f} units"
            s += f". Local kills (+-12s): enemies {d['local'][0]}, your team {d['local'][1]} incl. you"
            if d["trades"]:
                s += ". Traded for: " + ", ".join(
                    f"{v} ({'+' if dt >= 0 else ''}{dt}s{', your kill' if mine else ''})" for v, dt, mine in d["trades"])
            if d["pulled"]:
                s += f". Drew in from elsewhere: {', '.join(d['pulled'])}"
            w = d["while_dead"]
            s += (f". Dead {d['timer']}s; meanwhile team {w['enemy_deaths']} kills / {w['ally_deaths']} deaths")
            if w["won"]:
                s += f", took {', '.join(w['won'])}"
            if w["lost"]:
                s += f", **lost {', '.join(w['lost'])}**"
            if w["boss"]:
                s += ", Mid Boss claimed (see Mid Boss section)"
            if d["souls_rank"]:
                s += f". You were #{d['souls_rank']}/12 in souls ({d['souls']:,})."
            else:
                s += "."
            L.append(s)

        L.append("\n## Kills")
        if not K:
            L.append("(none)")
        kinds = {}
        for k in K:
            kinds[k["kind"]] = kinds.get(k["kind"], 0) + 1
        if K:
            L.append(f"{len(K)} kills: " + ", ".join(f"{k} {v}" for k, v in kinds.items()) +
                     " (pick = victim had no teammate near; fight = 2+ players near on a side).")
        for k in K:
            s = f"- **{mm(k['t'])}** {k['victim']} [{k['kind']}] at {k['where']}; "
            if k["my_souls"]:
                s += f"their souls {k['victim_souls']:,} vs yours {k['my_souls']:,}; "
            s += f"they were dead {k['victim_timer']}s"
            if k["posthumous"]:
                s += "; landed after your death (DoT/bleed)"
            if k["followup_won"]:
                s += f"; team took {', '.join(k['followup_won'])} within 60s"
            if k["followup_lost"]:
                s += f"; but lost {', '.join(k['followup_lost'])} within 60s"
            if k["boss"]:
                s += "; Mid Boss within 60s"
            L.append(s)

        L.append("\n## Teamfights (3+ deaths within ~15s)")
        mine = [f for f in F if f["in_fight"]]
        if F:
            L.append(f"{len(F)} teamfights; you were in {len(mine)}: won {sum(f['result'] == 'won' for f in mine)}, "
                     f"lost {sum(f['result'] == 'lost' for f in mine)}. You died in {sum(f['you_died'] for f in mine)}, "
                     f"first on your team in {sum(bool(f['you_first']) for f in mine)}, "
                     f"{sum(f['kills'] for f in mine)} kills. Not in: {len(F) - len(mine)} "
                     f"({sum(f['was_dead'] for f in F if not f['in_fight'])} while dead) "
                     f"(won {sum(f['result'] == 'won' for f in F if not f['in_fight'])}, "
                     f"lost {sum(f['result'] == 'lost' for f in F if not f['in_fight'])}).")
        L.append("| time | where | you in it | result (enemy-ally deaths) | you | your position at start | next 60s |")
        L.append("|---|---|---|---|---|---|---|")
        for f in F:
            you = []
            if f["you_died"]:
                you.append("died first on team" if f["you_first"] else f"died ({f['died_at']:.0%} through)")
            if f["kills"]:
                you.append(f"{f['kills']} kill{'s' if f['kills'] > 1 else ''}")
            pos = "-" if f["behind"] is None else (f"{abs(f['behind']):,.0f} behind team" if f["behind"] > 0 else f"{abs(f['behind']):,.0f} ahead of team")
            nxt = ", ".join([f"+{x}" for x in f["followup_won"]] + [f"-{x}" for x in f["followup_lost"]]) or "-"
            L.append(f"| {mm(f['t0'])} | {f['where']} | {'yes' if f['in_fight'] else ('dead' if f['was_dead'] else 'no')} | {f['result']} "
                     f"({f['enemy_dead']}-{f['ally_dead']}) | {', '.join(you) or '-'} | {pos} | {nxt} |")

        # Mid boss
        mb = self.mi.get("mid_boss") or []
        if mb:
            L.append("\n## Mid Boss")
            for m in mb:
                claimed = self.tk(m.get("team_claimed"))
                L.append(f"- {mm(m.get('destroyed_time_s'))}: {'your team' if claimed == self.team else 'enemy'} claimed it")

        # Matchup ledger
        L.append("\n## Head-to-head")
        killed_by, killed = {}, {}
        for d in D:
            killed_by[d["killer"]] = killed_by.get(d["killer"], 0) + 1
        for k in K:
            killed[k["victim"]] = killed.get(k["victim"], 0) + 1
        names = sorted(set(killed_by) | set(killed), key=lambda n: -(killed_by.get(n, 0) + killed.get(n, 0)))
        L.append(", ".join(f"{n}: you killed {killed.get(n, 0)}, killed you {killed_by.get(n, 0)}" for n in names) or "-")
        return "\n".join(L), D, K, F

    # ------------------------------------------------------------ sections
    def sections(self):
        """The markdown split into {'deaths', 'kills', 'teamfights', 'mid boss', 'head-to-head'},
        each starting with a level-3 heading so it can sit inside a larger report section."""
        text = self.markdown()[0]
        out = {}
        for chunk in text.split("\n## ")[1:]:
            title, _, body = chunk.partition("\n")
            key = title.lower()
            for k in ("deaths", "kills", "teamfights", "mid boss", "head-to-head"):
                if key.startswith(k):
                    out[k] = f"\n### {title}\n{body}"
        return out
