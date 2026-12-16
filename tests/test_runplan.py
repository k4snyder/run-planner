import argparse
import contextlib
import datetime as dt
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
TMP = tempfile.mkdtemp()
os.environ["RUNPLAN_USER_HOME"] = TMP
os.environ["RUNPLAN_HOME"] = str(Path(TMP) / "config")
os.environ["RUNPLAN_CACHE"] = str(Path(TMP) / "usage.json")
sys.path.insert(0, str(ROOT / "src"))

from runplan import ASSETS_DIR, cli, goals as goals_mod, install as installer, picks as picks_mod, probes, router  # noqa: E402

EXAMPLE = ASSETS_DIR / "picks.example.ini"
NOW_TS = 1796750000.0  # 2026-12-08 ~12:00 UTC, well before fixture reset timestamps


def fake_probes(claude=None, agy=None, codex=None, grok=None):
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
        "grok": mk(grok, probes.parse_grok_billing, "grok_billing.json", lambda p: json.loads(p.read_text(encoding="utf-8"))),
    }


def manual_grok(picks):
    """The example picks with grok back on a manual budget, as before it had a probe."""
    pools = {n: dict(v) for n, v in picks["pools"].items()}
    pools["grok"]["probe"] = "manual"
    return dict(picks, pools=pools)


def states(picks, budgets=None, installed=None, history=None, now_ts=NOW_TS, goals=None, **kw):
    inst = (lambda _: True) if installed is None else (lambda b: b in installed)
    return probes.pool_states(
        picks, fresh=True, probes=fake_probes(**kw), budgets=budgets or {},
        today=dt.date(2026, 12, 8), installed_fn=inst, history=history or [], now_ts=now_ts,
        goals=goals or {},
    )


def local_at(hour, minute, second=0, days=0):
    """A local clock time on NOW_TS's local date (`days` later) as epoch seconds, so tests hold in any zone."""
    day = dt.datetime.fromtimestamp(NOW_TS).date() + dt.timedelta(days=days)
    return dt.datetime.combine(day, dt.time(hour, minute, second)).timestamp()


def spend(hours=5.0, to=100.0):
    """A spend goal ending `hours` from the fixed test clock."""
    by = NOW_TS + hours * 3600
    return {"mode": "spend", "to": to, "by": goals_mod.iso_utc(by), "by_ts": by, "set": "", "owner_said": ""}


def _running(pid):
    """Whether our process pid still runs; a zombie waiting for its reaper has stopped."""
    if os.name == "nt":  # os.kill(pid, 0) would terminate it there, so ask for its exit code instead
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:  # no such process any more
            return False
        try:
            code = wintypes.DWORD()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:  # gone, or the pid now belongs to someone else
        return False
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(stat) and not stat.startswith("Z")


def _stop(pid):
    """Kill a process a failing test would otherwise leave behind."""
    try:
        os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)  # SIGTERM is TerminateProcess there
    except OSError:
        pass


