#!/usr/bin/env python3
"""Show and apply the unattended permission profile (templates/settings.unattended.json) to a project's Claude Code settings.

  diff     print what `apply` would add to the target settings file; writes nothing.
  apply    merge the profile in, append-only: lists and missing keys are added, an existing value is never changed. The old
           file is copied to <name>.bak-<stamp> first (the same contract as hooks-setup.py).
  status   print whether unattended mode is on (the `autonomy: unattended` setting or DTS2_UNATTENDED=1).

Also home of `is_unattended(cwd)`, which the PermissionDenied hook uses."""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parent))
import approvals  # noqa: E402
import portable  # noqa: E402
import miniyaml  # noqa: E402
from doctor import nested_sandbox, prepare_sandbox  # noqa: E402
from state_io import CONFIG_REL, SANDBOX_FALLBACK_REL, FileStore, LockBusy, atomic_write  # noqa: E402

PLUGIN_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
TEMPLATE: Final[Path] = PLUGIN_ROOT / "templates" / "settings.unattended.json"
POLICY: Final[Path] = PLUGIN_ROOT / "templates" / "policy.json"
SCOPES: Final[tuple[str, ...]] = ("project", "local", "user")
LOCAL_SETTINGS: Final[str] = ".claude/dts2-harness.local.md"
AUTONOMY_KEY: Final[str] = "autonomy"
AUTONOMY_UNATTENDED: Final[str] = "unattended"
ENV_VAR: Final[str] = "DTS2_UNATTENDED"
# What the sandbox block becomes when the OS sandbox cannot start on this machine (verified on a confined Linux seat): the sandbox is
# turned OFF, because with `enabled` true Claude Code still tries to start it for every Bash command and they all die. The strict
# template block comes back once a probe passes again.
RELAXED_SANDBOX: Final[dict[str, bool]] = {"enabled": False, "failIfUnavailable": False, "allowUnsandboxedCommands": True}
# The head block that 5.11.2 and older wrote. Its allowUnsandboxedCommands false locked a head that runs inside the session
# sandbox (T3 Code on macOS) out of every unsandboxed retry, so the probe, `git worktree add` and `gh` could not run at all.
# Sons get the strict block from `son_launch.son_settings` (passed with --settings, which wins over local settings); the head
# keeps the sandbox on and may retry only allowlisted commands outside it. This exact block is replaced by the template's.
LEGACY_HEAD_SANDBOX: Final[dict[str, bool]] = {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False}
JSON_INDENT: Final[int] = 2
BANNER_HEAD: Final[str] = "WARNING: OS SANDBOX RELAXED"
TRUE_WORDS: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
# Every policy.json deny rule id and the permission patterns that mirror it in the template. tests/test_unattended_profile.py
# fails when policy.json gains a rule id that is not listed here, or when a pattern here is missing from the template.
POLICY_MIRRORS: Final[dict[str, tuple[str, ...]]] = {
    "force-push": ("Bash(git push -f*)", "Bash(git push --force*)", "Bash(git push --mirror*)", "Bash(git push * -f*)",
                   "Bash(git push * --force*)", "Bash(git push * --mirror*)", "Bash(git push * +*)"),
    "admin-flag": ("Bash(gh --admin*)", "Bash(gh * --admin*)"),
    "deploy-vercel": ("Bash(vercel deploy*)",),
    "deploy-vercel-prod": ("Bash(vercel --prod*)", "Bash(vercel * --prod*)", "Bash(vercel --prebuilt*)", "Bash(vercel * --prebuilt*)"),
    "deploy-wrangler": ("Bash(wrangler deploy*)",),
    "deploy-wrangler-publish": ("Bash(wrangler publish*)",),
    "deploy-fly": ("Bash(fly deploy*)", "Bash(flyctl deploy*)"),
    "deploy-netlify": ("Bash(netlify deploy*)", "Bash(ntl deploy*)"),
    "deploy-supabase": ("Bash(supabase db push*)",),
    "gh-secret": ("Bash(gh secret*)",),
    "vercel-env": ("Bash(vercel env*)",),
    "gh-repo-delete": ("Bash(gh repo delete*)",),
    "env-dump": ("Bash(env)", "Bash(printenv)"),
}


SANDBOX_GRANT_KIND: Final[str] = "unsafe_no_sandbox"
SANDBOX_GRANT_KEY: Final[str] = "sandbox-fallback"


class ProfileError(Exception):
    """A refusal: nothing was written."""


