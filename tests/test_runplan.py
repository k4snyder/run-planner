import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
TMP = tempfile.mkdtemp()
os.environ["RUNPLAN_USER_HOME"] = TMP
os.environ["RUNPLAN_HOME"] = str(Path(TMP) / "config")
os.environ["RUNPLAN_CACHE"] = str(Path(TMP) / "usage.json")
sys.path.insert(0, str(ROOT / "src"))

from runplan import ASSETS_DIR, cli, install as installer, picks as picks_mod, probes, router  # noqa: E402

EXAMPLE = ASSETS_DIR / "picks.example.ini"
NOW_TS = 1796750000.0  # 2026-12-08 ~12:00 UTC, well before fixture reset timestamps


def fake_probes(claude=None, agy=None, codex=None):
    """Probes fed from fixtures; pass an Exception to make one fail."""
    def mk(value, parse, fixture, loader):
        def probe():
            if isinstance(value, Exception):
                raise value
            return parse(value if value is not None else loader(FIX / fixture))
        return probe
    return {
        "claude": mk(claude, probes.parse_claude_usage, "claude_usage.txt", lambda p: p.read_text(encoding="utf-8")),
        "agy": mk(agy, probes.parse_agy_usage, "agy_usage.json", lambda p: json.loads(p.read_text(encoding="utf-8"))),
        "codex": mk(codex, probes.parse_codex_limits, "codex_limits.json", lambda p: json.loads(p.read_text(encoding="utf-8"))),
    }


def states(picks, budgets=None, installed=None, history=None, now_ts=NOW_TS, **kw):
    inst = (lambda _: True) if installed is None else (lambda b: b in installed)
    return probes.pool_states(
        picks, fresh=True, probes=fake_probes(**kw), budgets=budgets or {},
        today=dt.date(2026, 12, 8), installed_fn=inst, history=history or [], now_ts=now_ts,
    )


class CodexWindows(unittest.TestCase):
    def test_weekly_only_in_primary_slot(self):
        raw = {"primary": {"windowDurationMins": 10080, "usedPercent": 12, "resetsAt": 100},
               "secondary": None}
        reading = probes.parse_codex_limits({"rateLimits": raw})
        self.assertEqual(reading["windows"], {"weekly": 88.0})
        self.assertEqual(reading["details"]["weekly"][0]["reset"], 100)

    def test_reversed_duplicate_and_unknown_durations(self):
        raw = {"primary": {"windowDurationMins": 10080, "usedPercent": 15},
               "secondary": {"windowDurationMins": 300, "usedPercent": 45}}
        self.assertEqual(probes.parse_codex_limits({"rateLimits": raw})["windows"], {"5h": 55, "weekly": 85})
        raw["secondary"]["windowDurationMins"] = 10080
        both = probes.parse_codex_limits({"rateLimits": raw})
        self.assertEqual(both["windows"], {"weekly": 55})
        self.assertEqual(len(both["details"]["weekly"]), 2)
        for duration in (None, 1440):
            limit = {"usedPercent": 5, "windowDurationMins": duration}
            result = probes.parse_codex_limits({"rateLimits": {"primary": limit}})
            self.assertEqual(list(result["windows"].values()), [95])
            self.assertFalse({"5h", "weekly"}.intersection(result["windows"]))


