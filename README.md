# Deadlock Coach (for Claude)

Turns your Deadlock match data into coaching from Claude: deaths and where they happened,
positioning vs your team, farm, damage output, builds, and how you compare with players of a
given rank on the same hero.

## How to use it with Claude

**Option A: add it as a skill (best).** In Claude, add this zip as a skill if your plan and
organization allow it. Then just paste a statlocker.gg match link and ask for a review.

**Option B: no skill support.** Start a chat, upload this zip, and say:
"Follow SKILL.md in this zip to review my Deadlock games," then paste your match link(s).

Either way, Claude needs to reach `api.deadlock-api.com`. If it says the site is blocked, open
claude.ai in a web browser → **Settings → Capabilities** and add `api.deadlock-api.com` (and
`assets.deadlock-api.com`) to the allowed domains. On Team/Enterprise plans an admin does this.

Things to tell Claude:
- your match link(s) from statlocker.gg (or your account ID — the number in your profile URL)
- your rank (e.g. "Eternus 6", not just "E6")
- what you want to know ("why do I fall off late?", "what's a good dmg/min on Shiv at my rank?")

## Running the scripts yourself

Python 3.10+:

```
pip install requests matplotlib
cd scripts
python deadlock_review.py https://statlocker.gg/profile/<ACCOUNT>/matches/<MATCH> [--badge 115-116]
python deadlock_compare.py <ACCOUNT> <match or link> <match or link> ...
python deadlock_benchmark.py <ACCOUNT> --badge 115-116 --hero Shiv
```

Badge = tier × 10 + subrank (Eternus 6 = 116, Emissary 6 = 66). Upload the generated `.md` and
`.png` files to Claude for feedback.

The single-match report is split into sections: Summary, Laning, Economy & farm, Fighting,
Macro & map awareness, Objectives, Build and Movement. `<match>_fights.png` shows where all 12 heroes
were just before each teamfight and each of your deaths.

Data comes from the free community Deadlock API (deadlock-api.com). It isn't affiliated with Valve.
