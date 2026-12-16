"""CLI entrypoint and Markdown/JSON renderers for runplan."""
import argparse
import datetime as dt
import json
import os
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from .goals import clear_goals, load_goals, local_when, parse_by, set_spend
from .install import doctor as run_doctor, install as run_install, uninstall as run_uninstall, update as run_update
from .picks import ensure_picks, load_picks
from .probes import binding_reset, fmt_duration, pool_states, set_budget
from .router import classify, command_for, route, strip_role

DOC = """runplan: resource-grounded CLI & Agent Skill for planning multi-model runs.

  runplan usage                      pools, 5h vs weekly resets, and burn rate
  runplan plan "step 1" "step 2"     run plan with routed commands (or --file steps.txt)
  runplan route "audit the diff"     which model would run one task
  runplan budget mypool 60           set a manual budget (percent left)
  runplan goal                       each pool's goal: save (default) or spend by a deadline
  runplan goal claude spend --by 22:00   the owner's sprint: use the pool up by then
  runplan picks                      print your picks.ini path (--show to view)
  runplan install                    install CLI + wire skills into claude/agy/codex/grok
  runplan doctor                     check CLI, PATH, skills, and live probes
"""


def usage_lines(picks, states):
    lines = []
    for name, st in states.items():
        users = ", ".join(m for m, v in picks["models"].items() if v["pool"] == name)
        rtype = st.get("type") or picks["pools"].get(name, {}).get("type", "")
        if rtype == "subscription" and st["left"] == 0.0 and (st["credits"] == "unlimited" or (isinstance(st["credits"], (int, float)) and st["credits"] > 0)):
            tag = " [subscription -> credits]"
        elif rtype:
            tag = f" [{rtype}]"
        else:
            tag = ""
        if not st.get("installed", True):
            lines.append(f"- {name} ({users}){tag}: not installed")
            continue
        if st.get("windows"):
            parts = [f"{w['label']} {w['left']:.0f}% left" + (f" ({w['reset']})" if w.get("reset") else "")
                     for w in st["windows"]]
            summary = ", ".join(parts)
        else:
            summary = ("?" if st["left"] is None else f"{st['left']:.0f}%") + " left"
        if st["credits"] == "unlimited":
            cr = ", unlimited credits"
        elif isinstance(st["credits"], (int, float)) and st["credits"] > 0:
            cr = f", {st['credits']:,.0f} credits"
        else:
            cr = ""
        g = st.get("goal")
        goal = ""
        if g:
            goal = f" · goal: {g['to']:g}% used by {g['by_text']}" + (" (reached)" if g["status"] == "reached" else "")
        pace = f" · {st['pace']}" if st.get("pace") else ""
        warn = f"  ! {st['warn']}" if st["warn"] else ""
        lines.append(f"- {name} ({users}){tag}: {summary}{cr} [{st['source']}]{goal}{pace}{warn}")
    return lines


def deadline_text(ts, now):
    """'00:00, in 3h 49m': the deadline and how far off it is, so a time read as tomorrow is plain to see."""
    return f"{local_when(ts, now)}, in {fmt_duration(ts - now)}"


def goal_lines(picks, active, now, only=None):
    """One line per pool: its spend goal, or save with the reserve it keeps."""
    out = []
    for name, p in picks["pools"].items():
        if only and name not in only:
            continue
        g = active.get(name)
        if g:
            said = f' · owner said: "{g["owner_said"]}"' if g.get("owner_said") else ""
            out.append(f"- {name}: spend to {g['to']:g}% used by {deadline_text(g['by_ts'], now)}{said}")
        elif p.get("probe") == "unlimited":
            out.append(f"- {name}: unlimited, no goal needed")
        else:
            out.append(f"- {name}: save (keep {p['reserve']:g}% in reserve)")
    return out


def _stdin_is_tty():
    """True only for an interactive terminal (the Windows CRT reports NUL as a tty)."""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            mode = ctypes.c_uint()
            return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()),
                                                              ctypes.byref(mode)))
        except (OSError, ValueError, AttributeError):
            return False
    return True