class Parsers(unittest.TestCase):
    def test_claude(self):
        r = probes.parse_claude_usage((FIX / "claude_usage.txt").read_text(encoding="utf-8"))
        self.assertEqual(r["windows"], {"all models": 79.0, "Fable": 92.0})
        self.assertIn("resets Dec 13", r["details"]["all models"][0]["reset"])

    def test_claude_session_line(self):
        r = probes.parse_claude_usage("Current session: 40% used\nCurrent week (all models): 10% used")
        self.assertEqual(r["windows"]["session"], 60.0)

    def test_claude_variants_and_footer_noise(self):
        sample = (
            "You are currently using your subscription to power your Claude Code usage\n\n"
            "Current session (5h) - 25% used\n"
            "Current week (all models): 21% used · resets Dec 13 at 10pm\n"
            "Current week (Fable): 8% used · resets Dec 13 at 10pm\n\n"
            "What's contributing to your usage?\n"
            "  75%  Start fresh when you switch tasks\n"
            "  78%  Review sessions active over many hours\n"
        )
        r = probes.parse_claude_usage(sample)
        self.assertEqual(r["windows"], {"5h": 75.0, "all models": 79.0, "Fable": 92.0})

    def test_claude_garbage(self):
        with self.assertRaises(ValueError):
            probes.parse_claude_usage("nothing here")

    def test_claude_probe_failure_fails_soft(self):
        picks = picks_mod.load_picks(EXAMPLE)
        st = states(picks, claude=ValueError("unrecognized /usage format"))
        self.assertIsNone(st["claude"]["left"])
        self.assertIn("usage check failed", st["claude"]["warn"])
        r = router.route("bulk", picks, st)
        self.assertEqual((r["model"], r["why"]), ("opus", "usage unknown"))

    def test_agy_takes_tightest_bucket_and_preserves_both_windows(self):
        r = probes.parse_agy_usage(json.loads((FIX / "agy_usage.json").read_text()))
        self.assertEqual(r["windows"]["Gemini Models"], 90.1)
        labels = [b["label"] for b in r["details"]["Gemini Models"]]
        self.assertEqual(labels, ["weekly", "5h"])

    def test_codex_on_credits_and_resets(self):
        r = probes.parse_codex_limits(json.loads((FIX / "codex_limits.json").read_text()))
        self.assertEqual(r["windows"], {"5h": 100.0, "weekly": 0.0})
        self.assertAlmostEqual(r["credits"], 12500.0)
        self.assertIn("credits", r["note"])
        self.assertEqual(r["details"]["5h"][0]["reset"], 1796757534)

    def test_probes_run_in_parallel(self):
        def slow(name):
            def fn():
                time.sleep(0.15)
                return {"windows": {"w": 80.0}, "details": {}, "credits": None, "note": name}
            return fn

        t0 = time.monotonic()
        res = probes.read_probes(
            ["a", "b", "c"], fresh=True,
            probes={"a": slow("a"), "b": slow("b"), "c": slow("c")},
            installed_fn=lambda _: True,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(set(res), {"a", "b", "c"})
        self.assertLess(elapsed, 0.40)


class Classify(unittest.TestCase):
    def setUp(self):
        self.picks = picks_mod.load_picks(EXAMPLE)

    def test_prefix_wins(self):
        self.assertEqual(router.classify("audit: build the thing", self.picks), ("audit", "given"))
        self.assertEqual(router.classify("Audit: build the thing", self.picks), ("audit", "given"))
        self.assertEqual(router.strip_role("Audit: build the thing", self.picks), "build the thing")

    def test_unknown_prefix_is_not_a_role(self):
        role, _ = router.classify("note: whatever", self.picks)
        self.assertIsNone(role)

    def test_keyword(self):
        self.assertEqual(router.classify("Implement the export button", self.picks)[0], "bulk")
        self.assertEqual(router.classify("write tests for the cache", self.picks)[0], "bulk")
        self.assertEqual(router.classify("have it audited", self.picks)[0], "audit")
        self.assertEqual(router.classify("review the diff before merge", self.picks)[0], "audit")
        self.assertEqual(router.classify("design the database schema", self.picks)[0], "architecture")
        self.assertEqual(router.classify("find edge cases in the parser", self.picks)[0], "edge-cases")

    def test_whole_words_only(self):
        self.assertIsNone(router.classify("the prefix table", self.picks)[0])

    def test_ambiguous_and_vague_go_back(self):
        role, how = router.classify("implement the security review fixes", self.picks)
        self.assertIsNone(role)
        self.assertTrue(how.startswith("ambiguous"))
        role2, how2 = router.classify("plan how to fix the login bug", self.picks)
        self.assertIsNone(role2)
        self.assertTrue(how2.startswith("ambiguous"))
        self.assertIsNone(router.classify("make it nicer", self.picks)[0])
        self.assertIsNone(router.classify("design a small cache layer", self.picks)[0])


class Routing(unittest.TestCase):
    def setUp(self):
        self.picks = picks_mod.load_picks(EXAMPLE)

    def test_happy_path(self):
        st = states(self.picks)
        self.assertEqual(router.route("bulk", self.picks, st)["model"], "opus")
        self.assertEqual(router.route("wide-read", self.picks, st)["model"], "neon")
        self.assertEqual(router.route("design-review", self.picks, st)["model"], "fable")

    def test_uninstalled_cli_is_skipped_cleanly(self):
        st = states(self.picks, installed={"claude", "codex"})
        self.assertFalse(st["gemini"]["installed"])
        self.assertEqual(st["gemini"]["source"], "not installed")
        self.assertFalse(st["grok"]["installed"])
        r = router.route("wide-read", self.picks, st, installed_fn=lambda b: b in {"claude", "codex"})
        self.assertEqual(r["model"], "opus")
        self.assertEqual([n for n, _ in r["skipped"]], ["neon", "grok"])
        lines = "\n".join(cli.usage_lines(self.picks, st))
        self.assertIn("gemini (neon, carbon) [subscription]: not installed", lines)

    def test_custom_cli_and_unlimited_pool(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "custom.ini"
            p.write_text(
                "[roles]\nbulk = local, opus\n"
                "[model.local]\npool = local\ncmd = ollama run qwen3 {prompt}\n"
                "[model.opus]\npool = claude\ncmd = claude -p {prompt}\n"
                "[pool.local]\nprobe = unlimited\n"
                "[pool.claude]\nprobe = claude\nwindows = all models\nreserve = 15\n"
            )
            custom = picks_mod.load_picks(p)
            st_on = states(custom, installed={"ollama", "claude"})
            self.assertEqual(st_on["local"]["source"], "unlimited")
            self.assertEqual(st_on["local"]["warn"], "")
            self.assertEqual(router.route("bulk", custom, st_on, installed_fn=lambda b: b in {"ollama", "claude"})["model"], "local")
            st_off = states(custom, installed={"claude"})
            self.assertFalse(st_off["local"]["installed"])
            self.assertEqual(router.route("bulk", custom, st_off, installed_fn=lambda b: b == "claude")["model"], "opus")

    def test_codex_runs_on_credits(self):
        r = router.route("audit", self.picks, states(self.picks))
        self.assertEqual(r["model"], "astra")
        self.assertIn("credits", r["why"])

    def test_astra_drops_before_sol(self):
        low = json.loads((FIX / "codex_limits.json").read_text())
        low["rateLimits"]["credits"]["balance"] = "1500"
        r = router.route("audit", self.picks, states(self.picks, codex=low))
        self.assertEqual(r["model"], "sol")
        self.assertEqual(r["skipped"][0][0], "astra")

    def test_codex_empty_falls_to_opus(self):
        none = json.loads((FIX / "codex_limits.json").read_text())
        none["rateLimits"]["credits"] = {"hasCredits": False, "balance": "0"}
        r = router.route("audit", self.picks, states(self.picks, codex=none))
        self.assertEqual(r["model"], "opus")
        self.assertEqual([n for n, _ in r["skipped"]], ["astra", "sol"])

    def test_fable_weight_needs_more_room(self):
        st = states(self.picks, claude="Current week (all models): 60% used\nCurrent week (Fable): 0% used")
        r = router.route("design-review", self.picks, st)
        self.assertEqual(r["model"], "opus")
        self.assertEqual(r["skipped"][0][0], "fable")

    def test_fable_own_window(self):
        st = states(self.picks, claude="Current week (all models): 10% used\nCurrent week (Fable): 90% used")
        self.assertEqual(st["claude-fable"]["left"], 10.0)
        self.assertEqual(st["claude"]["left"], 90.0)

    def test_manual_budget(self):
        st = states(self.picks, budgets={"grok": {"left": "10", "set_on": "2026-12-08"}})
        self.assertEqual(st["grok"]["left"], 10.0)
        picks = dict(self.picks, roles={"x": ["grok", "opus"]})
        self.assertEqual(router.route("x", picks, st)["model"], "opus")

    def test_stale_budget_warns(self):
        st = states(self.picks, budgets={"grok": {"left": "80", "set_on": "2026-11-01"}})
        self.assertIn("days old", st["grok"]["warn"])

    def test_no_budget_is_unknown_but_allowed(self):
        st = states(self.picks)
        self.assertIsNone(st["grok"]["left"])
        picks = dict(self.picks, roles={"x": ["grok"]})
        r = router.route("x", picks, st)
        self.assertEqual((r["model"], r["why"]), ("grok", "usage unknown"))

    def test_failed_probe_uses_manual_fallback(self):
        st = states(self.picks, agy=RuntimeError("down"), budgets={"gemini": {"left": "5", "set_on": "2026-12-08"}})
        self.assertIn("failed", st["gemini"]["warn"])
        r = router.route("wide-read", self.picks, st)
        self.assertEqual((r["model"], r["skipped"][0][0]), ("grok", "neon"))

    def test_command_quoting(self):
        cmd = router.command_for(self.picks["models"]["neon"], "it's a test; rm -rf x", os_name="posix")
        self.assertIn("'it'\"'\"'s a test; rm -rf x'", cmd)
        self.assertIn("agy-readonly.json", cmd)
        self.assertNotIn("{assets}", cmd)
        self.assertNotIn("{skill}", cmd)

    def test_command_quoting_windows(self):
        cmd = router.command_for(self.picks["models"]["neon"], 'check "auth" & cache', os_name="nt")
        self.assertNotIn("/dev/null", cmd)
        self.assertIn("agy-readonly.json", cmd)
        self.assertIn('\\"auth\\"', cmd)


class PaceAndWindows(unittest.TestCase):
    def setUp(self):
        self.picks = picks_mod.load_picks(EXAMPLE)

    def test_percent_burn_rate_and_eta(self):
        hist = [
            {"ts": NOW_TS - 10800, "pools": {"claude": {"left": 85.0, "credits": None}}},
            {"ts": NOW_TS - 3600, "pools": {"claude": {"left": 81.0, "credits": None}}},
        ]
        st = states(self.picks, history=hist, now_ts=NOW_TS)
        self.assertIn("2.0 %/hr", st["claude"]["pace"])
        self.assertIn("15% reserve", st["claude"]["pace"])
        self.assertIn("32h", st["claude"]["pace"])

    def test_credit_burn_rate_on_codex(self):
        hist = [{"ts": NOW_TS - 7200, "pools": {"codex": {"left": 0.0, "credits": 12600.0}}}]
        st = states(self.picks, history=hist, now_ts=NOW_TS)
        self.assertIn("50.0 credits/hr", st["codex"]["pace"])
        self.assertIn("1,000 floor", st["codex"]["pace"])

    def test_window_reset_does_not_produce_negative_burn(self):
        hist = [
            {"ts": NOW_TS - 7200, "pools": {"claude": {"left": 10.0, "credits": None}}},
            {"ts": NOW_TS - 3600, "pools": {"claude": {"left": 100.0, "credits": None}}},
        ]
        st = states(self.picks, claude="Current week (all models): 6% used", history=hist, now_ts=NOW_TS)
        self.assertIn("6.0 %/hr", st["claude"]["pace"])

    def test_recent_burst_is_shown_beside_the_long_run_rate(self):
        # Idle for hours, then 12 points in 50 minutes: the last hour is the rate to plan against.
        hist = [
            {"ts": NOW_TS - 18000, "pools": {"claude": {"left": 91.0, "credits": None}}},
            {"ts": NOW_TS - 3000, "pools": {"claude": {"left": 91.0, "credits": None}}},
        ]
        st = states(self.picks, history=hist, now_ts=NOW_TS)
        self.assertEqual(
            st["claude"]["pace"],
            "burn ~14.4 %/hr in the last 50m (~2.4 %/hr over 5h) -> hits 15% reserve in ~4h 27m",
        )

    def test_recent_burst_on_credits(self):
        hist = [
            {"ts": NOW_TS - 18000, "pools": {"codex": {"left": 0.0, "credits": 12900.0}}},
            {"ts": NOW_TS - 2400, "pools": {"codex": {"left": 0.0, "credits": 12900.0}}},
        ]
        st = states(self.picks, history=hist, now_ts=NOW_TS)
        self.assertEqual(
            st["codex"]["pace"],
            "burn ~600 credits/hr in the last 40m (~80.0 credits/hr over 5h) -> hits 1,000 floor in ~19h",
        )

    def test_steady_burn_and_small_recent_drops_keep_one_rate(self):
        steady = [
            {"ts": NOW_TS - 10800, "pools": {"claude": {"left": 85.0, "credits": None}}},
            {"ts": NOW_TS - 7200, "pools": {"claude": {"left": 83.0, "credits": None}}},
            {"ts": NOW_TS - 3000, "pools": {"claude": {"left": 81.0, "credits": None}}},
            {"ts": NOW_TS - 1500, "pools": {"claude": {"left": 80.0, "credits": None}}},
        ]
        pace = states(self.picks, history=steady, now_ts=NOW_TS)["claude"]["pace"]
        self.assertEqual(pace, "burn ~2.0 %/hr -> hits 15% reserve in ~32h")
        # Two points lost in half an hour after a flat stretch is too little to call a rate.
        small = [
            {"ts": NOW_TS - 18000, "pools": {"claude": {"left": 81.0, "credits": None}}},
            {"ts": NOW_TS - 1800, "pools": {"claude": {"left": 81.0, "credits": None}}},
        ]
        pace = states(self.picks, history=small, now_ts=NOW_TS)["claude"]["pace"]
        self.assertIn("0.4 %/hr", pace)
        self.assertNotIn("in the last", pace)

    def test_small_upward_wobble_is_not_a_reset(self):
        pool = {"reserve": 15.0}
        # The newest snapshot reads 0.1 below the live figure: rounding, not a new window.
        hist = [
            {"ts": NOW_TS - 10800, "pools": {"gemini": {"left": 50.0, "credits": None}}},
            {"ts": NOW_TS - 1800, "pools": {"gemini": {"left": 44.3, "credits": None}}},
        ]
        pace = probes.compute_pace(hist, "gemini", {"left": 44.4, "credits": None}, pool, NOW_TS)
        self.assertEqual(pace, "burn ~1.9 %/hr -> hits 15% reserve in ~16h")
        # A wobble in the middle of the stretch does not cut it short either.
        hist = [
            {"ts": NOW_TS - 10800, "pools": {"gemini": {"left": 49.6, "credits": None}}},
            {"ts": NOW_TS - 9000, "pools": {"gemini": {"left": 50.0, "credits": None}}},
            {"ts": NOW_TS - 5400, "pools": {"gemini": {"left": 47.0, "credits": None}}},
        ]
        pace = probes.compute_pace(hist, "gemini", {"left": 44.2, "credits": None}, pool, NOW_TS)
        self.assertIn("2.3 %/hr", pace)  # measured from the 50.0 high, 2.5 hours back

    def _pace(self, points, cur, pool=None, key="left"):
        """Pace for one synthetic pool; points are (seconds ago, value) oldest first."""
        other = {"left": 0.0} if key == "credits" else {"credits": None}
        hist = [{"ts": NOW_TS - ago, "pools": {"p": {**other, key: val}}} for ago, val in points]
        return probes.compute_pace(hist, "p", {**other, key: cur}, pool or {"reserve": 15.0}, NOW_TS)

    def test_rate_starts_at_the_high_water_mark_not_the_oldest_snapshot(self):
        # An old snapshot on the low side of a wobble must not shrink the rate or erase the line.
        self.assertEqual(self._pace([(10800, 49.8), (3600, 50.6)], 50.0),
                         "burn ~0.6 %/hr -> hits 15% reserve in ~2d 10h")
        self.assertIn("burn ~1.0 %/hr ->", self._pace([(10800, 49), (3600, 50)], 49))
        self.assertIn("burn ~1.0 %/hr ->", self._pace([(21000, 49), (18000, 50), (3000, 46)], 45))
        # ... nor turn steady burn into a burst.
        self.assertEqual(self._pace([(7200, 50), (3600, 51)], 48),
                         "burn ~3.0 %/hr -> hits 15% reserve in ~11h")
        # A flat stretch before the burn still counts: the oldest of equal highs is the start.
        self.assertIn("burn ~2.0 %/hr ->", self._pace([(10800, 50), (7200, 50), (3600, 46)], 44))
        # A high snapshot too fresh to measure from does not hide the older one.
        self.assertIn("burn ~2.0 %/hr ->", self._pace([(10800, 50), (240, 50.3)], 44))

    def test_reset_boundary_is_one_point(self):
        self.assertIn("3.8 %/hr", self._pace([(14400, 60), (10800, 49.0), (7200, 50.0)], 45))
        self.assertIn("2.5 %/hr", self._pace([(14400, 60), (10800, 48.9), (7200, 50.0)], 45))
        # More than a point upward is a reset: only the stretch after it counts.
        self.assertIn("2.0 %/hr", self._pace([(10800, 20.0), (7200, 22.0)], 18.0))
        self.assertEqual(self._pace([(7200, 40.0), (3600, 41.5)], 43.0), "")

    def test_burst_needs_fifteen_minutes_three_points_and_twice_the_rate(self):
        # Three points in five minutes is one request, not a rate.
        self.assertNotIn("in the last", self._pace([(18000, 80), (310, 80)], 77))
        self.assertIn("in the last 17m", self._pace([(18000, 80), (1000, 80)], 77))
        # Exactly twice the long-run rate is shown; just under is not.
        self.assertEqual(self._pace([(18000, 85), (3600, 76)], 70),
                         "burn ~6.0 %/hr in the last 1h (~3.0 %/hr over 5h) -> hits 15% reserve in ~9h 10m")
        self.assertNotIn("in the last", self._pace([(18000, 85), (3600, 75.9)], 70))
        # On credits the drop is measured against the floor: one 20-credit request is not a burst.
        credits = {"reserve": 15.0, "min_credits": 1000.0}
        flat = self._pace([(18000, 5000.0), (1200, 5000.0)], 4980.0, pool=credits, key="credits")
        self.assertTrue(flat.startswith("burn ~4.0 credits/hr -> hits 1,000 floor"), flat)
        busy = self._pace([(18000, 5000.0), (1200, 5000.0)], 4900.0, pool=credits, key="credits")
        self.assertIn("burn ~300 credits/hr in the last 20m (~20.0 credits/hr over 5h)", busy)

    def test_usage_lines_show_both_windows_and_resets(self):
        st = states(self.picks, now_ts=NOW_TS)
        text = "\n".join(cli.usage_lines(self.picks, st))
        self.assertIn("5h 100% left (resets in", text)
        self.assertIn("[subscription -> credits]", text)
        self.assertIn("claude (opus, sonnet) [subscription]:", text)
        self.assertIn("weekly 0% left (resets in", text)
        self.assertIn("weekly 90% left (resets in", text)
        self.assertIn("5h 96% left (resets in", text)
        self.assertIn("resets Dec 13", text)

    def test_unlimited_codex_credits_is_valid_json(self):
        data = json.loads((FIX / "codex_limits.json").read_text())
        data["rateLimits"]["credits"]["unlimited"] = True
        r = probes.parse_codex_limits(data)
        self.assertEqual(r["credits"], "unlimited")
        dumped = json.dumps(r, allow_nan=False)
        self.assertIn("unlimited", dumped)


class Plan(unittest.TestCase):
    def test_markdown_plan(self):
        picks = picks_mod.load_picks(EXAMPLE)
        md = cli.plan_markdown(["implement the button", "audit: the diff", "make it nicer"], picks, states(picks))
        self.assertIn("**opus**", md)
        self.assertIn("**astra**", md)
        self.assertIn("Step 3 needs a role", md)
        self.assertIn("```bash", md)

    def test_bad_picks_fail_loud(self):
        p = Path(TMP) / "bad.ini"
        p.write_text("[roles]\nbulk = ghost\n")
        with self.assertRaises(SystemExit):
            picks_mod.load_picks(p)
        with self.assertRaises(SystemExit):
            picks_mod.load_picks(Path(TMP) / "does-not-exist.ini")

    def test_invalid_budget_rejected(self):
        for bad in (-5, 105, float("nan"), float("inf")):
            with self.assertRaises(SystemExit):
                probes.set_budget("grok", bad)


class InstallLifecycle(unittest.TestCase):
    def test_self_homing_install_survives_source_deletion_and_handles_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            tmp_clone = root / "tmp-clone"
            shutil.copytree(ROOT / "bin", tmp_clone / "bin")
            shutil.copytree(ROOT / "src", tmp_clone / "src",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNPLAN_USER_HOME": str(fake_home),
                "PATH": os.path.dirname(sys.executable),  # ~/.local/bin intentionally NOT on PATH
            }
            env.pop("RUNPLAN_HOME", None)
            env.pop("RUNPLAN_CACHE", None)
            env.pop("RUNPLAN_DATA_DIR", None)
            env.pop("RUNPLAN_BIN_DIR", None)

            r = subprocess.run(
                [sys.executable, str(tmp_clone / "bin" / "runplan"), "install", "--all", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            info = json.loads(r.stdout)
            self.assertEqual(info["cli"]["mode"], "self-homed")
            self.assertFalse(info["cli"]["on_path"])
            self.assertEqual(len(info["skills"]), 4)

            # Delete the temporary clone — installed binary and skills must still work!
            shutil.rmtree(tmp_clone)
            installed_bin = Path(info["cli"]["cli_path"])
            self.assertTrue(installed_bin.exists())

            # Because ~/.local/bin wasn't on PATH, SKILL.md must wire the full binary path (real file, not symlink)
            agy_skill = fake_home / ".gemini" / "config" / "skills" / "run-planner"
            self.assertFalse(agy_skill.is_symlink())
            skill_text = (agy_skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(info["cli"]["skill_cmd"], skill_text)
            self.assertIn("license: MIT", skill_text)
            self.assertTrue((agy_skill / "agy-readonly.json").exists())

            # Installed CLI runs doctor cleanly after tmp_clone deletion
            doc = subprocess.run(
                [str(installed_bin), "doctor", "--no-probes", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            rep = json.loads(doc.stdout)
            self.assertTrue(rep["picks_ok"])
            self.assertTrue(all(c["current"] for c in rep["clis"]))

            # When ~/.local/bin IS on PATH, re-running install switches SKILL.md to bare `runplan`
            env_with_path = {**env, "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{env['PATH']}"}
            subprocess.run([str(installed_bin), "install", "--all"], env=env_with_path, check=True,
                           stdout=subprocess.DEVNULL)
            skill_text2 = (agy_skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("runplan plan ", skill_text2)
            self.assertNotIn("{runplan}", skill_text2)

            # Uninstall cleans skills and CLI link, keeps picks.ini unless --purge
            subprocess.run([str(installed_bin), "uninstall"], env=env_with_path, check=True,
                           stdout=subprocess.DEVNULL)
            self.assertFalse(agy_skill.exists())
            self.assertFalse(installed_bin.exists())
            self.assertTrue((fake_home / ".config" / "run-planner" / "picks.ini").exists())

    def test_project_install_creates_real_copies_for_claude_and_agents(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            proj = root / "my-proj"
            proj.mkdir()
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNPLAN_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            env.pop("RUNPLAN_HOME", None)
            env.pop("RUNPLAN_CACHE", None)
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "install", "--project", str(proj), "--dev"],
                env=env, capture_output=True, text=True, check=True,
            )
            for rel in (".claude/skills/run-planner", ".agents/skills/run-planner"):
                d = proj / rel
                self.assertTrue(d.is_dir())
                self.assertFalse(d.is_symlink())
                self.assertTrue((d / "SKILL.md").exists())
                self.assertTrue((d / "agy-readonly.json").exists())
            # Uninstall --project removes them cleanly
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "uninstall", "--project", str(proj)],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertFalse((proj / ".claude/skills/run-planner").exists())
            self.assertFalse((proj / ".agents/skills/run-planner").exists())

    def test_uninstall_never_deletes_unowned_data_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            precious = root / "precious"
            precious.mkdir()
            (precious / "important.txt").write_text("keep me", encoding="utf-8")
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNPLAN_USER_HOME": str(fake_home),
                "RUNPLAN_DATA_DIR": str(precious),
            }
            env.pop("RUNPLAN_HOME", None)
            env.pop("RUNPLAN_CACHE", None)
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "uninstall", "--purge"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue((precious / "important.txt").exists())

    def test_project_install_blocks_symlink_escape_and_non_symlink_bin_clobber(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            proj = root / "untrusted"
            outside = root / "outside"
            outside.mkdir()
            secret = outside / "zshrc"
            secret.write_text("original", encoding="utf-8")
            proj.mkdir()
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNPLAN_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            env.pop("RUNPLAN_HOME", None)
            env.pop("RUNPLAN_CACHE", None)
            try:
                os.symlink(outside, proj / ".claude")
                has_symlink = True
            except OSError:
                has_symlink = False
            if has_symlink:
                r = subprocess.run(
                    [sys.executable, str(ROOT / "bin" / "runplan"), "install", "--project", str(proj), "--dev"],
                    env=env, capture_output=True, text=True,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(secret.read_text(encoding="utf-8"), "original")

            # Existing unmanaged file at ~/.local/bin/runplan(.cmd) must not be overwritten
            fake_home2 = root / "home2"
            bdir = fake_home2 / ".local" / "bin"
            bdir.mkdir(parents=True)
            other = bdir / ("runplan.cmd" if os.name == "nt" else "runplan")
            other.write_text("unrelated binary", encoding="utf-8")
            env2 = {**env, "HOME": str(fake_home2), "USERPROFILE": str(fake_home2), "RUNPLAN_USER_HOME": str(fake_home2)}
            r2 = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "install", "--dev"],
                env=env2, capture_output=True, text=True,
            )
            self.assertNotEqual(r2.returncode, 0)
            self.assertEqual(other.read_text(encoding="utf-8"), "unrelated binary")

    def test_update_preserves_dev_mode(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNPLAN_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            env.pop("RUNPLAN_HOME", None)
            env.pop("RUNPLAN_CACHE", None)
            ins = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "install", "--dev", "--all", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            cli_bin = json.loads(ins.stdout)["cli"]["cli_path"]
            r = subprocess.run(
                [cli_bin, "update", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            info = json.loads(r.stdout)
            self.assertEqual(info["cli"]["mode"], "dev")
            if os.name != "nt":
                self.assertEqual(Path(cli_bin).resolve(), (ROOT / "bin" / "runplan").resolve())

    def test_install_dry_run_and_foreign_skill_guard_and_doctor_fixes(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNPLAN_USER_HOME": str(fake_home),
                "PATH": os.path.dirname(sys.executable),
            }
            env.pop("RUNPLAN_HOME", None)
            env.pop("RUNPLAN_CACHE", None)

            # --dry-run must write zero files
            dr = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "install", "--all", "--dry-run", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(dr.stdout)["dry_run"])
            self.assertFalse((fake_home / ".local").exists())
            self.assertFalse((fake_home / ".config").exists())
            self.assertFalse((fake_home / ".claude").exists())

            # Doctor before install prints DOCTOR: WARN and actionable fix: hints
            doc = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "doctor", "--no-probes"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn("DOCTOR: WARN", doc.stdout)
            self.assertIn("fix:", doc.stdout)

            # Pre-existing unmanaged skill directory must be protected unless --force is passed
            foreign = fake_home / ".claude" / "skills" / "run-planner"
            foreign.mkdir(parents=True)
            (foreign / "SKILL.md").write_text("my hand-written skill", encoding="utf-8")
            blocked = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "install", "--cli", "claude", "--dev"],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(blocked.returncode, 0)
            self.assertEqual((foreign / "SKILL.md").read_text(encoding="utf-8"), "my hand-written skill")

            # Passing --force replaces it cleanly
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runplan"), "install", "--cli", "claude", "--dev", "--force"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue((foreign / ".runplan-managed").exists())


if __name__ == "__main__":
    unittest.main()