class GrokBilling(unittest.TestCase):
    CYCLE_END = "2026-12-31T00:00:00Z"  # a billing cycle that ends after the weekly period

    def answer(self, drop=(), **cfg):
        base = json.loads((FIX / "grok_billing.json").read_text(encoding="utf-8"))
        base["config"].update(cfg)
        for key in drop:
            del base["config"][key]
        return base

    def billing(self, drop=(), **cfg):
        return probes.parse_grok_billing(self.answer(drop, **cfg))

    @staticmethod
    def reset(reading):
        return next(iter(reading["details"].values()))[0]["reset"]

    def test_weekly_percent_used_and_reset(self):
        r = self.billing()
        self.assertEqual(r["windows"], {"weekly": 72.5})
        self.assertEqual(r["details"]["weekly"][0]["reset"], "2026-12-14T09:00:00.000000+00:00")
        self.assertEqual(goals_mod.parse_reset(r["details"]["weekly"][0]["reset"], NOW_TS),
                         dt.datetime(2026, 12, 14, 9, 0, 0, tzinfo=dt.timezone.utc).timestamp())

    def test_the_example_pool_is_probed(self):
        st = states(picks_mod.load_picks(EXAMPLE))
        self.assertEqual(st["grok"]["left"], 72.5)
        self.assertEqual(st["grok"]["source"], "grok")

    def test_period_labels(self):
        self.assertEqual(self.billing(currentPeriod={"type": "USAGE_PERIOD_TYPE_MONTHLY", "end": ""})["windows"],
                         {"monthly": 72.5})
        self.assertEqual(self.billing(currentPeriod={"type": "USAGE_PERIOD_TYPE_FORTNIGHT"})["windows"],
                         {"fortnight": 72.5})
        for unnamed in ({"type": "USAGE_PERIOD_TYPE_UNSPECIFIED"}, {"type": ""}, {"type": None}, {"type": 3}, {}):
            self.assertEqual(self.billing(currentPeriod=unnamed)["windows"], {"plan": 72.5}, msg=unnamed)
        self.assertEqual(self.billing(creditUsagePercent=0)["windows"], {"weekly": 100.0})
        self.assertEqual(self.billing(creditUsagePercent=130.0)["windows"], {"weekly": 0.0})

    def test_the_billing_cycle_end_is_the_reset_only_without_a_period(self):
        weekly = {"type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2026-12-07T09:00:00Z"}
        self.assertEqual(self.reset(self.billing(currentPeriod=weekly, billingPeriodEnd=self.CYCLE_END)), "")
        self.assertEqual(self.reset(self.billing(currentPeriod=dict(weekly, end=None), billingPeriodEnd=self.CYCLE_END)), "")
        self.assertEqual(self.reset(self.billing(currentPeriod=dict(weekly, end=1796900000))), "")
        self.assertEqual(self.reset(self.billing(currentPeriod="weekly", billingPeriodEnd=self.CYCLE_END)), "")
        for no_period in (self.billing(currentPeriod=None, billingPeriodEnd=self.CYCLE_END),
                          self.billing(drop=("currentPeriod",), billingPeriodEnd=self.CYCLE_END)):
            self.assertEqual(no_period["windows"], {"plan": 72.5})
            self.assertEqual(self.reset(no_period), self.CYCLE_END)
        self.assertEqual(self.reset(self.billing(drop=("currentPeriod", "billingPeriodEnd"))), "")
        # An unknown reset gives `goal spend --by reset` and the pace nothing to go on, rather than the cycle's end.
        st = states(picks_mod.load_picks(EXAMPLE), grok=self.answer(currentPeriod=weekly, billingPeriodEnd=self.CYCLE_END))
        self.assertEqual(st["grok"]["left"], 72.5)
        self.assertIsNone(st["grok"]["windows"][0]["reset_ts"])
        self.assertIsNone(probes.binding_reset(st["grok"]))

    def test_on_demand_spend_and_negative_percents_are_unknown(self):
        # The on-demand cap is pay-as-you-go money, not the plan: cap 200 with 0 used is not 100% left.
        for cfg in (dict(creditUsagePercent=None, onDemandCap={"val": 200}, onDemandUsed={"val": 0}),
                    dict(creditUsagePercent=None, onDemandCap={"val": 200}, onDemandUsed={"val": 50}),
                    dict(creditUsagePercent=-5.0), dict(creditUsagePercent={"val": -0.5})):
            with self.assertRaisesRegex(ValueError, "no usage percent", msg=cfg):
                self.billing(**cfg)
        with self.assertRaisesRegex(ValueError, "no usage percent"):
            self.billing(drop=("creditUsagePercent",))

    def test_no_percent_is_unknown_not_full(self):
        for bad in (dict(creditUsagePercent=None), dict(creditUsagePercent=float("nan")),
                    dict(creditUsagePercent="16"), dict(creditUsagePercent=True)):
            with self.assertRaises(ValueError, msg=bad):
                self.billing(**bad)
        for bad in (None, {}, {"config": None}, []):
            with self.assertRaises(ValueError):
                probes.parse_grok_billing(bad)
        st = states(picks_mod.load_picks(EXAMPLE), grok=ValueError("grok billing gave no usage percent"))
        self.assertIsNone(st["grok"]["left"])
        self.assertIn("failed", st["grok"]["warn"])

    def test_probe_asks_for_billing_and_reads_errors(self):
        seen = []
        def fake(argv, msgs, want_id, timeout, what, env=None):
            seen.append((argv[1:], [m["method"] for m in msgs], want_id, what, env))
            return {"id": 2, "result": json.loads((FIX / "grok_billing.json").read_text(encoding="utf-8"))}
        with mock.patch.object(probes, "_jsonrpc_stdio", fake):
            self.assertEqual(probes.probe_grok()["windows"], {"weekly": 72.5})
        [(args, methods, want_id, what, env)] = seen
        self.assertEqual((args, methods, want_id, what),
                         (["agent", "--no-leader", "stdio"], ["initialize", "_x.ai/billing"], 2, "grok agent stdio"))
        self.assertEqual(env["GROK_DISABLE_AUTOUPDATER"], "1")
        self.assertTrue(set(os.environ) <= set(env))  # the rest of the environment is passed on
        for err, text in (({"code": -32601, "message": "Method not found"}, "update grok"),
                          ({"code": -32000, "message": "not signed in"}, "not signed in")):
            with mock.patch.object(probes, "_jsonrpc_stdio", lambda *a, **k: {"id": 2, "error": err}):
                with self.assertRaisesRegex(RuntimeError, text):
                    probes.probe_grok()

    def test_a_grok_that_stops_at_once_shows_why(self):
        real = probes._jsonrpc_stdio
        stops = (
            # A grok from before --no-leader: clap's usage error, which ends with a pointer to --help.
            ("error: unexpected argument '--no-leader' found\n\nUsage: grok agent [OPTIONS] [COMMAND]\n\n"
             "For more information, try '--help'.\n", 2,
             "grok agent stdio exited without an answer: error: unexpected argument '--no-leader' found; "
             "update grok or set a manual budget"),
            # A current grok that cannot start: its own reason, not a guess that it is too old.
            ("error: failed to parse config.toml\n", 1,
             "grok agent stdio exited without an answer: error: failed to parse config.toml; or set a manual budget"),
            ("", 1, "grok agent stdio exited without an answer or an error message; "
                    "check that `grok --version` works, or set a manual budget"),
        )
        for stderr, code, expected in stops:
            def grok(argv, *a, **k):
                child = f"import sys; sys.stderr.write({stderr!r}); sys.exit({code})"
                return real([sys.executable, "-c", child], *a, **k)
            t0 = time.monotonic()
            with mock.patch.object(probes, "_jsonrpc_stdio", grok):
                with self.assertRaises(RuntimeError) as cm:
                    probes.probe_grok()
            self.assertEqual(str(cm.exception), expected)
            self.assertLess(time.monotonic() - t0, 10)  # not the 20 s timeout

    def test_the_docs_name_the_command_the_probe_runs(self):
        cmd = "grok agent --no-leader stdio"  # the argv test_probe_asks_for_billing_and_reads_errors pins
        for doc in (ROOT / "README.md", EXAMPLE, ROOT / "docs" / "COMPATIBILITY.md"):
            text = doc.read_text(encoding="utf-8")
            self.assertIn(cmd, text, doc.name)
            self.assertNotIn("grok agent stdio", text, doc.name)