def owner_can_answer(owner_said, isatty=None):
    """Refuse at once when the owner is neither quoted nor at a terminal to confirm."""
    if not (owner_said or "").strip() and not (_stdin_is_tty() if isatty is None else isatty):
        raise SystemExit('goal: a spend goal is the owner\'s call. With no terminal, pass '
                         '--owner-said "<the owner\'s words asking for it>"; never declare one on your own judgment.')


def owner_agrees(owner_said, action, isatty=None, ask=None):
    """A spend goal is the owner's call: they confirm it at a terminal, anything else must quote them."""
    if (owner_said or "").strip():
        return True
    owner_can_answer(owner_said, isatty)
    try:
        reply = (ask or input)(f"{action}? [y/N] ")
    except (EOFError, KeyboardInterrupt):  # no answer, or Ctrl-C, is a no
        return False
    return reply.strip().lower() in ("y", "yes")


def _goal_pools(spec, picks):
    if spec.strip().lower() == "all":
        return [n for n, p in picks["pools"].items() if p.get("probe") != "unlimited"]
    names = [x.strip() for x in spec.split(",") if x.strip()]
    for n in names:
        if n not in picks["pools"]:
            raise SystemExit(f"goal: no [pool.{n}] in {picks['path']}")
    return names


def run_goal(a, picks, now=None, isatty=None, ask=None, states_fn=None):
    now = time.time() if now is None else now
    states_fn = states_fn or pool_states
    if not a.pool or not a.mode:
        only = _goal_pools(a.pool, picks) if a.pool else None
        active = load_goals(now)
        if a.json:
            print(json.dumps({n: active.get(n) or {"mode": "save", "reserve": p["reserve"]}
                              for n, p in picks["pools"].items() if not only or n in only}, indent=2))
        else:
            print("\n".join(goal_lines(picks, active, now, only)))
        return 0
    names = _goal_pools(a.pool, picks)
    if not names:
        raise SystemExit("goal: no pool to set a goal on")
    if a.mode == "save":
        had = clear_goals(names)
        for n in names:
            print(f"{n}: save (keep {picks['pools'][n]['reserve']:g}% in reserve)" + ("" if n in had else ", as before"))
        return 0
    if not 0 < a.to <= 100:
        raise SystemExit(f"goal: --to must be above 0 and at most 100 (percent used), got {a.to:g}")
    by = (a.by or "reset").strip()
    every = a.pool.strip().lower() == "all"
    owner_can_answer(a.owner_said, isatty)  # a call that will be refused never waits on the probes
    states = states_fn(picks, fresh=a.fresh)  # zero-token readings: a goal is about the window now open
    deadlines, notes = {}, {}
    for n in names:
        if picks["pools"][n].get("probe") == "unlimited":
            raise SystemExit(f"goal: {n} is unlimited; it needs no goal")
        reset = binding_reset(states.get(n) or {})
        reset = reset if reset and reset > now else None
        if every and by.lower() == "reset" and reset is None:
            print(f"goal: skipped {n} (no reset time is known; name it with --by HH:MM or +6h)")
            continue
        try:
            ts = parse_by(by, now, reset)
        except ValueError as e:
            raise SystemExit(f"goal: {n}: {e}")
        if ts <= now:
            raise SystemExit(f"goal: {n}: the deadline {local_when(ts, now)} is not in the future")
        if reset and ts > reset + 60:
            notes[n] = f"its window resets {local_when(reset, now)}, before that deadline, so the goal ends at the reset"
            ts = reset
        elif reset and ts < reset - 60:
            notes[n] = f"its window does not reset until {local_when(reset, now)}"
        deadlines[n] = ts
    if not deadlines:
        raise SystemExit("goal: no pool to set a goal on")
    # The owner sees how far off each deadline is before agreeing: '12pm' said at 20:00 is tomorrow's noon.
    what = "; ".join(f"{n} to {a.to:g}% used by {deadline_text(ts, now)}" + (f" [{notes[n]}]" if n in notes else "")
                     for n, ts in deadlines.items())
    if not owner_agrees(a.owner_said, f"Declare a spend goal ({what})", isatty=isatty, ask=ask):
        print("goal: not changed")
        return 1
    try:
        set_spend(deadlines, to=a.to, owner_said=a.owner_said, now=now)
    except ValueError as e:
        raise SystemExit(f"goal: {e}")
    for n, ts in deadlines.items():
        print(f"{n}: spend to {a.to:g}% used by {deadline_text(ts, now)}" + (f"; {notes[n]}" if n in notes else ""))
    print("The goal ends at its deadline. `runplan goal <pool> save` ends it sooner; `runplan usage` shows the pace against it.")
    return 0


