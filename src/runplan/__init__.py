"""runplan: resource-grounded CLI and Agent Skill for multi-model runs."""
import os
from pathlib import Path

__version__ = "0.2.0"

ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def user_home():
    return Path(os.environ.get("RUNPLAN_USER_HOME") or Path.home()).expanduser()


def config_dir():
    env = os.environ.get("RUNPLAN_HOME")
    return Path(env).expanduser() if env else user_home() / ".config" / "run-planner"


def cache_path():
    env = os.environ.get("RUNPLAN_CACHE")
    return Path(env).expanduser() if env else user_home() / ".cache" / "run-planner" / "usage.json"


def data_dir():
    env = os.environ.get("RUNPLAN_DATA_DIR")
    return Path(env).expanduser() if env else user_home() / ".local" / "share" / "run-planner"


def bin_dir():
    env = os.environ.get("RUNPLAN_BIN_DIR")
    return Path(env).expanduser() if env else user_home() / ".local" / "bin"
