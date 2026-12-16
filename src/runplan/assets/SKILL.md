---
name: run-planner
description: Conversational, resource-grounded advisor for multi-model runs across headless CLIs (claude -p, agy, codex, grok). Checks each pool's 5-hour and weekly windows, reset times, and burn rate without spending tokens, routes steps with a deterministic CLI (skipping uninstalled CLIs), and proposes a clear split before running anything. Use before splitting work across models, when deciding whether another model is even needed, when saving or updating routing preferences, or when a plan must respect remaining quota and credits.
license: MIT
compatibility: Requires python3 >= 3.9 and the runplan CLI (install via git clone https://github.com/k4snyder/run-planner.git ~/.local/share/run-planner && ~/.local/share/run-planner/bin/runplan install).
metadata:
  author: k4snyder
  version: "0.4.1"
---

# run-planner

A conversational advisor for planning multi-model work. `runplan` supplies deterministic
resource ground truth (live pools, 5h vs weekly windows, reset times, burn rate, and
ranked routing); **you** bring the judgment — reading the workspace and the user's
standing habits, shaping brief requests into the right steps, proposing your thinking
clearly, and **waiting for the user's go before running any model command**.

*(If `runplan` is not on `PATH` yet, tell the user and offer to install it with
`git clone https://github.com/k4snyder/run-planner.git ~/.local/share/run-planner && ~/.local/share/run-planner/bin/runplan install`.)*

## 1. Decide if splitting is even needed first

- **Check local context before probing:** Inspect the workspace's size/files and any
  standing workflow habits recorded in `CLAUDE.md`, `AGENTS.md`, or your memory.
- **Skip `runplan` for tiny inline work:** If the task is a quick one-file edit, rename,
  or lookup that belongs right in your current session, say so plainly and skip spinning
  up separate CLIs or running usage probes.
- **Handle brief or lazy prompts intelligently:** If the user gives a short request
  without listing steps, expand it using their saved workspace/personal workflow (or
  propose the leanest sensible split) and pass those plain steps straight to
  `runplan plan` — don't make them repeat what they already told you.

## 2. Gather resource ground truth in one command

Run `plan` (or `usage`) directly as a single clean command to keep manual approval
prompts to one clean `runplan` check (do not `ls` `~/.config/run-planner`, chain commands
with `;`, or pass `--out` unless asked). `plan` probes installed CLIs in parallel (cached
5 min), shows 5h vs weekly windows, reset times, and burn rate, skips CLIs not on `PATH`,
and creates `~/.config/run-planner/picks.ini` on first run.

```bash
runplan plan "map the codebase" "design the database schema" \
    "implement the feature" "audit the diff"
runplan usage                         # pools, 5h vs weekly resets, burn rate
runplan route "audit the auth diff"   # single-step routing check
runplan budget mypool 60              # set manual percent left for a non-probed pool
runplan goal                          # each pool's goal: save (default) or spend by a deadline
runplan picks --show                  # inspect ~/.config/run-planner/picks.ini
runplan doctor                        # check CLI, PATH, skills, picks, and probes
```

Flags: `--json` returns JSON; `--fresh` bypasses the 5-minute cache; `--file steps.txt`
reads steps from a file; `--out plan.md` saves Markdown to disk.

| If the user says | Do |
|---|---|
| "how are my limits / pools / usage looking?" | `runplan usage --fresh` |
| "split this across models" / "plan a run" / brief feature request | `runplan plan "<step 1>" "<step 2>" ...` |
| "what model would take this one task?" | `runplan route "<task>"` |
| "set the budget for <pool> to 60%" (a pool with no probe) | `runplan budget <pool> 60` |
| "what are my usage goals?" | `runplan goal` |
| "use it all before the reset" / "I want to hit 100% tonight" | `runplan goal <pool> spend --by <HH:MM or reset> --owner-said "<their words>"` |
| "use it up by 12 pm tonight" (a time that reads two ways) | say your reading back ("midnight, 00:00?") or ask; once confirmed, `runplan goal <pool> spend --by 00:00 --owner-said "<their words>"` |
| "go back to saving" / "the sprint is over" | `runplan goal <pool> save` |
| "prefer sol over astra" / "tune my picks" / "add ollama" | `runplan picks --show`, then propose edit to `picks.ini` |
| tiny rename / one-file edit / quick lookup | skip `runplan`, do it inline |

## 3. How to advise the user

1. **Share your proposed thinking before executing anything.** Summarize the split
   (step, role, routed model, pool windows, reset times, and any burn-rate ETA) plus the
   exact commands. Never run a model command from the plan until the user approves.
2. **Read windows, not a single percent.** Distinguish a tight 5-hour window resetting
   soon from a tight 7-day weekly limit resetting in days, and call out active burn rates
   or credit spend (e.g. Codex running on bought credits). When the pace line shows two
   rates (`in the last 50m` beside the long-run rate), plan against the recent one.
3. **When probes fail or every pool is tight:** If a probe fails, flag that pool as
   `usage unknown` and ask before spending it. If every ranked model for a step is below
   reserve (`no model available`), present the nearest reset time and ask whether to
   wait, override with another pool, or run inline.
4. **Know the goal before you judge the burn.** Save is the default: keep the reserve, and a
   fast burn is worth flagging. Under a spend goal (the pool's line shows
   `goal: 100% used by 22:00`) the owner wants the pool used up: a fast burn is the plan, so
   report the gap instead. `~40% unused at the deadline` means propose more parallel work or
   heavier models on that pool; `reaches it ~2h early` means it runs dry before the deadline.
   When a window resets soon with a lot left and no goal is declared, ask which they want.
   **Never declare a spend goal on your own judgment**: only when the user asks, passing their
   words with `--owner-said`. It ends at its deadline; `runplan goal <pool> save` ends it sooner.
   `--by` takes `HH:MM` (24-hour), `11:30pm`, `12am`, `noon` or `midnight` (each the next one),
   `+6h`, a local date-time `"YYYY-MM-DD HH:MM"`, an ISO time, or `reset`. When the owner's time
   reads two ways, such as "12 pm tonight" (noon, or midnight?), state your reading back or ask
   before declaring, and pass an explicit `HH:MM` (`--by 00:00`) rather than their words. With
   `--owner-said` the `in 3h 49m` line is printed after the goal is saved; check it against what
   they meant (a time past today is tomorrow's). If it is not what they meant, run the command
   again with the right `--by` (it replaces the goal) or `runplan goal <pool> save`, and tell them.
5. **First-run & Grok notes:** If `picks.ini` was just created, briefly mention where to
   customize it (`runplan picks`). If the Grok probe fails, show its own error in one line
   rather than guessing the cause: it may be an old `grok` (then the error says to update),
   grok stopping at startup (its own error follows "exited without an answer"), not being
   signed in, a team plan, or an answer without a usage percent. If the user wants a number
   meanwhile, a manual budget (`runplan budget grok <percent>`) is the fallback.
   A `picks.ini` created before 0.4.0 keeps `probe = manual` for Grok; to switch, set
   `probe = grok` under `[pool.grok]`.

## 4. Remember preferences & tune picks for the user's work

When the user expresses a standing preference, recurring flow, or isn't sure which models
fit their work (always propose edits and get the user's approval before writing):
- **Choosing or tuning models for the user's domain:** Check which CLIs are installed
  (`runplan doctor`), match models to the **role pattern** (long-context synthesis for
  `wide-read`, independent cross-family verification for `audit` / `edge-cases`, taste
  and clarity for `design-review`, steady execution for `bulk`), research **current**
  model lineups and independent evaluations relevant to the user's actual domain on the
  web, and propose tailored roles, keywords, and rankings for
  `~/.config/run-planner/picks.ini`.
- **Model order, custom CLIs, roles, weights, reserves, or keywords** (e.g., *"prefer `sol`
  before `astra` for routine audits"*, *"add a custom role"*, *"add `ollama` / `aider` /
  `opencode` as a backup"*): propose and apply edits to `~/.config/run-planner/picks.ini`
  (find its path with `runplan picks`). Any headless CLI works via `[model.<name>]` +
  `[pool.<name>]` with `type = subscription | api | credits | local` and
  `probe = claude | agy | codex | grok | manual | unlimited`, and every CLI (`claude`, `agy`,
  `codex`, `grok`) picks up the change automatically on the next run.
- **Recurring step flows, execution runners, or workspace rules** (e.g., *"for new work
  here, always ingest -> draft -> audit"*, *"dispatch separate-model steps in pane runners
  like `tmux` or `herdr`"*, *"keep tiny tweaks inline"*): propose and record them in the
  workspace's `CLAUDE.md` / `AGENTS.md` (or your persistent memory) so future sessions
  honor them automatically even when prompts get short.

## 5. How routing works

1. **Role.** Pass plain step descriptions first so `[keywords]` classifies them cleanly
   when exactly one role matches. Only add a `role:` prefix from `[roles]` (defaults:
   `bulk`, `architecture`, `design-review`, `audit`, `edge-cases`, `wide-read`, `plan`)
   when overriding or re-running an unclassified step — invented prefixes like `explore:`
   or `build:` are not stripped and leak into the generated prompt.
2. **Unclassified steps come back to you.** Pick a role from the listed ones and re-run
   `plan` with `role:`. Leave model selection to `runplan`.
3. **Model.** Ranked models are tried best first. CLIs not on `PATH` are skipped. A model
   is picked when its pool has at least `reserve × weight` percent left (or, for Codex,
   enough bought credits). Heavy models drop out first as pools run low. Under a spend goal
   the pool keeps `(100 − to) × weight` when that is lower, so it is used until the goal's target.
4. **Unknown usage** (no probe, no budget) is allowed but flagged.

## 6. Running the plan (only after the user approves)

- **Read-only by default.** Generated commands use plan modes and read-only sandboxes.
- **Build / write steps:** run them in your active session (when you already have edit
  access), or add write flags (`--permission-mode acceptEdits` for `claude -p`,
  `--sandbox workspace-write` for `codex exec`) only after approval.
- **Write real handoff prompts:** replace placeholder step text with concrete scope,
  exact file paths, and what to check. For audits after creating new files, tell the
  reviewer to inspect untracked files too — plain `git diff` won't show them. Note that
  headless `grok --permission-mode plan` permits file-reading tools, not shell commands.
- Run independent read-only steps in parallel; dispatch approved commands through the
  user's preferred runner if they use one (e.g., `tmux`, `herdr`, or subshells); pass
  earlier outputs into dependent steps; re-run `runplan usage --fresh` after a long step
  to refresh burn rate and headroom.
