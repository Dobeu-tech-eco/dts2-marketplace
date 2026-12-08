"""doctor platform and host checks: Windows warns (never parks), sandbox tool by platform, T3 Code detection."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import doctor  # noqa: E402


def _env_without_override() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != doctor.SANDBOX_OVERRIDE}


class PlatformChecks(unittest.TestCase):
    def test_windows_warns_with_guidance_never_parks(self) -> None:
        with mock.patch.object(sys, "platform", "win32"):
            row = doctor.check_platform()
        self.assertEqual(row["status"], doctor.WARN)
        self.assertIn("sandbox fallback", row["detail"])
        self.assertIn("WSL2", row["detail"])
        self.assertNotIn("park", row["detail"].lower())

    def test_other_platforms_pass(self) -> None:
        for plat in ("linux", "darwin"):
            with mock.patch.object(sys, "platform", plat):
                self.assertEqual(doctor.check_platform()["status"], doctor.PASS)

    def test_sandbox_tool_by_platform(self) -> None:
        for plat, tool in (("darwin", "sandbox-exec"), ("linux", "bwrap")):
            with mock.patch.object(sys, "platform", plat), mock.patch.dict(os.environ, _env_without_override(), clear=True):
                with mock.patch.object(doctor.shutil, "which", return_value=f"/x/{tool}") as which:
                    row = doctor.check_sandbox()
            which.assert_called_with(tool)
            self.assertEqual(row["status"], doctor.PASS)

    def test_windows_has_no_sandbox_tool(self) -> None:
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(os.environ, _env_without_override(), clear=True):
            self.assertEqual(doctor.check_sandbox()["status"], doctor.WARN)

    def test_helper_rows(self) -> None:
        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(doctor.shutil, "which", return_value=None):
            rows = {r["name"]: r for r in doctor.check_helper_tools()}
        self.assertEqual(rows["socat"]["status"], doctor.WARN)
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual({r["status"] for r in doctor.check_helper_tools()}, {doctor.PASS})

    def test_linux_installs_missing_tools_and_rechecks(self) -> None:
        tools = {"apt-get": "/usr/bin/apt-get"}

        def install(*args, **kwargs) -> None:
            tools.update(bwrap="/usr/bin/bwrap", socat="/usr/bin/socat")

        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(os.environ, _env_without_override(), clear=True):
            with mock.patch.object(doctor.os, "geteuid", return_value=0, create=True):
                with mock.patch.object(doctor.shutil, "which", side_effect=tools.get):
                    with mock.patch.object(doctor.subprocess, "run", side_effect=install) as run, \
                            mock.patch.object(doctor, "probe_sandbox", return_value=None):
                        self.assertIsNone(doctor.prepare_sandbox())
                        self.assertIsNone(doctor.prepare_sandbox())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["/usr/bin/apt-get", "-y", "install", "bubblewrap", "socat"])


def _which(*present: str):
    return lambda name: f"/usr/bin/{name}" if name in present else None


def _done(code: int = 0, out: str = "", err: str = ""):
    return mock.Mock(returncode=code, stdout=out, stderr=err)


class ProbeSandbox(unittest.TestCase):
    def probe(self, plat: str, present: tuple[str, ...], result, env: dict[str, str] | None = None):
        with mock.patch.object(sys, "platform", plat), mock.patch.dict(os.environ, env or _env_without_override(), clear=True):
            with mock.patch.object(doctor.shutil, "which", side_effect=_which(*present)):
                with mock.patch.object(doctor.subprocess, "run", side_effect=result if isinstance(result, Exception) else None,
                                       return_value=None if isinstance(result, Exception) else result) as run:
                    return doctor.probe_sandbox(), run

    def test_linux_bwrap_runs_the_nested_userns_shape(self) -> None:
        reason, run = self.probe("linux", ("bwrap", "unshare"), _done())
        self.assertIsNone(reason)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        for flag in ("--ro-bind", "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--") + 1:], ["/usr/bin/unshare", "--user", "--map-root-user", "/bin/true"])
        self.assertEqual(run.call_args.kwargs["stdin"], doctor.subprocess.DEVNULL)

    def test_linux_without_unshare_runs_plain_true(self) -> None:
        reason, run = self.probe("linux", ("bwrap",), _done())
        self.assertIsNone(reason)
        self.assertEqual(run.call_args.args[0][-2:], ["--", "/bin/true"])

    def test_srt_is_preferred_when_present(self) -> None:
        reason, run = self.probe("linux", ("bwrap", "unshare", "srt"), _done())
        self.assertIsNone(reason)
        self.assertEqual(run.call_args.args[0], ["/usr/bin/srt", "/bin/true"])

    def test_bwrap_override_is_honoured(self) -> None:
        env = {**_env_without_override(), doctor.SANDBOX_OVERRIDE: "mybwrap"}
        reason, run = self.probe("linux", ("mybwrap",), _done(), env)
        self.assertIsNone(reason)
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/mybwrap")

    def test_macos_uses_sandbox_exec(self) -> None:
        reason, run = self.probe("darwin", ("sandbox-exec",), _done())
        self.assertIsNone(reason)
        self.assertEqual(run.call_args.args[0], ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"])

    def test_failure_carries_stderr_and_exit_code(self) -> None:
        reason, _ = self.probe("linux", ("bwrap", "unshare"), _done(1, "", "apply-seccomp: nested userns needs CAP_SYS_ADMIN"))
        self.assertIn("nested userns needs CAP_SYS_ADMIN", reason or "")
        self.assertIn("1", reason or "")

    def test_reason_is_trimmed(self) -> None:
        reason, _ = self.probe("linux", ("bwrap",), _done(1, "", "x" * 2000))
        self.assertLessEqual(len(reason or ""), doctor.PROBE_REASON_MAX + 50)

    def test_oserror_and_timeout_are_failures(self) -> None:
        reason, _ = self.probe("linux", ("bwrap",), OSError("exec failed"))
        self.assertIn("exec failed", reason or "")
        reason, _ = self.probe("linux", ("bwrap",), doctor.subprocess.TimeoutExpired("bwrap", 15))
        self.assertIn("timed out", reason or "")


class PrepareSandboxProbes(unittest.TestCase):
    def prepare(self, probe_result: str | None) -> str | None:
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(os.environ, _env_without_override(), clear=True):
            with mock.patch.object(doctor.shutil, "which", side_effect=_which("bwrap", "socat", "unshare")):
                with mock.patch.object(doctor, "probe_sandbox", return_value=probe_result):
                    return doctor.prepare_sandbox()

    def test_binaries_present_and_probe_passes_is_ok(self) -> None:
        self.assertIsNone(self.prepare(None))

    def test_probe_failure_becomes_the_reason(self) -> None:
        reason = self.prepare("exit 1: apply-seccomp: nested userns needs CAP_SYS_ADMIN")
        self.assertTrue((reason or "").startswith("sandbox probe failed: "))
        self.assertIn("nested userns needs CAP_SYS_ADMIN", reason or "")

    def test_prepare_flag_reports_the_probe_reason_in_the_fallback_row(self) -> None:
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["doctor.py", "--prepare-sandbox", "--json"]), contextlib.redirect_stdout(out), \
                mock.patch.object(doctor, "prepare_sandbox", return_value="sandbox probe failed: boom"), \
                mock.patch.object(doctor, "run_checks", return_value=[]):
            doctor.main()
        rows = json.loads(out.getvalue())["checks"]
        self.assertIn("sandbox probe failed: boom", rows[-1]["detail"])


class HostDetection(unittest.TestCase):
    def test_default_is_claude_code(self) -> None:
        self.assertEqual(doctor.detect_host({"PATH": "/bin"}), "claude-code")

    def test_override(self) -> None:
        self.assertEqual(doctor.detect_host({"DTS2_HOST": "t3code"}), "t3code")

    def test_prefixed_variables(self) -> None:
        self.assertEqual(doctor.detect_host({"T3_CODE_THREAD": "1"}), "t3code")
        self.assertEqual(doctor.detect_host({"T3CODE_HOME": "x"}), "t3code")

    def test_host_row_reported(self) -> None:
        with mock.patch.dict(os.environ, {"DTS2_HOST": "t3code"}):
            row = doctor.check_host()
        self.assertIn("t3code", row["detail"])
        self.assertIn("lanes.py spawn", row["detail"])


if __name__ == "__main__":
    unittest.main()
