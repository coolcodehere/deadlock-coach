---
name: deadlock-coach
description: Review a player's Deadlock matches from match data (statlocker.gg links, match IDs, or an account ID) and give data-backed coaching - deaths, positioning, farm, damage output, builds, and comparison against players of a target rank on the same hero.
---

# Deadlock match coach

Use this when someone wants feedback on their Deadlock play from match data: they paste a
statlocker.gg / tracker link, a match ID, or their account ID, or ask "what am I doing wrong",
"what's a good damage/min at my rank", "why can't I do anything late game", etc.

The three scripts in `scripts/` pull data from the free community Deadlock API
(https://api.deadlock-api.com) and turn it into compact Markdown you can reason over.
Keep all scripts in the same folder: they import `deadlock_review.py`, `deadlock_events.py`
and `deadlock_macro.py`.

## Setup

1. `pip install requests matplotlib` (add `--break-system-packages` if pip refuses).
2. Check the network: `curl -s -o /dev/null -w "%{http_code}" https://api.deadlock-api.com/v1/assets/heroes`
   should print 200. If it's blocked (403 from a proxy, "not on the allow list", connection refused):
   - In Claude's sandbox, ask the user to add `api.deadlock-api.com` (and optionally
     `assets.deadlock-api.com`) to the allowed domains in claude.ai **Settings → Capabilities**
     (an admin does this on Team/Enterprise plans), then retry.
   - Or have the user run the scripts on their own computer and upload the `.md` / `.png` outputs
     or the `*_meta.json` files (the scripts accept `--file meta.json` and re-runs read the cache).
   - Don't try to route around a blocked network another way.

## Identifiers

- Account ID = Steam32 ID, the number in the profile URL:
  `statlocker.gg/profile/<ACCOUNT_ID>/matches/<MATCH_ID>`.
