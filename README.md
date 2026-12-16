<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/run-planner-banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/run-planner-banner-light.svg" />
    <img src="docs/readme/run-planner-banner-dark.svg" width="900" alt="run-planner — usage-aware model routing" />
  </picture>
</p>

<p align="center">
  <em>A zero-dependency CLI &amp; <a href="https://agentskills.io">Agent Skill</a> that tracks your live AI usage windows, burn rate, and preferences so your agent can pace itself and pick the right model for every step.</em>
</p>

<p align="center">
  <a href="https://github.com/k4snyder/run-planner/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/k4snyder/run-planner/actions/workflows/tests.yml/badge.svg" /></a>
  <img alt="Zero telemetry" src="https://img.shields.io/badge/telemetry-zero-f97316?style=flat-square" />
  <img alt="Python 3.9+" src="https://img.shields.io/badge/python-3.9%2B-18181b?style=flat-square" />
  <img alt="Stdlib only" src="https://img.shields.io/badge/deps-stdlib_only-18181b?style=flat-square" />
  <img alt="License MIT" src="https://img.shields.io/badge/license-MIT-18181b?style=flat-square" />
  <img alt="CLIs supported" src="https://img.shields.io/badge/CLIs-claude_%C2%B7_agy_%C2%B7_codex_%C2%B7_grok-18181b?style=flat-square" />
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="guide.html">Visual Guide</a> ·
  <a href="#how-it-paces-and-picks">How it works</a> ·
  <a href="#example">Example</a> ·
  <a href="#commands">Commands</a> ·
  <a href="docs/COMPATIBILITY.md">CLI Compatibility</a>
</p>

---

Stay in your preferred AI CLI without constantly tab-switching across dashboards to check usage limits. `run-planner` tracks live quotas, reset windows, credit balances, and burn rate across your subscriptions, APIs, and local tools — so your agent can check what's left in one command, pace itself, and propose which model should take each step before spending a token.

> **100% local · Zero telemetry · Zero API keys.** I never see any of your prompts, files, usage data, or accounts — `runplan` only runs the local CLIs already on your machine and caches plain quota percentages locally under `~/.cache/run-planner/`.

## Install

### Option 1 — Paste this prompt into your agent

```text
Inspect https://github.com/k4snyder/run-planner and its docs.
Explain what it does and whether it fits the AI CLIs I have
installed — if it's useful, install it and show me a live
`runplan usage` example with my pools.
```

### Option 2 — Run one command directly

Requires only `git` and Python 3.9+ (zero dependencies):

```bash
# macOS & Linux
git clone https://github.com/k4snyder/run-planner.git ~/.local/share/run-planner && ~/.local/share/run-planner/bin/runplan install
```

```powershell
# Windows (PowerShell; use `py -3` if `python` isn't on PATH)
git clone https://github.com/k4snyder/run-planner.git "$HOME\.local\share\run-planner"; python "$HOME\.local\share\run-planner\bin\runplan" install
```

*(Prefer `uv`? `uv tool install git+https://github.com/k4snyder/run-planner && runplan install` works on macOS, Linux, and Windows.)*

