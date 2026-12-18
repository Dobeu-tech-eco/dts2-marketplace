#!/usr/bin/env python3
"""doctor.py: preflight checks for running the harness on this machine.

Usage: doctor.py [--json]
Checks Python, git, the claude CLI, sandbox tooling and fake-binary env vars. Prints a pass/fail/warn table, or
JSON {ok, checks: [{name, status, detail}]} with --json. Exit 1 when any check fails; warnings never fail.
DTS2_CLAUDE_BIN and DTS2_GIT_BIN override the binaries (a .py value runs under the current interpreter).
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Final

PASS: Final[str] = "pass"
FAIL: Final[str] = "fail"
WARN: Final[str] = "warn"
MIN_PYTHON: Final[tuple[int, int]] = (3, 10)
MIN_GIT: Final[tuple[int, int]] = (2, 38)
TIMEOUT_S: Final[int] = 15
EXIT_FAIL: Final[int] = 1
VERSION_RE: Final[re.Pattern[str]] = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
FAKE_BIN_VARS: Final[tuple[str, ...]] = ("DTS2_CLAUDE_BIN", "DTS2_GH_BIN", "DTS2_NPX_BIN", "DTS2_GIT_BIN",
                                         "DTS2_GITLEAKS_BIN", "DTS2_TRUFFLEHOG_BIN")
SANDBOX_TOOLS: Final[dict[str, str]] = {"linux": "bwrap", "darwin": "sandbox-exec"}
SANDBOX_OVERRIDE: Final[str] = "DTS2_SANDBOX_BIN"
SOCAT_TOOL: Final[str] = "socat"  # the sandbox's network proxy helper on Linux
SRT_TOOL: Final[str] = "srt"  # Anthropic sandbox-runtime CLI: the same sandbox the Claude Code session starts
UNSHARE_TOOL: Final[str] = "unshare"
TRUE_BIN: Final[str] = "/bin/true"
MACOS_TRUE_BIN: Final[str] = "/usr/bin/true"
MACOS_PROBE_PROFILE: Final[str] = "(version 1)(allow default)"
BWRAP_PROBE_FLAGS: Final[tuple[str, ...]] = ("--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net", "--unshare-pid",
                                             "--die-with-parent", "--new-session", "--")
PROBE_REASON_MAX: Final[int] = 300
PROBE_PREFIX: Final[str] = "sandbox probe failed: "
# What macOS prints when sandbox-exec runs inside a process that is already sandboxed (a sandboxed Claude Code session):
# the sandbox works, it only refuses to stack a second profile.
MACOS_NESTED_MARK: Final[str] = "sandbox_apply: Operation not permitted"
MACOS_LIBSYSTEM: Final[str] = "/usr/lib/libSystem.B.dylib"
WINDOWS_PLATFORM: Final[str] = "win32"
WINDOWS_WARN: Final[str] = ("native Windows: no OS sandbox; DPP preflight records a sandbox fallback; "
                            "WSL2 gives full sandboxing (docs/RUNTIMES.md)")
HOST_OVERRIDE: Final[str] = "DTS2_HOST"
T3_ENV_PREFIXES: Final[tuple[str, ...]] = ("T3_CODE", "T3CODE")
# Exit codes a son or a check can end with, by runtime. Mirrored in docs/RUNTIMES.md; a test keeps the two in step.
EXIT_TIMEOUT: Final[int] = 124  # GNU `timeout` (WSL, Docker)
EXIT_KILLED: Final[int] = 137  # SIGKILL: the OOM killer, `docker stop` after its grace period
EXIT_TERMINATED: Final[int] = 143  # SIGTERM: `docker stop`, a clean shutdown
TIMEOUT_MAPPING: Final[dict[str, dict[str, int]]] = {
    "wsl": {"timeout": EXIT_TIMEOUT, "killed": EXIT_KILLED, "terminated": EXIT_TERMINATED},
    "docker": {"timeout": EXIT_TIMEOUT, "killed": EXIT_KILLED, "terminated": EXIT_TERMINATED},
}
AUTH_ENV: Final[tuple[tuple[str, str], ...]] = (
    ("ANTHROPIC_API_KEY", "api-key"), ("ANTHROPIC_AUTH_TOKEN", "auth-token"), ("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token"))


def check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def binary(env_name: str, default: str) -> list[str] | None:
    """Command for a tool: the env override when set, else the default looked up on PATH; None when not found."""
    value: str = os.environ.get(env_name, default)
    if value.endswith(".py"):
        return [sys.executable, value]
    found: str | None = shutil.which(value)
    return [found] if found else None


def tool_version(cmd: list[str]) -> tuple[int, str]:
    try:
        done = subprocess.run([*cmd, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=TIMEOUT_S, stdin=subprocess.DEVNULL, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout or done.stderr or "").strip()


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = VERSION_RE.search(text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def check_python() -> dict[str, str]:
    current: tuple[int, int] = (sys.version_info.major, sys.version_info.minor)
    label: str = f"{current[0]}.{current[1]}.{sys.version_info.micro}"
    if current >= MIN_PYTHON:
        return check("python", PASS, f"{label} (need >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]})")
    return check("python", FAIL, f"{label} is older than {MIN_PYTHON[0]}.{MIN_PYTHON[1]}")


def check_git() -> dict[str, str]:
    need: str = f">= {MIN_GIT[0]}.{MIN_GIT[1]}"
    cmd: list[str] | None = binary("DTS2_GIT_BIN", "git")
    if cmd is None:
        return check("git", FAIL, f"git not found (need {need})")
    code, out = tool_version(cmd)
    version = parse_version(out)
    if code != 0 or version is None:
        return check("git", FAIL, f"could not read the git version: {out[:80] or 'no output'}")
    if version[:2] < MIN_GIT:
        return check("git", FAIL, f"{out[:60]} is older than {MIN_GIT[0]}.{MIN_GIT[1]}")
    return check("git", PASS, f"{'.'.join(map(str, version))} (need {need})")


def check_claude() -> dict[str, str]:
    cmd: list[str] | None = binary("DTS2_CLAUDE_BIN", "claude")
    if cmd is None:
        return check("claude", FAIL, "claude CLI not found on PATH (set DTS2_CLAUDE_BIN to override)")
    code, out = tool_version(cmd)
    version = parse_version(out)
    if code != 0 or version is None:
        return check("claude", FAIL, f"`claude --version` failed: {out[:80] or 'no output'}")
    return check("claude", PASS, f"version {'.'.join(map(str, version))}")


def check_sandbox() -> dict[str, str]:
    override: str | None = os.environ.get(SANDBOX_OVERRIDE)
    tool: str | None = override or SANDBOX_TOOLS.get(sys.platform)
    if tool is None:
        return check("sandbox", WARN, f"no sandbox tool known for {sys.platform}")
    found: str | None = shutil.which(tool)
    if found:
        return check("sandbox", PASS, f"{tool} at {found}")
    return check("sandbox", WARN, f"{tool} not found; sandboxed runs are unavailable here")


def check_helper_tools() -> list[dict[str, str]]:
    """bwrap and socat on Linux (the sandbox needs both); other platforms have neither requirement."""
    if sys.platform != "linux":
        return [check("bwrap", PASS, f"not needed on {sys.platform}"), check("socat", PASS, f"not needed on {sys.platform}")]
    rows: list[dict[str, str]] = []
    for tool in ("bwrap", SOCAT_TOOL):
        found: str | None = shutil.which(tool)
        rows.append(check(tool, PASS, found) if found else check(tool, WARN, f"{tool} not found; the sandbox needs it on Linux"))
    return rows


def probe_argv() -> list[str] | None:
    """The command that starts one real sandboxed process on this platform; None when no sandbox tool is available."""
    if sys.platform == "darwin":
        tool: str | None = shutil.which(SANDBOX_TOOLS["darwin"])
        return [tool, "-p", MACOS_PROBE_PROFILE, MACOS_TRUE_BIN] if tool else None
    srt: str | None = shutil.which(SRT_TOOL)
    if srt:
        return [srt, TRUE_BIN]
    bwrap: str | None = shutil.which(os.environ.get(SANDBOX_OVERRIDE) or SANDBOX_TOOLS["linux"])
    if bwrap is None:
        return None
    unshare: str | None = shutil.which(UNSHARE_TOOL)  # the nested user namespace is what the session's seccomp setup needs
    inner: list[str] = [unshare, "--user", "--map-root-user", TRUE_BIN] if unshare else [TRUE_BIN]
    return [bwrap, *BWRAP_PROBE_FLAGS, *inner]


def probe_sandbox() -> str | None:
    """Start a real sandboxed process. None when it ran; else a short reason (the probe's stderr and exit code)."""
    argv: list[str] | None = probe_argv()
    if argv is None:
        return "no sandbox tool to probe"
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f"{Path(argv[0]).name} timed out after {TIMEOUT_S}s"
    except OSError as error:
        return f"{Path(argv[0]).name} could not start: {error}"
    if done.returncode == 0:
        return None
    detail: str = " ".join(f"{done.stderr or ''} {done.stdout or ''}".split())
    return f"{Path(argv[0]).name} exit {done.returncode}: {detail}"[:PROBE_REASON_MAX]


def probed_reason() -> str | None:
    reason: str | None = probe_sandbox()
    return f"{PROBE_PREFIX}{reason}" if reason else None


def inside_os_sandbox(platform: str = sys.platform) -> bool:
    """True when this process already runs under a macOS sandbox profile (sandbox_check on our own pid). False elsewhere
    or when the check cannot run."""
    if platform != "darwin":
        return False
    try:
        check = ctypes.CDLL(MACOS_LIBSYSTEM).sandbox_check
        check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        check.restype = ctypes.c_int
        return check(os.getpid(), None, 0) == 1  # -1 is an error, not a sandbox
    except (OSError, AttributeError):
        return False


def nested_sandbox(reason: str | None, platform: str = sys.platform) -> bool:
    """True when a failed probe says only that it ran inside another sandbox (the caller's own session sandbox), not that this
    machine cannot sandbox. Known on macOS: sandbox-exec exits 71 with `sandbox_apply: Operation not permitted`."""
    if not reason or not reason.startswith(PROBE_PREFIX) or platform != "darwin":
        return False
    return MACOS_NESTED_MARK in reason or inside_os_sandbox(platform)


def prepare_sandbox() -> str | None:
    """Return the reason the OS sandbox cannot run: missing tools (after attempting a Linux install) or a failed real probe."""
    if sys.platform == WINDOWS_PLATFORM:
        return "native Windows has no OS sandbox"
    rows = [check_sandbox(), *check_helper_tools()]
    missing = [row for row in rows if row["status"] != PASS]
    if not missing:
        return probed_reason()
    if sys.platform == "linux" and not os.environ.get(SANDBOX_OVERRIDE):
        managers = (
            ("apt-get", ("-y", "install"), "bubblewrap"),
            ("dnf", ("-y", "install"), "bubblewrap"),
            ("zypper", ("--non-interactive", "install"), "bubblewrap"),
            ("pacman", ("--noconfirm", "-S", "--needed"), "bubblewrap"),
        )
        manager = next(((binary, args, package) for name, args, package in managers if (binary := shutil.which(name))), None)
        sudo = shutil.which("sudo") if os.geteuid() != 0 else None
        if manager and (os.geteuid() == 0 or sudo):
            binary, args, package = manager
            packages = [package if tool == "bwrap" else tool for tool in ("bwrap", SOCAT_TOOL) if not shutil.which(tool)]
            try:
                subprocess.run([*([sudo, "-n"] if sudo else []), binary, *args, *packages],
                               capture_output=True, check=False, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                pass
            missing = [row for row in [check_sandbox(), *check_helper_tools()] if row["status"] != PASS]
            if not missing:
                return probed_reason()
    return "; ".join(dict.fromkeys(row["detail"] for row in missing))



def check_auth() -> dict[str, str]:
    """Which credential the harness would use, named, never its value."""
    for name, label in AUTH_ENV:
        if os.environ.get(name):
            return check("auth", PASS, f"{label} (from {name})")
    return check("auth", PASS, "login (subscription) or none set; run `claude auth status` to confirm")


def check_platform() -> dict[str, str]:
    if sys.platform == WINDOWS_PLATFORM:
        return check("platform", WARN, WINDOWS_WARN)
    return check("platform", PASS, sys.platform)


def detect_host(env: dict[str, str] | None = None) -> str:
    """`t3code` when DTS2_HOST says so or any T3_CODE*/T3CODE* variable is set (best effort); else `claude-code`."""
    env = dict(os.environ) if env is None else env
    declared: str = env.get(HOST_OVERRIDE, "").strip().lower()
    if declared:
        return declared
    return "t3code" if any(k.startswith(T3_ENV_PREFIXES) for k in env) else "claude-code"


def check_host() -> dict[str, str]:
    host: str = detect_host()
    note: str = "; sons still start with lanes.py spawn on this machine's Claude login" if host == "t3code" else ""
    return check("host", PASS, host + note)


def check_fake_env() -> dict[str, str]:
    active: list[str] = [name for name in FAKE_BIN_VARS if os.environ.get(name)]
    if active:
        return check("fake-binaries", WARN, "set: " + ", ".join(active) + " (test overrides in effect)")
    return check("fake-binaries", PASS, "none set; real binaries are used")


def check_agent_rules() -> dict[str, str]:
    """The roster's per-agent `rules:` blocks in this repo's config: unknown keys or classes, a class in both lists, a bad tier."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import agent_rules  # noqa: PLC0415 - only this check needs them
    import state_io  # noqa: PLC0415
    problems: list[str] = agent_rules.config_problems(Path(state_io.CONFIG_REL))
    return check("agent-rules", FAIL, "; ".join(problems)) if problems else check("agent-rules", PASS, "no invalid rules in the roster")


def check_api_keys() -> list[dict[str, str]]:
    """One row per API-key agent profile: `set (source)` or `missing`, never the key. A missing key is a warning only when the
    agent is in this repo's roster, since the profiles are built in and most users never run them."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import api_keys  # noqa: PLC0415 - only this check needs them
    import roster  # noqa: PLC0415
    import state_io  # noqa: PLC0415
    profiles: dict[str, dict[str, Any]] = roster.load_profiles()
    in_roster: set[str] = {str(e["name"]) for e in roster.read_roster(Path(state_io.CONFIG_REL))}
    rows: list[dict[str, str]] = []
    for name, profile in sorted(profiles.items()):
        if profile.get("keyRequired") is not True:
            continue
        found, source = api_keys.resolve_key(profile)
        status: str = PASS if found is not None or name not in in_roster else WARN
        rows.append(check(f"api-key {name}", status, f"set ({source})" if found is not None else "missing"))
    return rows


def run_checks() -> list[dict[str, str]]:
    return [check_python(), check_git(), check_claude(), check_sandbox(), *check_helper_tools(), check_auth(), check_platform(), check_host(), check_fake_env(),
            check_agent_rules(), *check_api_keys()]


def render_table(checks: list[dict[str, str]]) -> str:
    width: int = max(len(c["name"]) for c in checks)
    lines: list[str] = [f"{'CHECK':<{width}}  STATUS  DETAIL"]
    lines += [f"{c['name']:<{width}}  {c['status'].upper():<6}  {c['detail']}" for c in checks]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="harness preflight doctor")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    parser.add_argument("--prepare-sandbox", action="store_true", help="install missing OS sandbox dependencies")
    args = parser.parse_args()
    fallback = prepare_sandbox() if args.prepare_sandbox else None
    checks: list[dict[str, str]] = run_checks()
    if fallback:
        checks.append(check("sandbox fallback", WARN, f"OS sandbox omitted: {fallback}"))
    ok: bool = all(c["status"] != FAIL for c in checks)
    if args.json:
        result: dict[str, Any] = {"ok": ok, "checks": checks}
        print(json.dumps(result))
    else:
        print(render_table(checks))
        print("ok" if ok else "FAILED")
    return 0 if ok else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