class StdioServer(unittest.TestCase):
    """The JSON-RPC stdio exchange the codex and grok probes share, against small Python servers."""
    ASK = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"}]

    def rpc(self, code, timeout=20, msgs=None, want_id=1, what="test server"):
        return probes._jsonrpc_stdio([sys.executable, "-c", code], msgs or self.ASK, want_id, timeout, what)

    def test_returns_the_wanted_reply(self):
        server = (
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    m = json.loads(line)\n"
            "    if 'id' not in m: continue\n"
            "    print('not json', flush=True)\n"
            "    print(json.dumps({'id': m['id'], 'result': {'echo': m['method']}}), flush=True)\n"
        )
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"}, {"jsonrpc": "2.0", "method": "note"},
                {"jsonrpc": "2.0", "id": 2, "method": "ask"}]
        self.assertEqual(self.rpc(server, msgs=msgs, want_id=2)["result"], {"echo": "ask"})

    def test_a_silent_server_times_out(self):
        with self.assertRaisesRegex(TimeoutError, "silent server gave no answer in 1s"):
            self.rpc("import sys; sys.stdin.read()", timeout=1, what="silent server")

    def test_a_server_that_ignores_end_of_input_is_stopped_at_the_timeout(self):
        t0 = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, "gave no answer in 1s"):
            self.rpc("import sys, time; sys.stdin.read(); time.sleep(60)", timeout=1)
        # Waiting for the server to end would take a minute; slow runners get plenty of room.
        self.assertLess(time.monotonic() - t0, 1 + 5)

    def test_a_server_that_exits_at_once_is_reported_at_once(self):
        t0 = time.monotonic()
        with self.assertRaisesRegex(EOFError, "test server exited without an answer") as cm:
            self.rpc("import sys; sys.exit(2)", timeout=30)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual((str(cm.exception), cm.exception.stderr), ("test server exited without an answer", []))

    def test_a_server_that_exits_at_once_says_why(self):
        # Its stderr is read: the reason is the last line that mentions an error, not the "try --help" after it.
        server = ("import sys\n"
                  "print('loading config', file=sys.stderr)\n"
                  "print('error: failed to parse config.toml', file=sys.stderr)\n"
                  "print(file=sys.stderr)\n"
                  "print(\"For more information, try '--help'.\", file=sys.stderr)\n"
                  "sys.exit(1)\n")
        with self.assertRaises(EOFError) as cm:
            self.rpc(server, timeout=30)
        self.assertEqual(str(cm.exception), "test server exited without an answer: error: failed to parse config.toml")
        self.assertEqual(cm.exception.stderr, ["loading config", "error: failed to parse config.toml",
                                               "For more information, try '--help'."])
        with self.assertRaises(EOFError) as cm:
            self.rpc("import sys; sys.exit('no such account')", timeout=30)  # no error word: the last line
        self.assertEqual(str(cm.exception), "test server exited without an answer: no such account")

    def test_a_chatty_server_is_drained_and_only_its_last_lines_are_kept(self):
        # Megabytes of stderr, more than a pipe holds: an undrained pipe would stall the server until the timeout.
        chatter = "for i in range(20000): print('log line', i, 'x' * 100, file=sys.stderr)\n"
        answer = ("import json, sys\n" + chatter +
                  "sys.stdin.readline()\n"
                  "print(json.dumps({'id': 1, 'result': 'ok'}), flush=True)\n")
        self.assertEqual(self.rpc(answer, timeout=20)["result"], "ok")
        exits = "import sys\n" + chatter + "print('fatal: ' + 'y' * 1000, file=sys.stderr)\nsys.exit(1)\n"
        with self.assertRaises(EOFError) as cm:
            self.rpc(exits, timeout=20)
        said = cm.exception.stderr
        self.assertEqual((len(said), said[-2]), (20, "log line 19999 " + "x" * 100))
        self.assertEqual(said[-1], ("fatal: " + "y" * 1000)[:300])
        self.assertTrue(str(cm.exception).endswith(said[-1]))

    def test_a_server_that_answered_may_finish_shutting_down(self):
        # grok needs about 0.7 s after end of input to shut down cleanly; a kill at once would cut that off.
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "shut-down"
            server = (
                "import json, sys, time\n"
                "sys.stdin.readline()\n"
                "print(json.dumps({'id': 1, 'result': {}}), flush=True)\n"
                "sys.stdin.read()\n"
                "time.sleep(0.3)\n"
                f"open({str(marker)!r}, 'w').close()\n"
            )
            t0 = time.monotonic()
            self.rpc(server)
            took = time.monotonic() - t0
            self.assertTrue(marker.exists(), "the server was killed before it finished shutting down")
        self.assertLess(took, 1.5 + 3)  # the wait ends when the server does; slow runners get room

    def test_what_the_server_started_is_stopped_too(self):
        # Like the npm grok, a wrapper whose real process shares its output; this one also ignores end of input.
        # On Windows npm's grok.cmd runs node, which runs the real binary: only taskkill /T reaches them, and
        # only the process group does on POSIX. Killing just the server would leave its child running.
        server = (
            "import json, subprocess, sys, time\n"
            "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stdin.readline()\n"
            "print(json.dumps({'id': 1, 'result': {'pid': kid.pid}}), flush=True)\n"
            "sys.stdin.read()\n"
            "time.sleep(60)\n"
        )
        t0 = time.monotonic()
        pid = self.rpc(server)["result"]["pid"]
        self.assertLess(time.monotonic() - t0, 15)
        deadline = time.monotonic() + 10
        while _running(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        alive = _running(pid)
        if alive:  # do not leave it behind when this fails
            _stop(pid)
        self.assertFalse(alive, "the server's child outlived the call")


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

    def test_probe_asks_for_rate_limits_and_reads_errors(self):
        seen = []
        def fake(argv, msgs, want_id, timeout, what, env=None):
            seen.append((argv[1:], [(m.get("id"), m["method"]) for m in msgs], want_id, what, env))
            return {"id": 2, "result": json.loads((FIX / "codex_limits.json").read_text(encoding="utf-8"))}
        with mock.patch.object(probes, "_jsonrpc_stdio", fake):
            r = probes.probe_codex()
        self.assertEqual((r["windows"], r["credits"]), ({"5h": 100.0, "weekly": 0.0}, 12500.0))
        self.assertIn("credits", r["note"])
        self.assertEqual(seen, [(["app-server"],
                                 [(1, "initialize"), (None, "initialized"), (2, "account/rateLimits/read")],
                                 2, "codex app-server", None)])
        for err, text in (({"code": -32000, "message": "not logged in"}, "not logged in"), ({}, "codex error")):
            with mock.patch.object(probes, "_jsonrpc_stdio", lambda *a, **k: {"id": 2, "error": err}):
                with self.assertRaisesRegex(RuntimeError, text):
                    probes.probe_codex()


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

    def test_claude_probe_runs_quietly(self):
        seen = []
        def run(argv, **kw):
            seen.append((argv, kw))
            answer = {"type": "result", "result": (FIX / "claude_usage.txt").read_text(encoding="utf-8")}
            return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")
        with mock.patch.object(probes.shutil, "which", lambda b, *a, **k: "/bin/claude" if b == "claude" else None), \
                mock.patch.object(probes.subprocess, "run", run):
            self.assertEqual(probes.probe_claude()["windows"], {"all models": 79.0, "Fable": 92.0})
        [(argv, kw)] = seen
        # No saved session, none of the user's MCP servers, none of their hooks.
        self.assertEqual(argv, ["/bin/claude", "-p", "/usage", "--output-format", "json", "--no-session-persistence",
                                "--strict-mcp-config", "--settings", '{"disableAllHooks":true}'])
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"disableAllHooks": True})
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        cmd = shlex.join(["claude"] + argv[1:])
        self.assertIn(cmd, (ROOT / "docs" / "COMPATIBILITY.md").read_text(encoding="utf-8"))

    def test_claude_probe_says_why_it_stopped(self):
        def stops_with(err):
            return lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", err)

        with mock.patch.object(probes.shutil, "which", lambda b, *a, **k: "/bin/claude" if b == "claude" else None):
            # An older claude stops at the first flag it does not know: updating it is the answer.
            with mock.patch.object(probes.subprocess, "run", stops_with("error: unknown option '--no-session-persistence'\n")), \
                    self.assertRaises(RuntimeError) as e:
                probes.probe_claude()
            self.assertIn("unknown option '--no-session-persistence'", str(e.exception))
            self.assertIn("update Claude Code", str(e.exception))
            # Any other failure is shown in claude's own words, with no guess.
            with mock.patch.object(probes.subprocess, "run", stops_with("Starting\nError: Invalid API key · Please run /login\n")), \
                    self.assertRaises(RuntimeError) as e:
                probes.probe_claude()
            self.assertIn("Invalid API key", str(e.exception))
            self.assertNotIn("update Claude Code", str(e.exception))
            with mock.patch.object(probes.subprocess, "run", stops_with("")), self.assertRaises(RuntimeError) as e:
                probes.probe_claude()
            self.assertEqual(str(e.exception), "claude /usage exited 1")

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
        manual = manual_grok(self.picks)
        st = states(manual, budgets={"grok": {"left": "10", "set_on": "2026-12-08"}})
        self.assertEqual(st["grok"]["left"], 10.0)
        picks = dict(manual, roles={"x": ["grok", "opus"]})
        self.assertEqual(router.route("x", picks, st)["model"], "opus")

    def test_stale_budget_warns(self):
        st = states(manual_grok(self.picks), budgets={"grok": {"left": "80", "set_on": "2026-11-01"}})
        self.assertIn("days old", st["grok"]["warn"])

    def test_no_budget_is_unknown_but_allowed(self):
        manual = manual_grok(self.picks)
        st = states(manual)
        self.assertIsNone(st["grok"]["left"])
        picks = dict(manual, roles={"x": ["grok"]})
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