def sandbox_off_allowed(cwd: Path) -> bool:
    """True when the person granted the standing `unsafe_no_sandbox` approval keyed `sandbox-fallback` in this repo's
    .claude/settings.local.json. Only that grant lets the harness turn the OS sandbox off on its own."""
    return approvals.is_human_approved(SANDBOX_GRANT_KIND, SANDBOX_GRANT_KEY, cwd)


def sandbox_off_refusal(reason: str) -> str:
    """Why the sandbox was not turned off, and the one setting that allows it."""
    return (f"the OS sandbox cannot start on this machine ({reason}). The harness will not turn it off by itself, because repo test and lint "
            "commands would then run unsandboxed. Nothing was changed and the strict sandbox block stays.\n"
            "  To allow the sandbox-off fallback for this repo, add this to .claude/settings.local.json yourself (a model cannot) and run again:\n"
            f'    {{"{approvals.APPROVALS_KEY}": {{"{SANDBOX_GRANT_KIND}": ["{SANDBOX_GRANT_KEY}"]}}}}\n'
            "  Or fix the sandbox (see `python3 scripts/doctor.py`), or run under WSL2 or a machine where it starts.")


def sandbox_nested_refusal(reason: str) -> str:
    """A probe that failed only because it ran inside this session's own sandbox: the OS sandbox works, so nothing is relaxed."""
    return (f"the sandbox probe ran inside this session's own sandbox ({reason}). macOS refuses a sandbox inside a sandbox, so "
            "this says nothing about the machine and the sandbox is NOT turned off. Nothing was changed.\n"
            "  Run this command outside the session sandbox: Claude retries it unsandboxed when sandbox.allowUnsandboxedCommands "
            "is true (the default) in ~/.claude/settings.json and the project's settings, so remove any false value there, "
            "or run it in a terminal that is not sandboxed. Lanes still run under the strict sandbox.")


def load_json_object(path: Path, missing_ok: bool) -> dict[str, Any]:
    if not path.exists():
        if missing_ok:
            return {}
        raise ProfileError(f"{path} does not exist")
    try:
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProfileError(f"{path} is not valid JSON ({error}); nothing was changed") from error
    if not isinstance(parsed, dict):
        raise ProfileError(f"{path} is not a JSON object; nothing was changed")
    return parsed


def settings_path(scope: str, cwd: Path, home: Path) -> Path:
    if scope == "user":
        return home / ".claude" / "settings.json"
    return cwd / ".claude" / ("settings.json" if scope == "project" else "settings.local.json")


