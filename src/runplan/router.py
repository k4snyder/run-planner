"""Pure deterministic routing: task -> role -> ranked installed model with room."""
import os
import re
import shlex
import subprocess

from . import ASSETS_DIR
from .picks import cli_binary


def _role_match(task, picks):
    m = re.match(r"\s*([a-zA-Z][a-zA-Z0-9-]*)\s*:\s*(.+)", task, re.S)
    if not m:
        return None, None
    cand = m.group(1).lower()
    if cand in picks["roles"]:
        return cand, m.group(2).strip()
    return None, None


def classify(task, picks):
    """-> (role, how). Deterministic: 'role: task' prefix, else exactly one keyword role."""
    role, _ = _role_match(task, picks)
    if role:
        return role, "given"
    low = task.lower()
    hits = []
    for role in picks["roles"]:
        for kw in picks["keywords"].get(role, []):
            if re.search(r"(?<![a-z0-9])" + re.escape(kw.lower()) + r"(?![a-z0-9])", low):
                hits.append(role)
                break
    if len(hits) == 1:
        return hits[0], "keyword"
    return None, ("ambiguous: " + ", ".join(hits)) if hits else "no keyword matched"


def strip_role(task, picks):
    role, rest = _role_match(task, picks)
    return rest if role else task.strip()


def has_room(model, pool, state, installed_fn=None):
    """-> (ok, reason). Uninstalled CLIs are skipped; unknown usage is allowed but flagged.

    A pool on save needs reserve x weight percent left. A spend goal lowers what is kept to 100 - to
    (never above the reserve) and then needs anything above zero. Bought credits keep their own floor.
    """
    binary = cli_binary(model.get("cmd"))
    if installed_fn and binary and not installed_fn(binary):
        return False, f"CLI '{binary}' not installed"
    if not state.get("installed", True):
        return False, f"CLI '{binary or pool.get('probe')}' not installed"
    goal = state.get("goal") or {}
    spend = goal.get("mode") == "spend"  # the owner wants this pool used: keep 100 - to, not the reserve
    keep = min(pool["reserve"], 100.0 - goal["to"]) if spend else pool["reserve"]
    need = keep * model["weight"]
    left = state["left"]
    if left is None:
        return True, "usage unknown"
    if left >= need and (left > 0 or not spend):
        by = f" by {goal['by_text']}" if goal.get("by_text") else ""
        return True, f"{left:.0f}% left" + (f", spend goal{by}" if spend else "")
    need_txt = f"{need:.0f}%" if need > 0 else "more than 0%"
    credits = state.get("credits")
    if credits == "unlimited":
        return True, f"plan {left:.0f}% left, unlimited credits"
    if isinstance(credits, (int, float)) and credits > 0 and "min_credits" in pool and credits >= pool["min_credits"] * model["weight"]:
        return True, f"plan {left:.0f}% left, on credits ({credits:,.0f})"
    if isinstance(credits, (int, float)) and "min_credits" in pool:
        return False, f"{left:.0f}% left and {credits:,.0f} credits, needs {need_txt} or {pool['min_credits'] * model['weight']:,.0f} credits"
    return False, f"{left:.0f}% left, needs {need_txt}"


def route(role, picks, states, installed_fn=None):
    """-> {"model": name|None, "why": str, "skipped": [(name, reason)]}"""
    skipped = []
    for name in picks["roles"][role]:
        model = picks["models"][name]
        pool = picks["pools"][model["pool"]]
        ok, why = has_room(model, pool, states[model["pool"]], installed_fn=installed_fn)
        if ok:
            return {"model": name, "why": why, "skipped": skipped}
        skipped.append((name, why))
    return {"model": None, "why": "every ranked model is unavailable or out of room", "skipped": skipped}


def _quote_arg(value, os_name=None):
    kind = os.name if os_name is None else os_name
    if kind == "nt":
        s = str(value)
        if not s or any(c in s for c in ' \t\n\r"&|<>^'):
            return subprocess.list2cmdline([s])
        return s
    return shlex.quote(str(value))


def command_for(model, prompt, assets_path=None, os_name=None):
    kind = os.name if os_name is None else os_name
    assets = _quote_arg(str(assets_path or ASSETS_DIR), os_name=kind)
    cmd = (model["cmd"]
           .replace("{assets}", assets)
           .replace("{skill}", assets)
           .replace("{prompt}", _quote_arg(prompt, os_name=kind)))
    if kind == "nt":
        cmd = re.sub(r"\s*<\s*/dev/null\s*$", "", cmd)
    return cmd