class Goals(unittest.TestCase):
    def setUp(self):
        self.picks = picks_mod.load_picks(EXAMPLE)
        self.addCleanup(lambda: goals_mod.goals_path().unlink() if goals_mod.goals_path().exists() else None)

    def hist(self, left, ago=3600, pool="claude"):
        return [{"ts": NOW_TS - ago, "pools": {pool: {"left": left, "credits": None}}}]

    def test_deadline_forms(self):
        self.assertEqual(goals_mod.parse_by("+6h", NOW_TS), NOW_TS + 21600)
        self.assertEqual(goals_mod.parse_by("+1d 30m", NOW_TS), NOW_TS + 88200)
        self.assertEqual(goals_mod.parse_by("+1h30m", NOW_TS), NOW_TS + 5400)   # units may run together
        self.assertEqual(goals_mod.parse_by("+1d6h", NOW_TS), NOW_TS + 108000)
        self.assertEqual(goals_mod.parse_by("+1.5h", NOW_TS), NOW_TS + 5400)
        self.assertEqual(goals_mod.parse_by(goals_mod.iso_utc(NOW_TS + 7200), NOW_TS), NOW_TS + 7200)
        self.assertEqual(goals_mod.parse_by("reset", NOW_TS, NOW_TS + 900.0), NOW_TS + 900.0)
        nxt = dt.datetime.fromtimestamp(NOW_TS) + dt.timedelta(hours=1)
        got = goals_mod.parse_by(f"{nxt.hour:02d}:{nxt.minute:02d}", NOW_TS)
        self.assertTrue(NOW_TS < got <= NOW_TS + 3600)
        earlier = dt.datetime.fromtimestamp(NOW_TS) - dt.timedelta(hours=1)  # already past today: tomorrow
        got = goals_mod.parse_by(f"{earlier.hour:02d}:{earlier.minute:02d}", NOW_TS)
        self.assertTrue(NOW_TS + 22 * 3600 < got <= NOW_TS + 24 * 3600)
        for bad in ("soon", "25:00", "+0h", "6h", ""):
            with self.assertRaises(ValueError):
                goals_mod.parse_by(bad, NOW_TS)
        with self.assertRaises(ValueError):
            goals_mod.parse_by("reset", NOW_TS)

    def test_reset_text_forms(self):
        self.assertEqual(goals_mod.parse_reset(1796757534, NOW_TS), 1796757534.0)
        self.assertEqual(goals_mod.parse_reset(goals_mod.iso_utc(NOW_TS + 60), NOW_TS), NOW_TS + 60)
        self.assertEqual(goals_mod.parse_reset("resets in 5h 9m", NOW_TS), NOW_TS + 18540)
        self.assertEqual(goals_mod.parse_reset("resets in 5h9m", NOW_TS), NOW_TS + 18540)
        self.assertEqual(goals_mod.parse_reset("resets in 2h 30min", NOW_TS), NOW_TS + 9000)
        self.assertEqual(goals_mod.parse_reset("resets in 6 days 22 hours", NOW_TS), NOW_TS + 597600)
        day = dt.datetime.fromtimestamp(goals_mod.parse_reset("resets Dec 13 at 10pm", NOW_TS))
        self.assertEqual((day.month, day.day, day.hour, day.minute), (12, 13, 22, 0))
        hour = goals_mod.parse_reset("resets 4:30pm", NOW_TS)
        self.assertTrue(NOW_TS < hour <= NOW_TS + 86400)
        self.assertEqual((dt.datetime.fromtimestamp(hour).hour, dt.datetime.fromtimestamp(hour).minute), (16, 30))
        for unknown in (None, "", "soon", 0, True, "resets Foo 99 at 10pm", "resets in 2 months",
                        float("inf"), float("nan"), 10 ** 400):
            self.assertIsNone(goals_mod.parse_reset(unknown, NOW_TS))
        wins = states(self.picks)["claude"]["windows"]
        self.assertTrue(NOW_TS < wins[0]["reset_ts"] < NOW_TS + 8 * 86400)

    def test_goal_file_round_trip_expiry_and_bad_input(self):
        self.assertEqual(goals_mod.load_goals(NOW_TS), {})
        goals_mod.set_spend({"claude": NOW_TS + 3600, "codex": NOW_TS + 7200}, to=90, owner_said="use it\n all", now=NOW_TS)
        got = goals_mod.load_goals(NOW_TS)
        self.assertEqual((got["claude"]["to"], got["claude"]["by_ts"], got["claude"]["owner_said"]),
                         (90.0, NOW_TS + 3600, "use it all"))
        self.assertEqual(list(goals_mod.load_goals(NOW_TS + 3601)), ["codex"])  # claude's deadline passed
        goals_mod.set_spend({"gemini": NOW_TS + 9000}, now=NOW_TS + 3601)     # a write drops the expired one
        self.assertNotIn("[claude]", goals_mod.goals_path().read_text(encoding="utf-8"))
        self.assertEqual(goals_mod.clear_goals(["codex", "grok"]), ["codex"])
        self.assertEqual(list(goals_mod.load_goals(NOW_TS + 3601)), ["gemini"])
        for bad_to in (0, 101, float("nan")):
            with self.assertRaises(ValueError):
                goals_mod.set_spend({"claude": NOW_TS + 60}, to=bad_to, now=NOW_TS)
        with self.assertRaises(ValueError):
            goals_mod.set_spend({"claude": NOW_TS - 1}, now=NOW_TS)
        goals_mod.goals_path().write_text("[claude]\nmode = spend\nto = lots\nby = whenever\n[x\n", encoding="utf-8")
        self.assertEqual(goals_mod.load_goals(NOW_TS), {})  # an unreadable file is no goal, never a crash
        # A hand-written [DEFAULT] is one more section: it never turns other pools into spend goals.
        goals_mod.goals_path().write_text(
            f"[DEFAULT]\nmode = spend\nby = {goals_mod.iso_utc(NOW_TS + 60)}\n[claude]\n", encoding="utf-8")
        self.assertEqual(list(goals_mod.load_goals(NOW_TS)), ["DEFAULT"])
        goals_mod.set_spend({"DEFAULT": NOW_TS + 120}, now=NOW_TS)  # and a pool may even be called that
        self.assertEqual(goals_mod.load_goals(NOW_TS)["DEFAULT"]["by_ts"], NOW_TS + 120)

    def test_spend_goal_is_judged_against_the_rate_it_needs(self):
        goals = {"claude": spend(hours=5)}  # 79% left to use in 5 hours: needs 15.8 %/hr
        behind = states(self.picks, goals=goals, history=self.hist(81.0))["claude"]
        self.assertEqual(behind["pace"], "burn ~2.0 %/hr over 1h, needs ~15.8 %/hr -> ~69% unused at the deadline")
        self.assertEqual((behind["goal"]["status"], behind["goal"]["unused"], behind["goal"]["needed_hr"]),
                         ("behind", 69.0, 15.8))
        early = states(self.picks, goals=goals, history=self.hist(99.0))["claude"]
        self.assertEqual(early["pace"], "burn ~20.0 %/hr over 1h, needs ~15.8 %/hr -> reaches it ~1h early")
        self.assertEqual(early["goal"]["status"], "early")
        on_pace = states(self.picks, goals=goals, history=self.hist(95.0))["claude"]
        self.assertEqual(on_pace["pace"], "burn ~16.0 %/hr over 1h, needs ~15.8 %/hr -> on pace")
        stalled = states(self.picks, goals=goals, history=self.hist(79.0))["claude"]
        self.assertEqual(stalled["pace"], "no burn over 1h, needs ~15.8 %/hr -> ~79% unused at the deadline")
        fresh = states(self.picks, goals=goals)["claude"]
        self.assertEqual((fresh["pace"], fresh["goal"]["status"]), ("needs ~15.8 %/hr (no burn measured yet)", "unknown"))
        # A goal that leaves some in hand, and pools without a goal.
        partial = states(self.picks, goals={"claude": spend(hours=5, to=90)})
        self.assertEqual(partial["claude"]["goal"]["to_spend"], 69.0)
        self.assertIsNone(partial["gemini"]["goal"])
        self.assertIn("goal: 100% used by", "\n".join(cli.usage_lines(self.picks, {"claude": behind})))

    def test_slow_goal_is_judged_over_a_longer_stretch(self):
        # 79% to use in 79 hours is 1 %/hr: one quiet hour says little, so five hours are measured.
        goals = {"claude": spend(hours=79)}
        hist = self.hist(84.0, ago=18000) + self.hist(79.0, ago=3600)
        st = states(self.picks, goals=goals, history=hist)["claude"]
        self.assertEqual(st["pace"], "burn ~1.0 %/hr over 5h, needs ~1.0 %/hr -> on pace")

    def test_reached_goal_and_expired_goal_fall_back(self):
        used_up = "Current week (all models): 100% used"
        st = states(self.picks, claude=used_up, goals={"claude": spend()})
        self.assertEqual(st["claude"]["goal"]["status"], "reached")
        self.assertIn("(reached)", "\n".join(cli.usage_lines(self.picks, st)))
        self.assertEqual(router.route("bulk", self.picks, st)["model"], None)
        past = dict(spend(), by_ts=NOW_TS - 1)
        self.assertIsNone(states(self.picks, goals={"claude": past})["claude"]["goal"])

    def test_routing_under_a_spend_goal(self):
        low = "Current week (all models): 90% used\nCurrent week (Fable): 0% used"
        saving = states(self.picks, claude=low)
        self.assertIsNone(router.route("bulk", self.picks, saving)["model"])  # 10% left is under the 15% reserve
        spending = states(self.picks, claude=low, goals={"claude": spend(), "claude-fable": spend()})
        r = router.route("bulk", self.picks, spending)
        self.assertEqual(r["model"], "opus")
        self.assertTrue(r["why"].startswith("10% left, spend goal by "), r["why"])
        self.assertEqual(router.route("design-review", self.picks, spending)["model"], "fable")
        # A goal that keeps 5% in hand still asks a heavy model for 5% x weight.
        keep5 = states(self.picks, claude=low, goals={"claude-fable": spend(to=95)})
        r = router.route("design-review", self.picks, keep5)
        self.assertEqual((r["model"], r["skipped"][0]), (None, ("fable", "10% left, needs 15%")))
        # A goal is never stricter than save: past a 50% target the pool falls back to its reserve.
        half = "Current week (all models): 60% used\nCurrent week (Fable): 0% used"
        for goals in ({}, {"claude": spend(to=50)}):
            self.assertEqual(router.route("bulk", self.picks, states(self.picks, claude=half, goals=goals))["model"], "opus")
        # Bought credits keep their floor: a spend goal on the plan does not spend them down.
        few = json.loads((FIX / "codex_limits.json").read_text())
        few["rateLimits"]["credits"]["balance"] = "1500"
        for goals in ({}, {"codex": spend()}):
            r = router.route("audit", self.picks, states(self.picks, codex=few, goals=goals))
            self.assertEqual((r["model"], r["skipped"][0][0]), ("sol", "astra"))

    def args(self, **kw):
        base = dict(pool=None, mode=None, by=None, to=100.0, owner_said="", json=False, fresh=False)
        return argparse.Namespace(**{**base, **kw})

    def run_goal(self, now=NOW_TS, **kw):
        out = io.StringIO()
        call = {k: kw.pop(k) for k in ("isatty", "ask", "states_fn") if k in kw}
        call.setdefault("states_fn", lambda picks, fresh=False: {})  # never the live probes
        with contextlib.redirect_stdout(out):
            code = cli.run_goal(self.args(**kw), self.picks, now=now, **call)
        return code, out.getvalue()

    def test_only_the_owner_declares_a_spend_goal(self):
        with self.assertRaises(SystemExit) as refused:
            self.run_goal(pool="claude", mode="spend", by="+6h", isatty=False)
        self.assertIn("--owner-said", str(refused.exception))
        self.assertEqual(goals_mod.load_goals(NOW_TS), {})
        code, out = self.run_goal(pool="claude", mode="spend", by="+6h", isatty=True, ask=lambda _: "n")
        self.assertEqual((code, out.strip()), (1, "goal: not changed"))  # a refusal is not a success
        self.assertEqual(goals_mod.load_goals(NOW_TS), {})
        asked = []
        code, out = self.run_goal(pool="claude", mode="spend", by="+6h", isatty=True, ask=lambda q: asked.append(q) or "y")
        self.assertIn("Declare a spend goal (claude to 100% used by", asked[0])
        self.assertEqual(goals_mod.load_goals(NOW_TS)["claude"]["by_ts"], NOW_TS + 21600)
        code, out = self.run_goal(pool="codex,gemini", mode="spend", by="+2h", to=80.0,
                                  owner_said="burn these two down", isatty=False)
        self.assertIn("codex: spend to 80% used by", out)
        self.assertEqual(sorted(goals_mod.load_goals(NOW_TS)), ["claude", "codex", "gemini"])
        code, out = self.run_goal()
        self.assertIn('- codex: spend to 80% used by', out)
        self.assertIn('owner said: "burn these two down"', out)
        self.assertIn("- grok: save (keep 15% in reserve)", out)
        code, out = self.run_goal(pool="all", mode="save")
        self.assertIn("grok: save (keep 15% in reserve), as before", out)
        self.assertEqual(goals_mod.load_goals(NOW_TS), {})

    def test_reset_deadline_comes_from_the_tightest_window(self):
        fake = lambda picks, fresh=False: {
            "gemini": {"windows": [{"left": 90.0, "reset_ts": NOW_TS + 400000}, {"left": 40.0, "reset_ts": NOW_TS + 7000}]},
            "grok": {"windows": []},
        }
        self.run_goal(pool="gemini", mode="spend", owner_said="use the short window", states_fn=fake)
        self.assertEqual(goals_mod.load_goals(NOW_TS)["gemini"]["by_ts"], NOW_TS + 7000)
        for bad in (dict(pool="grok", mode="spend", owner_said="x", states_fn=fake),
                    dict(pool="nope", mode="spend", by="+1h", owner_said="x"),
                    dict(pool="claude", mode="spend", by="+1h", to=120.0, owner_said="x")):
            with self.assertRaises(SystemExit):
                self.run_goal(**bad)

    def test_a_goal_is_about_the_window_now_open(self):
        fake = lambda picks, fresh=False: {
            "claude": {"windows": [{"left": 60.0, "reset_ts": NOW_TS + 7000}]},
            "codex": {"windows": [{"left": 90.0, "reset_ts": NOW_TS + 500000}]},
            "gemini": {"windows": [{"left": 50.0, "reset_ts": NOW_TS - 5}]},  # a reset already past is unknown
            "grok": {"windows": []},
        }
        # A deadline past the reset ends at the reset, and says so.
        code, out = self.run_goal(pool="claude", mode="spend", by="+3d", owner_said="use it", states_fn=fake)
        self.assertEqual(goals_mod.load_goals(NOW_TS)["claude"]["by_ts"], NOW_TS + 7000)
        self.assertIn("before that deadline, so the goal ends at the reset", out)
        # A deadline well before the reset is kept, with the reset shown to the owner before they agree.
        asked = []
        self.run_goal(pool="codex", mode="spend", by="+2h", isatty=True, states_fn=fake,
                      ask=lambda q: asked.append(q) or "y")
        self.assertIn("its window does not reset until", asked[0])
        self.assertEqual(goals_mod.load_goals(NOW_TS)["codex"]["by_ts"], NOW_TS + 7200)
        # `all` to the reset skips pools with no reset known instead of failing the lot.
        goals_mod.clear_goals(["claude", "codex"])
        code, out = self.run_goal(pool="all", mode="spend", owner_said="use everything", states_fn=fake)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(goals_mod.load_goals(NOW_TS)), ["claude", "codex"])
        for skipped in ("claude-fable", "gemini", "grok"):
            self.assertIn(f"goal: skipped {skipped} (no reset time is known", out)

    def test_deadline_takes_the_unit_spellings_reset_text_takes(self):
        for good, secs in (("+1hr", 3600), ("+90min", 5400), ("+2 hours", 7200), ("+1d 6hrs", 108000),
                           ("+1 week", 604800), ("+90MIN", 5400), ("+2 Days", 172800), ("+1H30M", 5400)):
            self.assertEqual(goals_mod.parse_by(good, NOW_TS), NOW_TS + secs, good)
        for bad in ("+1h30", "+h", "+0m", "+1x", "6h", "", "+2 months"):
            with self.assertRaises(ValueError, msg=bad):
                goals_mod.parse_by(bad, NOW_TS)

    def test_clock_times_with_am_pm_noon_and_midnight(self):
        evening = local_at(20, 11)
        for want, forms in ((local_at(23, 30), ("11:30pm", "11:30 PM", "11:30 p.m.", "11:30P.M", "23:30")),
                            (local_at(0, 0, days=1), ("12am", "12 AM", "12a.m.", "12:00am", "midnight", "Midnight", "00:00")),
                            (local_at(1, 0, days=1), ("1am", "01am", "1 am.")),
                            (local_at(9, 5, days=1), ("9:05am", "9:05 a.m.", "09:05")),
                            (local_at(12, 0, days=1), ("12pm", "12 p.m.", "12:00PM", "noon", "NOON", "12:00"))):
            for form in forms:
                self.assertEqual(goals_mod.parse_by(form, evening), want, form)

    def test_a_clock_time_is_the_next_one_just_before_and_after_it(self):
        for form in ("12am", "midnight", "00:00"):
            self.assertEqual(goals_mod.parse_by(form, local_at(23, 59)), local_at(0, 0, days=1), form)
            self.assertEqual(goals_mod.parse_by(form, local_at(23, 59, 59)), local_at(0, 0, days=1), form)
            self.assertEqual(goals_mod.parse_by(form, local_at(0, 0, days=1)), local_at(0, 0, days=2), form)
            self.assertEqual(goals_mod.parse_by(form, local_at(0, 1, days=1)), local_at(0, 0, days=2), form)
        for form in ("12pm", "noon", "12:00"):
            self.assertEqual(goals_mod.parse_by(form, local_at(11, 59)), local_at(12, 0), form)
            self.assertEqual(goals_mod.parse_by(form, local_at(12, 0, 1)), local_at(12, 0, days=1), form)
        self.assertEqual(goals_mod.parse_by("11:30pm", local_at(23, 29)), local_at(23, 30))
        self.assertEqual(goals_mod.parse_by("11:30pm", local_at(23, 31)), local_at(23, 30, days=1))

    def _in_new_york(self):
        """Run the rest of this test in America/New_York (POSIX only); the old zone comes back afterwards."""
        old_tz = os.environ.get("TZ")

        def restore_tz():
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()
        self.addCleanup(restore_tz)  # registered before the change, so a failed check still restores the zone
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        if time.tzname != ("EST", "EDT"):
            self.skipTest("no America/New_York zone data")

    @unittest.skipUnless(hasattr(time, "tzset"), "time.tzset is POSIX-only")
    def test_a_time_in_the_skipped_dst_hour_is_tomorrows_once_that_hour_has_passed(self):
        self._in_new_york()

        def utc(*when):
            return dt.datetime(*when, tzinfo=dt.timezone.utc).timestamp()
        # On 2027-03-14 the clocks jump from 02:00 EST to 03:00 EDT: 02:30 never shows on the wall.
        after_gap = utc(2027, 3, 14, 7, 10)  # 03:10 EDT, so 02:30 has passed today
        for form in ("2:30am", "02:30"):
            got = goals_mod.parse_by(form, after_gap)
            self.assertEqual(got, utc(2027, 3, 15, 6, 30), form)  # 2027-03-15 02:30 EDT
            self.assertEqual(time.localtime(got)[:5], (2027, 3, 15, 2, 30), form)
        before_gap = utc(2027, 3, 14, 6, 50)  # 01:50 EST: 02:30 is still ahead tonight, and lands an hour later
        for form in ("2:30am", "02:30"):
            self.assertEqual(goals_mod.parse_by(form, before_gap), utc(2027, 3, 14, 7, 30), form)  # 03:30 EDT

    @unittest.skipUnless(hasattr(time, "tzset"), "time.tzset is POSIX-only")
    def test_a_time_in_the_repeated_dst_hour_is_its_next_reading_on_the_wall(self):
        self._in_new_york()

        def utc(*when):
            return dt.datetime(*when, tzinfo=dt.timezone.utc).timestamp()
        # On 2027-11-07 the clocks fall back from 02:00 EDT to 01:00 EST: 01:00 to 01:59 shows twice.
        first_pass = utc(2027, 11, 7, 5, 29)  # 01:29 EDT
        for form in ("1:15am", "01:15"):  # passed once, but the wall shows it again in 46 minutes
            self.assertEqual(goals_mod.parse_by(form, first_pass), utc(2027, 11, 7, 6, 15), form)  # 01:15 EST
        for form in ("1:45am", "01:45"):  # still ahead: its first reading
            self.assertEqual(goals_mod.parse_by(form, first_pass), utc(2027, 11, 7, 5, 45), form)  # 01:45 EDT
        second_pass = utc(2027, 11, 7, 6, 29)  # 01:29 EST: 01:15 has now shown twice
        for form in ("1:15am", "01:15"):
            self.assertEqual(goals_mod.parse_by(form, second_pass), utc(2027, 11, 8, 6, 15), form)  # Mon 01:15 EST
        for form in ("1:45am", "01:45"):
            self.assertEqual(goals_mod.parse_by(form, second_pass), utc(2027, 11, 7, 6, 45), form)  # 01:45 EST

    def test_anything_else_is_refused_with_the_forms_that_work(self):
        for bad in ("13pm", "0am", "12:60pm", "24:00", "tonight", "12 noon pm", "00:30am", "9:5pm", "12",
                    "12 pm tonight", "midnight tonight", "noon tomorrow"):
            with self.assertRaises(ValueError, msg=bad) as e:
                goals_mod.parse_by(bad, NOW_TS)
            for form in ("HH:MM", "11:30pm", "12am", "noon", "midnight", "+6h", "YYYY-MM-DD HH:MM", "reset"):
                self.assertIn(form, str(e.exception), bad)
        with self.assertRaises(SystemExit) as refused:  # one sentence through the command, nothing saved
            self.run_goal(pool="claude", mode="spend", by="12 noon pm", owner_said="use it by 12 noon")
        self.assertIn("11:30pm, 12am, noon or midnight", str(refused.exception))
        self.assertEqual(goals_mod.load_goals(NOW_TS), {})

    def test_a_date_time_with_a_space_or_a_T_is_local(self):
        local = dt.datetime(2026, 12, 10, 0, 0).timestamp()  # after NOW_TS in every zone
        for form in ("2026-12-10 00:00", "2026-12-10T00:00", "2026-12-10 00:00:00"):
            self.assertEqual(goals_mod.parse_by(form, NOW_TS), local, form)
        utc = dt.datetime(2026, 12, 10, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(goals_mod.parse_by("2026-12-10T00:00Z", NOW_TS), utc)
        self.assertEqual(goals_mod.parse_by("2026-12-10 01:00+01:00", NOW_TS), utc)
        self.run_goal(pool="claude", mode="spend", by="2026-12-10 00:00", owner_said="use it by then")
        self.assertEqual(goals_mod.load_goals(NOW_TS)["claude"]["by_ts"], local)

    def test_the_question_says_how_far_off_each_deadline_is(self):
        evening = local_at(20, 11)
        asked = []
        code, out = self.run_goal(pool="claude,codex", mode="spend", by="12am", isatty=True, now=evening,
                                  ask=lambda q: asked.append(q) or "y")
        self.assertEqual(asked, ["Declare a spend goal (claude to 100% used by 00:00, in 3h 49m; "
                                 "codex to 100% used by 00:00, in 3h 49m)? [y/N] "])
        self.assertIn("claude: spend to 100% used by 00:00, in 3h 49m\n", out)
        # Quoting the owner instead of asking prints the same words, and so does the list of goals.
        goals_mod.clear_goals(["claude", "codex"])
        code, out = self.run_goal(pool="claude", mode="spend", by="midnight", owner_said="by midnight", now=evening)
        self.assertEqual(out.splitlines()[0], "claude: spend to 100% used by 00:00, in 3h 49m")
        code, out = self.run_goal(pool="claude", now=evening)
        self.assertEqual(out.strip(), '- claude: spend to 100% used by 00:00, in 3h 49m · owner said: "by midnight"')
        # A time already past today is tomorrow's, and the question shows that before anyone agrees.
        asked = []
        code, out = self.run_goal(pool="codex", mode="spend", by="12pm", isatty=True, now=evening,
                                  ask=lambda q: asked.append(q) or "n")
        self.assertEqual((code, asked), (1, ["Declare a spend goal (codex to 100% used by 12:00, in 16h)? [y/N] "]))
        asked = []
        self.run_goal(pool="codex", mode="spend", by="12am", isatty=True, now=local_at(0, 1, days=1),
                      ask=lambda q: asked.append(q) or "n")
        self.assertRegex(asked[0], r"codex to 100% used by \S+ 00:00, in 24h\)\? \[y/N\] $")

    def test_a_quoted_goal_is_saved_at_once_and_running_it_again_replaces_it(self):
        # With --owner-said nothing is asked: the `in ...` line comes after the goal is saved, so the
        # skill says to run the command again with the right --by when the line is not what was meant.
        evening, said = local_at(20, 11), "use it up by 12 pm tonight"
        code, out = self.run_goal(pool="claude", mode="spend", by="12pm", owner_said=said, now=evening)
        self.assertEqual(out.splitlines()[0], "claude: spend to 100% used by 12:00, in 16h")
        self.assertEqual(goals_mod.load_goals(evening)["claude"]["by_ts"], local_at(12, 0, days=1))
        code, out = self.run_goal(pool="claude", mode="spend", by="00:00", owner_said=said, now=evening)
        self.assertEqual(out.splitlines()[0], "claude: spend to 100% used by 00:00, in 3h 49m")
        self.assertEqual({n: g["by_ts"] for n, g in goals_mod.load_goals(evening).items()},
                         {"claude": local_at(0, 0, days=1)})  # replaced, not a second goal
        skill = " ".join((ASSETS_DIR / "SKILL.md").read_text(encoding="utf-8").split())
        for words in ("line is printed after the goal is saved", "again with the right `--by` (it replaces the goal)",
                      "or `runplan goal <pool> save`, and tell them"):
            self.assertTrue(words in skill, f"SKILL.md does not say: {words}")

    def test_a_deadline_more_than_a_year_away_is_refused(self):
        self.assertEqual(goals_mod.parse_by("+52w", NOW_TS), NOW_TS + 52 * 604800)
        for far in ("+367d", "+99999999w", "+999999999999999999999999w", "+" + "9" * 400 + "h",
                    "9999-01-01T00:00:00Z", goals_mod.iso_utc(NOW_TS + 367 * 86400)):
            with self.assertRaises(ValueError) as e:
                goals_mod.parse_by(far, NOW_TS)
            self.assertIn("a deadline more than a year away is not accepted", str(e.exception))
            with self.assertRaises(SystemExit) as refused:  # one sentence through the command, no traceback
                self.run_goal(pool="claude", mode="spend", by=far, owner_said="use it")
            self.assertIn("more than a year away", str(refused.exception))
        self.assertEqual(goals_mod.load_goals(NOW_TS), {})

    def test_owner_is_checked_before_any_probe(self):
        probed = []
        stub = lambda picks, fresh=False: probed.append(fresh) or {}
        with self.assertRaises(SystemExit) as refused:
            self.run_goal(pool="claude", mode="spend", by="+6h", isatty=False, states_fn=stub)
        self.assertIn("--owner-said", str(refused.exception))
        self.assertEqual(probed, [])
        self.run_goal(pool="claude", mode="spend", by="+6h", isatty=False, owner_said="use it", states_fn=stub)
        self.assertEqual(probed, [False])

    def test_ctrl_c_at_the_prompt_is_a_no(self):
        def interrupt(_):
            raise KeyboardInterrupt
        code, out = self.run_goal(pool="claude", mode="spend", by="+6h", isatty=True, ask=interrupt)
        self.assertEqual((code, out.strip()), (1, "goal: not changed"))
        self.assertFalse(goals_mod.goals_path().exists())

    def test_goal_command_end_to_end(self):
        out = io.StringIO()
        offline = mock.patch.object(cli, "pool_states", lambda picks, fresh=False: {})  # never the live probes
        clock = mock.patch.object(time, "time", lambda: NOW_TS)  # the fixed test clock, never the real one
        with offline, clock, contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["goal", "claude", "spend", "--by", "+6h", "--yes"])  # no flag skips the owner
            self.assertEqual(cli.main(["goal", "claude", "spend", "--by", "+6h", "--owner-said", "use it up"]), 0)
            self.assertEqual(cli.main(["goal", "claude", "spend", "--by", "12am", "--owner-said", "by midnight"]), 0)
            self.assertEqual(goals_mod.load_goals()["claude"]["by_ts"], local_at(0, 0, days=1))  # next local midnight
            self.assertEqual(cli.main(["goal", "--json"]), 0)
            self.assertEqual(cli.main(["goal", "claude", "save"]), 0)
        self.assertIn('"mode": "spend"', out.getvalue())
        self.assertEqual(goals_mod.load_goals(), {})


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

    def test_doctor_points_an_older_picks_file_at_the_grok_probe(self):
        with tempfile.TemporaryDirectory() as td:
            picks = Path(td) / "picks.ini"
            text = EXAMPLE.read_text(encoding="utf-8")
            older = text.replace("probe   = grok", "probe   = manual")
            self.assertNotEqual(older, text)
            picks.write_text(older, encoding="utf-8")
            hints = lambda installed: installer.doctor(installed_fn=installed, picks_path=picks)["hints"]
            [hint] = hints(lambda b: True)
            self.assertIn("probe = grok", hint)
            self.assertEqual(hints(lambda b: b != "grok"), [])  # no grok on PATH, nothing to switch to
            out = io.StringIO()
            with mock.patch.object(installer.shutil, "which", lambda b, *a, **k: "/bin/grok" if b == "grok" else None), \
                    contextlib.redirect_stdout(out):
                cli.main(["doctor", "--no-probes", "--picks", str(picks)])
            self.assertIn(f"hint: {hint}", out.getvalue())
            picks.write_text(text, encoding="utf-8")
            self.assertEqual(hints(lambda b: True), [])


if __name__ == "__main__":
    unittest.main()