def merge(settings: dict[str, Any], profile: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(merged copy, changes). Lists gain the missing entries at the end; a scalar is set only when absent; a scalar that
    already differs is reported under `kept`, never changed. Objects merge key by key."""
    merged: dict[str, Any] = copy.deepcopy(settings)
    added: dict[str, list[str]] = {}
    kept: dict[str, Any] = {}

    def walk(target: dict[str, Any], source: dict[str, Any], trail: str) -> None:
        for key, value in source.items():
            where: str = f"{trail}.{key}" if trail else key
            if key not in target:
                target[key] = copy.deepcopy(value)
                added[where] = list(value) if isinstance(value, list) else [json.dumps(value)]
            elif isinstance(value, dict) and isinstance(target[key], dict):
                walk(target[key], value, where)
            elif isinstance(value, list) and isinstance(target[key], list):
                fresh: list[Any] = [item for item in value if item not in target[key]]
                if fresh:
                    target[key].extend(fresh)
                    added[where] = fresh
            elif target[key] != value:
                kept[where] = {"yours": target[key], "profile": value}

    walk(merged, profile, "")
    return merged, {"added": added, "kept": kept}


def backup_path(path: Path) -> Path:
    stamp: str = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    candidate: Path = path.with_name(f"{path.name}.bak-{stamp}")
    counter: int = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{counter}")
        counter += 1
    return candidate


def repair_legacy_head_block(current: dict[str, Any], merged: dict[str, Any], changes: dict[str, Any], strict: dict[str, Any]) -> None:
    """Replace the exact head block an older harness wrote (LEGACY_HEAD_SANDBOX) with the template's, and report it under
    `repaired` instead of `kept`. The same block written by hand is replaced too: the two cannot be told apart."""
    if current.get("sandbox") != LEGACY_HEAD_SANDBOX:
        return
    merged["sandbox"] = copy.deepcopy(strict)
    for key, value in strict.items():
        where: str = f"sandbox.{key}"
        if LEGACY_HEAD_SANDBOX.get(key) != value:
            changes["kept"].pop(where, None)
            changes.setdefault("repaired", {})[where] = {"was": LEGACY_HEAD_SANDBOX.get(key), "now": value}


def plan(scope: str, cwd: Path, home: Path) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    target: Path = settings_path(scope, cwd, home)
    current: dict[str, Any] = load_json_object(target, missing_ok=True)
    profile: dict[str, Any] = load_json_object(TEMPLATE, missing_ok=False)
    merged, changes = merge(current, profile)
    repair_legacy_head_block(current, merged, changes, profile["sandbox"])
    return target, current, merged, changes


def diff(scope: str, cwd: Path, home: Path) -> dict[str, Any]:
    target, _, _, changes = plan(scope, cwd, home)
    return {"settings": str(target), **changes, "changed": bool(changes["added"] or changes.get("repaired"))}


def is_relaxed(block: dict[str, Any]) -> bool:
    return block.get("failIfUnavailable") is False and block.get("allowUnsandboxedCommands") is True


def relaxed_warning(reason: str) -> str:
    return f"Bash commands will run UNSANDBOXED on this machine: the OS sandbox could not start, so it was turned off ({reason})"


def read_fallback_targets(record: Path) -> dict[str, Any]:
    """The per-settings-file entries of the fallback record. An old single-record file (top-level `settings`) reads as one target."""
    try:
        written: Any = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(written, dict):
        return {}
    targets: Any = written.get("targets")
    if isinstance(targets, dict):
        return {key: value for key, value in targets.items() if isinstance(value, dict)}
    legacy: Any = written.get("settings")
    return {legacy: {key: value for key, value in written.items() if key != "settings"}} if isinstance(legacy, str) else {}


def write_fallback_targets(record: Path, targets: dict[str, Any], latest: dict[str, Any] | None = None) -> None:
    """Write the record, or delete it when no target remains. The loud top-level fields mirror the latest relax."""
    if not targets:
        record.unlink(missing_ok=True)
        return
    loud: dict[str, Any] = latest if latest is not None else list(targets.values())[-1]
    payload: dict[str, Any] = {**loud, "unsandboxed": True, "targets": targets}
    atomic_write(record, json.dumps(payload, indent=JSON_INDENT, ensure_ascii=False) + "\n")


def write_fallback_record(cwd: Path, reason: str, settings: Path, block: dict[str, Any]) -> Path:
    record: Path = cwd / SANDBOX_FALLBACK_REL
    entry: dict[str, Any] = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "reason": reason, "sandbox": block,
                             "unsandboxed": True, "message": relaxed_warning(reason)}
    write_fallback_targets(record, {**read_fallback_targets(record), str(settings): entry}, entry)
    return record


def restorable_record(cwd: Path, target: Path) -> Path | None:
    """The fallback record when it holds an entry for this settings file: proof that a relaxed block there is ours, not the person's."""
    record: Path = cwd / SANDBOX_FALLBACK_REL
    return record if str(target) in read_fallback_targets(record) else None


def clear_fallback_target(record: Path, target: Path) -> None:
    """Drop this settings file's entry; the file goes only when no other target remains."""
    targets: dict[str, Any] = read_fallback_targets(record)
    targets.pop(str(target), None)
    write_fallback_targets(record, targets)


def apply(scope: str, cwd: Path, home: Path, dry_run: bool, *, sandbox_fallback: str | None = None,
          sandbox_probed: bool = False) -> dict[str, Any]:
    """Apply the profile. `sandbox_fallback` (a probe failure reason) writes the relaxed sandbox block over any block there,
    strict or not; `sandbox_probed` says a probe passed, which restores a block this harness relaxed earlier."""
    if sandbox_fallback and nested_sandbox(sandbox_fallback):
        raise ProfileError(sandbox_nested_refusal(sandbox_fallback))  # the sandbox works: never relax it, grant or not
    # Native Windows has no OS sandbox at all; each lane there already needs its own unsafe_no_sandbox approval.
    if sandbox_fallback and not portable.IS_WINDOWS and not sandbox_off_allowed(cwd):
        raise ProfileError(sandbox_off_refusal(sandbox_fallback))
    target = settings_path(scope, cwd, home)
    current = load_json_object(target, missing_ok=True)
    profile = load_json_object(TEMPLATE, missing_ok=False)
    strict: dict[str, Any] = profile["sandbox"]
    if sandbox_fallback:
        profile.pop("sandbox", None)
    merged, changes = merge(current, profile)
    if not sandbox_fallback:
        repair_legacy_head_block(current, merged, changes, strict)
    relaxed: dict[str, Any] | None = None
    restore: Path | None = None
    if sandbox_fallback:
        existing: Any = merged.get("sandbox")
        block: dict[str, Any] = {**(existing if isinstance(existing, dict) else {}), **RELAXED_SANDBOX}
        merged["sandbox"] = block
        relaxed = {"reason": sandbox_fallback, "sandbox": block, "warning": relaxed_warning(sandbox_fallback), "record": None}
    elif sandbox_probed and isinstance(merged.get("sandbox"), dict) and is_relaxed(merged["sandbox"]):
        restore = restorable_record(cwd, target)
        if restore is not None:
            merged["sandbox"] = {**merged["sandbox"], **{key: copy.deepcopy(strict[key]) for key in RELAXED_SANDBOX}}
    changed = merged != current
    backup: Path | None = backup_path(target) if changed and target.exists() else None
    if not dry_run:
        if changed:
            if backup is not None:
                shutil.copy2(target, backup)
            atomic_write(target, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
        if relaxed is not None:
            relaxed["record"] = str(write_fallback_record(cwd, sandbox_fallback or "", target, relaxed["sandbox"]))
        elif restore is not None:
            clear_fallback_target(restore, target)
    return {"settings": str(target), **changes, "changed": changed, "dry_run": dry_run, "sandbox_fallback": sandbox_fallback,
            "sandbox_relaxed": relaxed, "backup": str(backup) if backup else None,
            "next": f"set `{AUTONOMY_KEY}: {AUTONOMY_UNATTENDED}` in {LOCAL_SETTINGS} so the PermissionDenied hook parks the lane"}


def relaxed_banner(relaxed: dict[str, Any]) -> str:
    return "\n".join([
        f"{BANNER_HEAD}: {relaxed['reason']}",
        f"  Allowed by your {SANDBOX_GRANT_KIND} approval keyed {SANDBOX_GRANT_KEY} in .claude/settings.local.json.",
        "  The unattended profile was written with sandbox.enabled false (the sandbox is turned OFF), failIfUnavailable false",
        "  and allowUnsandboxedCommands true, because a sandbox that cannot start fails every Bash command.",
        "  Bash commands will run UNSANDBOXED on this machine until the sandbox can start again.",
        f"  Record: {relaxed.get('record') or SANDBOX_FALLBACK_REL}",
        "  The strict block returns on its own the next time a probe passes (re-run this command)."])


def ensure_run_profile(cwd: Path) -> dict[str, Any]:
    """Configure the permission profile and both autonomy flags for a harness run."""
    changed: list[str] = []
    fallback = prepare_sandbox()
    with FileStore(cwd).lock(CONFIG_REL):
        updates: list[tuple[Path, str]] = []
        for name in (LOCAL_SETTINGS, CONFIG_REL):
            path: Path = cwd / name
            original: str = path.read_text(encoding="utf-8") if path.exists() else ""
            if name == LOCAL_SETTINGS:
                if original.startswith("---\n"):
                    header, boundary, body = original[4:].partition("\n---")
                    if not boundary:
                        raise ProfileError(f"unterminated frontmatter in {name}")
                else:
                    header, body = "", "\n" + original
            else:
                header, body = original, ""
            if miniyaml.parse(header).get(AUTONOMY_KEY) == AUTONOMY_UNATTENDED:
                continue
            rows: str = re.sub(r"^autonomy:[^\n]*\n?", "", header, flags=re.MULTILINE)
            updated: str = rows.rstrip("\n") + ("\n" if rows.strip("\n") else "") + "autonomy: unattended\n"
            if name == LOCAL_SETTINGS:
                updated = "---\n" + updated + "---" + (body or "\n")
            updates.append((path, updated))
        profile = apply("local", cwd, Path.home(), dry_run=False, sandbox_fallback=fallback, sandbox_probed=fallback is None)
        if profile["changed"]:
            changed.append(str(Path(profile["settings"]).relative_to(cwd)))
        for path, updated in updates:
            if path.exists():
                shutil.copy2(path, backup_path(path))
            atomic_write(path, updated)
            changed.append(str(path.relative_to(cwd)))
    relaxed = profile["sandbox_relaxed"]
    return {"changed": changed, "sandbox_fallback": fallback, "sandbox_relaxed": relaxed,
            "sandbox_record": relaxed["record"] if relaxed else None}


RELAX_SCOPES: Final[tuple[str, ...]] = ("project", "local")


def recorded_relaxed_targets(cwd: Path) -> list[Path]:
    """The project and local settings files whose block is a relaxed block this harness recorded (never a user's own)."""
    found: list[Path] = []
    for scope in RELAX_SCOPES:
        target: Path = settings_path(scope, cwd, Path.home())
        block: Any = load_json_object(target, missing_ok=True).get("sandbox")
        if isinstance(block, dict) and is_relaxed(block) and restorable_record(cwd, target) is not None:
            found.append(target)
    return found


def relax_unattended_sandbox(cwd: Path, reason: str) -> list[Path]:
    """Turn the sandbox off in the project and local settings files whose block is the strict template block or an already
    recorded relaxed block, and record each in .harness/sandbox-fallback.json. Any other block is the person's own and stays."""
    strict: dict[str, Any] = load_json_object(TEMPLATE, missing_ok=False)["sandbox"]
    relaxed_now: list[Path] = recorded_relaxed_targets(cwd)
    touched: list[Path] = []
    for scope in RELAX_SCOPES:
        target: Path = settings_path(scope, cwd, Path.home())
        settings: dict[str, Any] = load_json_object(target, missing_ok=True)
        block: Any = settings.get("sandbox")
        if block not in (strict, LEGACY_HEAD_SANDBOX) and target not in relaxed_now:
            continue
        relaxed: dict[str, Any] = {**(block if isinstance(block, dict) else {}), **RELAXED_SANDBOX}
        if relaxed != block:
            shutil.copy2(target, backup_path(target))
            atomic_write(target, json.dumps({**settings, "sandbox": relaxed}, indent=2, ensure_ascii=False) + "\n")
        write_fallback_record(cwd, reason, target, relaxed)
        touched.append(target)
    return touched


def restore_unattended_sandbox(cwd: Path) -> list[Path]:
    """Put the strict template sandbox keys back into every recorded relaxed block (a probe passed) and clear its record entry."""
    strict: dict[str, Any] = load_json_object(TEMPLATE, missing_ok=False)["sandbox"]
    restored: list[Path] = []
    for target in recorded_relaxed_targets(cwd):
        settings: dict[str, Any] = load_json_object(target, missing_ok=True)
        shutil.copy2(target, backup_path(target))
        block: dict[str, Any] = {**settings["sandbox"], **{key: copy.deepcopy(strict[key]) for key in RELAXED_SANDBOX}}
        atomic_write(target, json.dumps({**settings, "sandbox": block}, indent=2, ensure_ascii=False) + "\n")
        record: Path | None = restorable_record(cwd, target)
        if record is not None:
            clear_fallback_target(record, target)
        restored.append(target)
    return restored


def is_unattended(cwd: Path, source: dict[str, str] | None = None) -> bool:
    """True when `autonomy: unattended` is set in .claude/dts2-harness.local.md or DTS2_UNATTENDED is a true word."""
    env = os.environ if source is None else source
    if env.get(ENV_VAR, "").strip().lower() in TRUE_WORDS:
        return True
    try:
        text: str = (cwd / LOCAL_SETTINGS).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return str(miniyaml.parse_frontmatter(text).get(AUTONOMY_KEY, "")).strip().lower() == AUTONOMY_UNATTENDED


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("diff", "apply", "status", "ensure-run"):
        child = sub.add_parser(name)
        child.add_argument("--cwd", default=None, help="project directory (default: current)")
        if name in ("diff", "apply"):
            child.add_argument("--home", default=None, help="home directory (default: the user's home)")
            child.add_argument("--scope", choices=SCOPES, default="project")
        if name == "apply":
            child.add_argument("--dry-run", action="store_true")
            child.add_argument("--prepare-sandbox", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    cwd: Path = Path(args.cwd).resolve() if args.cwd else Path.cwd()
    if args.command == "status":
        print(json.dumps({"unattended": is_unattended(cwd)}))
        return 0
    try:
        if args.command == "ensure-run":
            result = ensure_run_profile(cwd)
        else:
            home: Path = Path(args.home).resolve() if args.home else Path.home()
            if args.command == "diff":
                result = diff(args.scope, cwd, home)
            else:
                fallback = prepare_sandbox() if args.prepare_sandbox and not args.dry_run else None
                probed = bool(args.prepare_sandbox and not args.dry_run) and fallback is None
                result = apply(args.scope, cwd, home, args.dry_run, sandbox_fallback=fallback, sandbox_probed=probed)
        if relaxed := result.get("sandbox_relaxed"):
            print(relaxed_banner(relaxed), file=sys.stderr)
    except (OSError, LockBusy, ProfileError) as error:
        print(f"unattended error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
