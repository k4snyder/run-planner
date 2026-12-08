"""Load, validate, and seed picks.ini."""
import configparser
import shlex
import shutil
import sys
from pathlib import Path

from . import ASSETS_DIR, config_dir

EXAMPLE_PICKS = ASSETS_DIR / "picks.example.ini"


def split_list(s):
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def cli_binary(cmd):
    try:
        parts = shlex.split(cmd or "")
    except ValueError as e:
        raise SystemExit(f"picks: invalid command quoting ({e}): {cmd!r}")
    return parts[0] if parts else ""


def ensure_picks(path=None, quiet=False):
    """Ensure the user's picks.ini exists. Returns (Path, created)."""
    default_path = config_dir() / "picks.ini"
    target = Path(path).expanduser() if path else default_path
    created = False
    if not target.exists():
        if target == default_path:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(EXAMPLE_PICKS, target)
            created = True
            if not quiet:
                print(f"(made {target} from the example; edit it to change your picks)", file=sys.stderr)
        else:
            raise SystemExit(f"picks: file not found: {target}")
    return target, created


def _float_opt(section, key, default=None):
    raw = section.get(key)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(f"picks: [{section.name}] {key} must be a number, got {raw!r}")


def load_picks(path=None, quiet=False):
    target, _ = ensure_picks(path, quiet=quiet)
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    cp.read(target, encoding="utf-8")
    roles = {r: split_list(v) for r, v in cp["roles"].items()} if cp.has_section("roles") else {}
    keywords = {r: split_list(v) for r, v in cp["keywords"].items()} if cp.has_section("keywords") else {}
    models, pools = {}, {}
    for sec in cp.sections():
        if sec.startswith("model."):
            m = dict(cp[sec])
            m["weight"] = _float_opt(cp[sec], "weight", 1.0)
            if not m.get("cmd"):
                raise SystemExit(f"picks: [{sec}] is missing required 'cmd'")
            cli_binary(m["cmd"])
            models[sec[6:]] = m
        elif sec.startswith("pool."):
            p = dict(cp[sec])
            p["type"] = (p.get("type") or "").strip().lower()
            p["reserve"] = _float_opt(cp[sec], "reserve", 15.0)
            p["windows"] = split_list(p.get("windows"))
            if "min_credits" in p:
                p["min_credits"] = _float_opt(cp[sec], "min_credits")
            pools[sec[5:]] = p
    for role, ranked in roles.items():
        for name in ranked:
            if name not in models:
                raise SystemExit(f"picks: role '{role}' names model '{name}' but there is no [model.{name}]")
    for name, m in models.items():
        if m.get("pool") not in pools:
            raise SystemExit(f"picks: [model.{name}] pool '{m.get('pool')}' has no [pool.*] section")
    return {"roles": roles, "keywords": keywords, "models": models, "pools": pools, "path": str(target)}