def plan_markdown(steps, picks, states, installed_fn=None):
    out = ["# Run plan", "", f"_{dt.datetime.now().strftime('%Y-%m-%d %H:%M')} · picks: {picks['path']}_", "",
           "## Pools", ""] + usage_lines(picks, states) + ["", "## Steps", ""]
    unclassified = []
    for i, raw in enumerate(steps, 1):
        role, how = classify(raw, picks)
        text = strip_role(raw, picks)
        if role is None:
            unclassified.append(i)
            out += [f"### {i}. {text}", "", f"- role: **unclassified** ({how}). Pick one of: "
                    + ", ".join(picks["roles"]) + f", then re-run with `<role>: {text[:40]}…`", ""]
            continue
        r = route(role, picks, states, installed_fn=installed_fn)
        out += [f"### {i}. {text}", ""]
        if r["model"] is None:
            out.append(f"- role: {role} ({how}) → **no model available**")
        else:
            m = picks["models"][r["model"]]
            note = f" · {m['note']}" if m.get("note") else ""
            out.append(f"- role: {role} ({how}) → **{r['model']}** ({r['why']}){note}")
        for name, why in r["skipped"]:
            out.append(f"- skipped {name}: {why}")
        if r["model"]:
            out += ["", "```bash", command_for(picks["models"][r["model"]], text), "```"]
        out.append("")
    if unclassified:
        out += ["## To do before running", "",
                ("Step " if len(unclassified) == 1 else "Steps ") + ", ".join(map(str, unclassified))
                + (" needs" if len(unclassified) == 1 else " need") + " a role. Prefix with `role:` and run again.", ""]
    return "\n".join(out)


def plan_json(steps, picks, states, installed_fn=None):
    rows = []
    for raw in steps:
        role, how = classify(raw, picks)
        text = strip_role(raw, picks)
        row = {"task": text, "role": role, "classified_by": how}
        if role:
            r = route(role, picks, states, installed_fn=installed_fn)
            row.update(model=r["model"], why=r["why"], skipped=r["skipped"],
                       command=command_for(picks["models"][r["model"]], text) if r["model"] else None)
        rows.append(row)
    return {"pools": states, "steps": rows, "roles": list(picks["roles"])}