- Rank "badge" = tier × 10 + subrank. Tiers: 1 Initiate, 2 Seeker, 3 Alchemist, 4 Arcanist,
  5 Ritualist, 6 Emissary, 7 Archon, 8 Oracle, 9 Phantom, 10 Ascendant, 11 Eternus.
  Eternus 6 = 116, Emissary 6 = 66. **Ask the player their rank** — don't infer it from the
  match data (the per-player rank fields aren't reliable for this), and confirm the tier name
  (people say "E6" for both Emissary and Eternus).

## Scripts

| Script | Use for | Output |
|---|---|---|
| `deadlock_review.py MATCH_OR_STATLOCKER_URL [ACCOUNT_ID] [--badge 115-116]` | One match in depth, split into sections (see below); `--badge` adds percentiles vs the same hero at that rank | `<match>_review.md`, `<match>_map.png`, `<match>_fights.png` |
| `deadlock_compare.py ACCOUNT_ID ID_OR_URL ...` | Patterns across several games | `compare_<account>.md` (+ a review per game) |
| `deadlock_benchmark.py ACCOUNT_ID --badge 115-116 [--hero Shiv]` | "What's good at my rank?" / player vs same-hero players at a rank | `benchmark_<account>_<hero>.md` |
| `deadlock_events.py` | (module, no CLI) deaths / kills / teamfights analysis used by review and compare | sections in the reports |
| `deadlock_macro.py` | (module, no CLI) time breakdown, grouping, alone-while-enemy-grouped, objective presence, lane opponents leaving lane | sections in the review |

Notes:
- A statlocker URL contains both IDs, so `deadlock_review.py <url>` is enough.
- Brand-new matches can 404 for a few minutes; the scripts ask the API to import them and retry.
- `deadlock_benchmark.py` with no `--match-ids` uses the player's most recent games on that hero.
  High-rank lobbies are rare: if it warns about few games, widen `--badge` (e.g. 114-116) or `--days`.
- `--dump-keys` on `deadlock_review.py` prints the raw JSON layout if the API schema seems to have changed.
- Look at both PNGs yourself (Read them):
  - `_map.png`: the player's path colored by time, red X = deaths (numbered), green stars = kills.
  - `_fights.png`: one panel per key moment (teamfights, deaths outside fights, stretches where the
    player was alone while the enemy grouped), showing all 12 heroes' positions just before it
    (blue = team, red = enemies, gold star = player). If there are more than 15, the most important
    are kept. Use these to check positioning claims before making them.

## Single-match report layout (`<match>_review.md`)

0. **Summary** - key numbers with rank on team (of 6) and in the lobby (of 12), death verdicts,
   teamfights; with `--badge`, percentiles vs the same hero at that rank.
1. **Laning (0-10 min)** - souls of you, lane partner and both lane opponents per snapshot, CS,
   damage dealt/taken, lane kills/deaths, and when each lane opponent left lane (dead / base / roam)
   with what the player did meanwhile.
2. **Economy & farm** - souls/min per phase (0-10, 10-20, 20-30, 30+) vs lane opponents, team and
   enemy team; lane-creep vs jungle income; snapshot table with soul sources.
3. **Fighting** - hero damage per phase vs team, deaths (classified), kills, teamfights, head-to-head.
4. **Macro & map awareness** - time breakdown per phase (fighting heroes / lane & objectives /
   jungle / moving / idle / in base / dead) for the player vs team vs lobby; grouping (time with a
   teammate, size of each team's biggest group); stretches alone while 4+ enemies were grouped
   elsewhere, with what happened meanwhile.
5. **Objectives** - objective damage, where the player was when each objective fell (approximate
   location from who was hitting it), Mid Boss.
6. **Build** - items with color and cost, souls by color, ability order.
7. **Movement timeline** - dominant zone per 30s.

Where the macro data comes from: the API's per-second paths include position, `health` (% - 0 means
dead), `combat_type` (0 out of combat, 1 fighting heroes, 2 enemy NPCs = troopers/objectives,
3 neutrals = jungle) and `move_type` (6 = zipline). These are Valve's own flags, so the time
breakdown is reliable; "idle" (out of combat, <60 units/s, outside base) and objective locations are
heuristics.

## What the event sections contain

- **Deaths (classified):** each death gets a rough verdict (OK / CHECK / BAD) and tags:
  `lane`, `favorable trade` / `even trade` (enemies died within ~12s and 3,500 units),
  `lost fight`, `pull` (enemies drawn from elsewhere while your team was far and nothing was lost),
  `isolated` (no ally near, 2+ enemies, nothing traded), `first to die`, and
  `COSTLY: objective lost while dead`. Each line also has who was nearby, the nearest ally,
  what the team did during the death timer, killer height advantage, and souls rank.
- **Kills:** each kill typed as pick / skirmish / fight, souls of victim vs player, the victim's
  death timer, kills that landed after the player died (bleed/DoT), and objectives taken in the next 60s.
- **Teamfights:** every cluster of 3+ deaths within ~15s: in it / not / dead, result, whether the player
  died first, kills, position vs team at the start (ahead/behind), objectives in the next 60s.
- **Mid Boss** claims and a **head-to-head** ledger (kills on / deaths to each enemy).
- `deadlock_compare.py` adds a per-game table of these counts (verdicts, trades, pulls, isolated,
  first to die, costly, time dead, picks, teamfights joined/won, fights missed while alive).

## Recommended workflow

1. One match link → run `deadlock_review.py`, read the `.md` and the map, give a review.
2. Offer to look at more games: one game is a weak sample. 5–10 games through
   `deadlock_compare.py` shows what actually repeats.
3. For "am I good / what should I aim for" → `deadlock_benchmark.py` against their rank
   (and optionally a rank or two higher). Give percentiles, not vibes.
4. Lead with the 1–3 highest-impact findings, each tied to specific numbers and timestamps,
   and one concrete habit to try next game.

## Reading the data correctly (lessons learned — follow these)

- **Ask about intent before calling a death a mistake.** A death that traded for a kill, or that pulled
  2+ enemies off a base while the team respawned, can be the right play. The verdicts are heuristics:
  treat CHECK as "ask the player", and accept their explanation when the data is consistent with it.
- **Separate what the data shows from what you're inferring.** Stats show what happened, not why.
  Say "this points to..." for inferences and let the player correct you; they know the game.
- **Don't compare raw Spirit Power / Weapon Power across heroes.** Each hero scales differently,
  and the in-game spirit investment bonus caps at a hero-specific value. Compare only against the
  same hero (that's what the benchmark script is for).
- **Item colors:** orange = Weapon, green = Vitality, purple = Spirit. Item names, colors and
  costs come from `/v1/assets/items` — use them rather than guessing from icons. If names fail to
  load, the report says so; don't present guesses as fact.
- **Don't blame the build without evidence.** Check the benchmark's "souls by item color" and
  common items first. In practice, low damage was more often about time spent away from fights
  than about items.
- **For macro questions,** start with section 4: high "moving"/"idle" with low "lane & objectives" +
  "jungle" in 10-20 means slow farming; "alone while the enemy was grouped" with objectives lost
  meanwhile is the clearest macro mistake; check the matching panel in `_fights.png`.
- **Most useful signals so far:**
  - hero damage per 1k souls (converts farm into fight impact; fairer than damage/min alone)
  - phase damage/min (0–20, 20–35, 35+) vs same-hero benchmark
  - % of time 3000+ units from the nearest ally after 20 min, and median ally distance
  - deaths after 20 min, deaths while outnumbered, deaths with no ally nearby, and objectives lost
    during the death timer
  - souls vs lane opponents at 9 and 15 minutes
- **Per-minute numbers depend on game length** (longer games → higher damage/min). Mention it when
  comparing games of very different length.
- **Snapshot timing:** the API's stat snapshots aren't at round minutes; the scripts interpolate or
  label the real timestamps. Don't relabel them.
- **"Nearby" = within 2,500 world units** (adjustable with `--radius`). It's a proxy, not vision.
- Aim/accuracy varies a lot by hero; compare with the benchmark before calling it a weakness.
- When you're wrong, say so plainly and update the conclusion.

## Output style

Players often read on a phone: lead with the answer, keep it to a screen or two, use a small
table when comparing numbers, and finish with one concrete thing to practice. Offer the full
packets (`.md`, `.png`) as files if they want to dig in.