What `runplan install` does in one shot:
1. Installs `~/.local/bin/runplan` (symlink on macOS/Linux, `runplan.cmd` shim on Windows) and copies the ~25 KB package into `~/.local/share/run-planner` if run from a temporary clone so `/tmp` cleanup never breaks it.
2. Auto-detects `claude`, `agy`, `codex`, and `grok` and writes **real copies** of `SKILL.md` + `agy-readonly.json` into each user-level skill directory (`~/.claude/skills`, `~/.gemini/config/skills`, `~/.codex/skills`, `~/.grok/skills` — solving `agy`'s no-symlink requirement automatically).
3. If `~/.local/bin` isn't on `PATH` yet, wires user-level skills to the full binary path so agents work immediately without restarting your shell.
4. Seeds `~/.config/run-planner/picks.ini` from [picks.example.ini](src/runplan/assets/picks.example.ini) on first run.

> **Not sure which models or roles fit your work?** Tell your agent:
> *"Check which CLIs I have installed, research current models for my kind of work, and tune my `runplan` picks."*

Need project-local skills instead of user-level? Run `runplan install --project` (writes `.claude/skills/run-planner` and `.agents/skills/run-planner`). See [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) for the verified discovery matrix.

## How it paces and picks

- **Plain INI preferences** (`~/.config/run-planner/picks.ini`) — ranked models per role, resource types (`subscription`, `api`, `credits`, `local`), weights, reserves, and any extra headless CLI (`ollama`, `aider`, `opencode`, etc.).
- **Parallel zero-cost live probes** — reads 5-hour vs weekly windows, reset times, and credit balances across installed CLIs without spending tokens (skips anything not on `PATH`).
- **Passive burn-rate pacing** — logs lightweight local snapshots (no daemon, no DB) to estimate `%/hr` or `credits/hr` and time-to-reserve. When the last hour burned at least twice as fast as the long-run rate, both are shown (`burn ~14.4 %/hr in the last 50m (~2.4 %/hr over 5h)`) and the ETA uses the recent one.
- **Usage goals: save or spend** — every pool saves by default (keep the reserve). Before quota expires, the owner can declare a sprint: `runplan goal claude spend --by 22:00` means use this pool up by then. Routing then keeps `100 - to` in hand instead of the reserve (never more than the reserve), and the usage line compares the burn with the rate the goal needs: `on pace`, `reaches it ~2h early`, or `~40% unused at the deadline`. A spend goal ends at its deadline, and a deadline past the pool's next reset ends at the reset. `--by` takes a clock time, the next one: `22:00`, `11:30pm`, `12am`, `noon` or `midnight`; a duration such as `+6h` or `+1h30m`; a date-time, `"2026-12-16 00:00"` or `2026-12-16T00:00` (local time unless it ends in a zone such as `Z` or `+01:00`); or `reset`. Anything else is refused with that list. The question before a goal is saved says how far off the deadline is (`by 00:00, in 3h 49m`), so a time read as tomorrow shows before anyone agrees.
- **Deterministic CLI + conversational skill** — `runplan` checks headroom and routes each step; your main agent proposes the split, flags when another model isn't needed, and waits for your go (directly or via pane runners like `tmux` or `herdr`).

```mermaid
flowchart LR
    subgraph P["1. Live Resource Pools (parallel, 0 tokens)"]
        P1["Claude [subscription]<br/>79% week left · ~2%/hr -> 32h to reserve"]
        P2["Gemini [subscription]<br/>90% week · 96% 5h left"]
        P3["Codex [subscription -> credits]<br/>0% week · 12,500 credits"]
        P4["Grok [subscription]<br/>not installed -> skip"]
    end

    subgraph R["2. Your Preferences (picks.ini)"]
        R1["architecture: neon -> carbon -> opus"]
        R2["bulk: opus -> sonnet"]
        R3["audit: astra (w=2) -> sol (w=1) -> opus"]
        R4["reserve 15% · credit floor 1,000 x weight"]
    end

    G["3. Pacing & Selection Gate<br/>First installed model above<br/>reserve x weight (or credit floor)"]

    subgraph O["4. Proposed Plan (waits for your go)"]
        O1["Schema -> neon (90% left)"]
        O2["Build -> opus (79% left, paced)"]
        O3["Audit -> astra (on credits, flagged)"]
    end

    P --> G
    R --> G
    G --> O
```

### Reading Codex limits

A single Codex limit can cover a full week. The displayed label comes from the duration Codex reports. For example, a 10,080-minute window with 12% used shows 88% left for the week, even when it appears first. A 300-minute window covers five hours. Other durations keep their own labels. Use `runplan usage --fresh` to refresh cached readings after updating.

## Example

```text
$ runplan plan \
    "design the database schema" \
    "implement the cache layer" \
    "audit the cache diff" \
    "make it nicer"

# Run plan

_2026-12-08 13:20 · picks: ~/.config/run-planner/picks.ini_

## Pools

- claude (opus, sonnet) [subscription]: week 79% left (resets Dec 13 at 10pm) [claude] · burn ~2.0 %/hr -> hits 15% reserve in ~32h
- codex (astra, sol) [subscription -> credits]: 5h 100% left (resets in 2h 21m), weekly 0% left (resets in 2d 4h), 12,500 credits [codex]  ! plan limit reached, running on credits
- gemini (neon, carbon) [subscription]: weekly 90% left (resets in 4d 9h), 5h 96% left (resets in 2h 20m) [agy]
- grok (grok) [subscription]: not installed

## Steps

### 1. design the database schema
- role: architecture (keyword) → **neon** (90% left)

```bash
agy -p 'design the database schema' --model gemini-4-neon-high --mode plan --sandbox --settings .../agy-readonly.json --output-format text < /dev/null
```

### 2. implement the cache layer
- role: bulk (keyword) → **opus** (79% left)
...

### 3. audit the cache diff
- role: audit (keyword) → **astra** (plan 0% left, on credits (12,500))
...

### 4. make it nicer
- role: **unclassified** (no keyword matched). Pick one of: bulk, architecture, ...
```

*Default starter aliases in [picks.example.ini](src/runplan/assets/picks.example.ini): `opus`/`sonnet`/`fable` (Claude), `neon`/`carbon` (Gemini via `agy`), `astra`/`sol` (Codex), `grok` (Grok). Each pool can be tagged `type = subscription | api | credits | local`. Each model needs `reserve × weight` percent left to be picked, so heavier models drop out first; for Codex, rank order still picks `astra` while bought credits stay above `min_credits × weight` — remove `min_credits` or put `sol` first if you prefer avoiding credit spend.*

## Commands

```bash
runplan usage                         # pools, resource types, 5h vs weekly resets, burn rate
runplan plan "step 1" "step 2"        # Markdown (or --json) run plan with exact commands
runplan route "audit the auth diff"   # route a single task
runplan budget mypool 60              # set manual percent left (0-100) for a non-probed pool
runplan goal                          # each pool's goal: save (default) or spend by a deadline
runplan goal claude spend --by 22:00  # the owner's sprint: use the pool up by the next 22:00 (--to 90 leaves 10%)
runplan goal claude spend --by 12am   # also 11:30pm, noon, midnight, +6h, +1h30m, +90min, +2 days, reset, "2026-12-16 00:00", ISO
runplan goal claude save              # back to keeping the reserve
runplan picks                         # print path to picks.ini (--show prints its contents)
runplan doctor                        # check CLI, PATH, skills, picks, and live probes
runplan update                        # pull latest (git install) and re-sync all skill copies
runplan uninstall                     # remove managed skills & CLI link (--purge also deletes config & ~/.local/share/run-planner)
```

## What it does not do & privacy

- **Never executes your plan:** Generated commands are read-only by default (plan modes and read-only sandboxes). You (or your agent, after approval) decide what runs and whether to add write flags.
- **Never declares a goal for you:** a spend goal is the owner's call. In a terminal `runplan goal ... spend` asks for confirmation; an agent has to pass the owner's own words with `--owner-said`. Goals live in `~/.config/run-planner/goals.ini` and expire at their deadline, so a sprint cannot carry into the next window. Bought credits keep their floor under any goal.
- **No telemetry, no API keys:** `runplan` sends nothing of its own. Live probes invoke your local vendor CLIs (`claude`, `agy`, `codex`, `grok`) and cache only usage percentages and credit numbers locally under `~/.cache/run-planner/`.
- **Platform notes:** Runs on macOS, Linux, and Windows (unit tests + install lifecycle are CI-tested on all three OSes across Python 3.9 & 3.13; live vendor CLI probes were verified on macOS). Grok's plan usage is read from `grok agent --no-leader stdio` (its `_x.ai/billing` method, no prompt sent; checked on grok 1.0.112). When that probe fails, the pool's line shows the probe's error and its usage is unknown, unless you set a manual budget (`runplan budget grok <percent>`), which is then the fallback. A `picks.ini` created before 0.4.0 keeps `probe = manual` for Grok: set `probe = grok` under `[pool.grok]` to switch (`runplan doctor` points it out).

## Development & Tests

Python 3.9+, standard library only. Use `RUNPLAN_USER_HOME` (or `RUNPLAN_HOME` / `RUNPLAN_CACHE`) to isolate state during testing, or `./bin/runplan install --dev` to link a local checkout.

```bash
python3 -m unittest discover -s tests -v
```

---

<p align="center">
  <sub>MIT License · Built by <a href="https://github.com/k4snyder">@k4snyder</a></sub>
</p>

## Releases

To release, bump `version` in `pyproject.toml` (and the matching version strings) in a pull request. Once it is merged and the tests pass on `main`, the Release workflow tags that commit `vX.Y.Z` and publishes a release listing the pull requests since the last one. Commits that keep the version release nothing. Once PyPI publishing is switched on (the repository variable `PYPI_PUBLISH=true`), the same release is also uploaded to PyPI.

The guide is published at https://k4snyder.github.io/run-planner/ whenever `guide.html` changes on `main`.