def _print_install_receipt(info):
    cli = info["cli"]
    path_tag = "on PATH" if cli["on_path"] else "not on PATH yet; skills wired to full path"
    verb = "dry-run" if info.get("dry_run") else "installed"
    print(f"runplan {info['version']} {verb} ({cli['mode']})")
    print(f"  cli:    {cli['cli_path']} ({path_tag})")
    if cli.get("home_dir"):
        print(f"  home:   {cli['home_dir']}")
    picks_tag = ("would create from example" if info.get("dry_run") else "created from example") if info["picks_created"] else "kept existing"
    print(f"  picks:  {info['picks_path']} ({picks_tag})")
    if info["skills"]:
        for i, (name, dest) in enumerate(info["skills"]):
            prefix = "  skills: " if i == 0 else "          "
            print(f"{prefix}{name:<6} ({dest})")
    else:
        print("  skills: none detected (pass --all or --cli claude,agy,codex,grok)")
    if not cli["on_path"]:
        print(f"  tip:    add {Path(cli['cli_path']).parent} to PATH to run `runplan` directly in your shell")
    cmd = cli["skill_cmd"]
    if not info.get("dry_run"):
        print(f"  ready:  run `{cmd} usage` or `{cmd} plan \"<step 1>\" \"<step 2>\"`")


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--picks", default=argparse.SUPPRESS,
                        help="picks file (default ~/.config/run-planner/picks.ini)")
    common.add_argument("--fresh", action="store_true", default=argparse.SUPPRESS,
                        help="ignore the 5-minute usage cache")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON instead of text")

    ap = argparse.ArgumentParser(prog="runplan", description=DOC,
                                 formatter_class=argparse.RawDescriptionHelpFormatter, parents=[common])
    ap.add_argument("--version", action="version", version=f"runplan {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("usage", parents=[common], help="what each pool has left, reset times, and burn rate")
    r = sub.add_parser("route", parents=[common], help="which model would run one task")
    r.add_argument("task")
    p = sub.add_parser("plan", parents=[common], help="a run plan for several steps")
    p.add_argument("steps", nargs="*")
    p.add_argument("--file", help="one step per line; '#' lines are skipped")
    p.add_argument("--out", help="write the plan here as well as stdout")
    b = sub.add_parser("budget", parents=[common], help="set a manual budget: percent left for a pool")
    b.add_argument("pool")
    b.add_argument("left", type=float)
    g = sub.add_parser("goal", parents=[common],
                       help="show or declare a pool's goal: save (default) or spend by a deadline")
    g.add_argument("pool", nargs="?", help="a pool, a comma list, or all (omit to list every pool's goal)")
    g.add_argument("mode", nargs="?", choices=("spend", "save"), help="spend: use it up by --by; save: back to the reserve")
    g.add_argument("--by", help="spend deadline: HH:MM (24-hour), 11:30pm, 12am, noon or midnight, each the next one; "
                                "+6h, +1h30m, +90min, +2 days; a date-time 'YYYY-MM-DD HH:MM' (local) or an ISO time; "
                                "or reset (default: the pool's reset)")
    g.add_argument("--to", type=float, default=100.0, help="percent used to reach (default 100)")
    g.add_argument("--owner-said", default="", help="the owner's words asking for the spend goal (required without a terminal)")
    pk = sub.add_parser("picks", parents=[common], help="show the path to picks.ini (creating it if missing)")
    pk.add_argument("--show", action="store_true", help="print the contents of picks.ini")

    ins = sub.add_parser("install", parents=[common], help="install runplan CLI and wire agent skills")
    ins.add_argument("--project", nargs="?", const=".", default=None,
                     help="install skills into a project dir (default: user-level skills)")
    ins.add_argument("--dev", action="store_true", help="link directly to this checkout instead of copying")
    ins.add_argument("--cli", help="comma-separated CLIs to install skills for (claude,agy,codex,grok)")
    ins.add_argument("--all", action="store_true", dest="install_all",
                     help="install skills for all 4 CLIs even if not currently installed")
    ins.add_argument("--dry-run", action="store_true", help="preview planned paths without writing anything")
    ins.add_argument("--force", action="store_true", help="replace an existing unmanaged run-planner skill directory")

    sub.add_parser("update", parents=[common], help="pull latest (git install) and refresh installed skills")
    un = sub.add_parser("uninstall", parents=[common], help="remove managed skills and CLI link")
    un.add_argument("--project", nargs="?", const=".", default=None, help="uninstall project-level skills")
    un.add_argument("--purge", action="store_true", help="also remove config/picks.ini and git checkout")
    doc = sub.add_parser("doctor", parents=[common], help="check CLI, PATH, skills, picks, and probes")
    doc.add_argument("--no-probes", action="store_true", help="skip live usage probes")

    a = ap.parse_args(argv)
    for k, v in (("picks", None), ("fresh", False), ("json", False)):
        if not hasattr(a, k):
            setattr(a, k, v)

    if a.cmd == "install":
        clis = [c.strip() for c in a.cli.split(",") if c.strip()] if a.cli else None
        info = run_install(project=a.project, dev=a.dev, clis=clis, install_all=a.install_all,
                           dry_run=a.dry_run, force=a.force)
        if a.json:
            print(json.dumps(info, indent=2))
        else:
            _print_install_receipt(info)
        return 0

    if a.cmd == "update":
        info = run_update()
        if a.json:
            print(json.dumps(info, indent=2))
        else:
            print(info["update_note"])
            _print_install_receipt(info)
        return 0

    if a.cmd == "uninstall":
        info = run_uninstall(project=a.project, purge=a.purge)
        if a.json:
            print(json.dumps(info, indent=2))
        elif info["removed"]:
            for item in info["removed"]:
                print(f"removed {item}")
        else:
            print("nothing managed by runplan to remove")
        return 0

    if a.cmd == "picks":
        target, _ = ensure_picks(a.picks)
        print(target)
        if a.show:
            print()
            print(target.read_text(encoding="utf-8").rstrip())
        return 0

    if a.cmd == "doctor":
        rep = run_doctor(picks_path=a.picks)
        if not a.no_probes and rep["picks_ok"]:
            picks = load_picks(a.picks, quiet=True)
            rep["pools"] = pool_states(picks, fresh=a.fresh)
        if a.json:
            print(json.dumps(rep, indent=2, allow_nan=False))
        else:
            issues = []
            print(f"runplan {rep['version']}")
            print(f"  cli:   {'ok' if rep['cli_exists'] else 'missing'} ({rep['cli_link']}, {'on PATH' if rep['on_path'] else 'not on PATH'})")
            if not rep["cli_exists"]:
                issues.append("cli missing")
                print("    fix: run `bin/runplan install`")
            elif not rep["on_path"]:
                issues.append("cli not on PATH")
                print(f"    fix: add {Path(rep['cli_link']).parent} to PATH")
            p_status = "ok" if rep["picks_ok"] else (rep["picks_err"] or "not created yet")
            print(f"  picks: {p_status} ({rep['picks_path']})")
            if not rep["picks_ok"]:
                issues.append("picks")
                print("    fix: run `runplan picks` to create or inspect picks.ini")
            for h in rep["hints"]:
                print(f"    hint: {h}")
            for c in rep["clis"]:
                cli_s = "installed" if c["cli_installed"] else "not found"
                sk_s = f"skill v{c['skill_version']}" if c["skill_installed"] else "no skill"
                print(f"  {c['name']:<6} {cli_s:<10} · {sk_s} ({c['skill_path']})")
                if c["cli_installed"] and not c["current"]:
                    issues.append(f"skill:{c['name']}")
                    print(f"    fix: run `runplan install --cli {c['name']}`")
            if "pools" in rep:
                picks = load_picks(a.picks, quiet=True)
                print("  pools:")
                for ln in usage_lines(picks, rep["pools"]):
                    print(f"    {ln}")
            print(f"DOCTOR: {'PASS' if not issues else 'WARN (' + ', '.join(issues) + ')'}")
        return 0

    picks = load_picks(a.picks)
    if a.cmd == "budget":
        if a.pool not in picks["pools"]:
            raise SystemExit(f"no [pool.{a.pool}] in {picks['path']}")
        set_budget(a.pool, a.left)
        print(f"{a.pool}: {a.left:.0f}% left, set today")
        return 0
    if a.cmd == "goal":
        return run_goal(a, picks)

    installed_fn = lambda b: shutil.which(b) is not None
    states = pool_states(picks, fresh=a.fresh, installed_fn=installed_fn)
    if a.cmd == "usage":
        print(json.dumps(states, indent=2, allow_nan=False) if a.json else "\n".join(usage_lines(picks, states)))
    elif a.cmd == "route":
        role, how = classify(a.task, picks)
        res = {"task": strip_role(a.task, picks), "role": role, "classified_by": how}
        if role:
            res.update(route(role, picks, states, installed_fn=installed_fn))
            if res["model"]:
                res["command"] = command_for(picks["models"][res["model"]], res["task"])
        else:
            res["pick_a_role_from"] = list(picks["roles"])
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"role: {role or 'unclassified'} ({how})")
            if role:
                print(f"model: {res['model'] or 'none'} ({res['why']})")
                for n, w in res["skipped"]:
                    print(f"  skipped {n}: {w}")
                if res.get("command"):
                    print(res["command"])
            else:
                print("pick one of: " + ", ".join(picks["roles"]))
    else:
        steps = list(a.steps)
        if a.file:
            steps += [ln.strip() for ln in Path(a.file).read_text(encoding="utf-8").splitlines()
                      if ln.strip() and not ln.lstrip().startswith("#")]
        if not steps:
            raise SystemExit("plan: give steps as arguments or --file")
        text = json.dumps(plan_json(steps, picks, states, installed_fn=installed_fn), indent=2, allow_nan=False) if a.json \
            else plan_markdown(steps, picks, states, installed_fn=installed_fn)
        if a.out:
            Path(a.out).write_text(text + "\n", encoding="utf-8")
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
