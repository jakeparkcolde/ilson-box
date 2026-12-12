#!/usr/bin/env python3
"""Idempotent, non-destructive Claude Code settings.json hook installer for ECC Harness.

Python 3.9+ standard library only.
- Defaults to --dry-run (0 writes).
- Never deletes or overwrites non-ECC existing user hooks.
- Marks managed entries with '# ecc-harness:<id>' so install/uninstall/migration are strictly scoped and idempotent.
- Validates harness scripts exist and refuses ephemeral worktree paths on --apply unless --allow-worktree is given.
- Creates a timestamped raw backup before mutating, writes atomically, verifies after write, and rolls back on failure.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from . import profiles as _profiles
    from . import redact as _redact
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import profiles as _profiles
    import redact as _redact


MARKER_RE = re.compile(r"#\s*ecc-harness:([a-z0-9-]+)(?:\s|$)")
REQUIRED_HARNESS_SCRIPTS = ("context_gate.py", "instinct.py", "profiles.py", "shield.py")
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_NEEDS_QUOTE_RE = re.compile(r'[\s/"\'$`&|;<>()^%!]')


def _is_windows_path(raw: str) -> bool:
    """Return True if raw looks like a Windows drive/UNC/backslash path."""
    if not isinstance(raw, str) or not raw:
        return False
    return bool(_WIN_DRIVE_PATH_RE.match(raw) or "\\" in raw)


def _quote_windows_arg(arg: str) -> str:
    """Normalize Windows backslashes to '/' and double-quote safely for Git Bash, cmd.exe, and shlex.split."""
    normalized = arg.replace("\\", "/") if _is_windows_path(arg) else arg
    if not normalized or _WIN_NEEDS_QUOTE_RE.search(normalized):
        escaped = (
            normalized.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
        return f'"{escaped}"'
    return normalized


def _build_hook_command(
    argv: Sequence[str],
    marker_id: str,
    *,
    windows: Optional[bool] = None,
) -> str:
    """Construct a safely quoted hook command line with trailing '# ecc-harness:<id>' marker.

    Uses POSIX shlex.quote on POSIX paths. On Windows (or when any argument is a Windows path),
    normalizes backslashes to forward slashes and double-quotes paths so Git Bash, cmd.exe,
    and shield.py's shlex.split all parse space-free and spaced Windows paths without stripping separators.
    """
    args = [str(a) for a in argv]
    use_windows = (
        windows
        if windows is not None
        else (os.name == "nt" or any(_is_windows_path(a) for a in args))
    )
    if use_windows:
        cmd = " ".join(_quote_windows_arg(a) for a in args)
    else:
        cmd = " ".join(shlex.quote(a) for a in args)
    return f"{cmd} # ecc-harness:{marker_id}"


def resolve_default_python() -> str:
    """Resolve deterministic absolute Python path (prefers /usr/bin/python3 on macOS, sys.executable on Windows)."""
    if sys.platform == "darwin" and os.path.isfile("/usr/bin/python3"):
        return "/usr/bin/python3"
    if os.name == "nt":
        return os.path.realpath(sys.executable)
    found = shutil.which("python3")
    if found:
        return os.path.realpath(found)
    return os.path.realpath(sys.executable)


def is_worktree_path(harness_dir: Path) -> Tuple[bool, str]:
    """Detect whether harness_dir resides in an ephemeral worktree (/orca/workspaces/ or git worktree)."""
    try:
        resolved = harness_dir.expanduser().resolve()
    except OSError:
        resolved = harness_dir.expanduser()

    parts = resolved.parts
    for idx in range(len(parts) - 1):
        if parts[idx] == "orca" and parts[idx + 1] == "workspaces":
            return True, f"path is under /orca/workspaces/: {resolved}"

    if resolved.is_dir():
        try:
            proc = subprocess.run(
                ["git", "-C", str(resolved), "rev-parse", "--git-dir", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    raw_git_dir, raw_common_dir = lines[0], lines[1]
                    gd = (
                        Path(raw_git_dir).resolve()
                        if os.path.isabs(raw_git_dir)
                        else (resolved / raw_git_dir).resolve()
                    )
                    cd = (
                        Path(raw_common_dir).resolve()
                        if os.path.isabs(raw_common_dir)
                        else (resolved / raw_common_dir).resolve()
                    )
                    if gd != cd:
                        return True, f"git worktree detected (--git-dir={gd} != --git-common-dir={cd})"
        except (OSError, subprocess.SubprocessError):
            pass

    return False, ""


def validate_harness_dir(
    harness_dir: Path,
    allow_worktree: bool = False,
    strict: bool = False,
) -> List[str]:
    """Check required scripts exist and guard against ephemeral worktrees.

    When strict=True (--apply), raises ValueError on missing scripts or disallowed worktree.
    When strict=False (--dry-run), returns warning strings without raising.
    """
    warnings: List[str] = []
    hdir = harness_dir.expanduser()

    missing: List[str] = []
    for script_name in REQUIRED_HARNESS_SCRIPTS:
        script_path = hdir / script_name
        if not script_path.is_file():
            missing.append(str(script_path))

    if missing:
        msg = f"Missing required ECC harness script(s): {', '.join(missing)}"
        if strict:
            raise ValueError(msg)
        warnings.append(msg)

    in_wt, wt_reason = is_worktree_path(hdir)
    if in_wt:
        msg = (
            f"Refusing ephemeral worktree harness path ({wt_reason}); "
            "run from main checkout or pass --allow-worktree explicitly."
        )
        if strict and not allow_worktree:
            raise ValueError(msg)
        warnings.append(f"Worktree harness path detected ({wt_reason})")

    return warnings


def build_hook_specs(
    harness_dir: Path,
    python_bin: Optional[str] = None,
    with_prompt_gate: bool = False,
    with_shield_guard: bool = False,
    profile: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Build the ordered list of managed ECC hook definitions.

    Matcher=None omits the 'matcher' key from the hook group (matching Claude Code schema
    and live ~/.claude/settings.json conventions for SessionEnd and UserPromptSubmit).
    When `profile` is None, retains legacy default behavior (5 standard hooks + optional flags).
    When `profile` is specified ('minimal' | 'standard' | 'strict'), selects that profile's hook set
    ('strict' automatically includes both prompt-gate and shield-pretool).
    """
    hdir = harness_dir.expanduser().resolve()
    py_exec = python_bin if python_bin else resolve_default_python()
    cg_path = str(hdir / "context_gate.py")
    inst_path = str(hdir / "instinct.py")
    shld_path = str(hdir / "shield.py")

    all_specs: List[Dict[str, Any]] = [
        {
            "id": "pre-compact",
            "event": "PreCompact",
            "matcher": "*",
            "command": _build_hook_command([py_exec, cg_path, "pre-compact"], "pre-compact"),
            "timeout": 10,
        },
        {
            "id": "post-compact",
            "event": "SessionStart",
            "matcher": "compact",
            "command": _build_hook_command([py_exec, cg_path, "post-compact"], "post-compact"),
            "timeout": 5,
        },
        {
            "id": "instinct-inject",
            "event": "SessionStart",
            "matcher": "*",
            "command": _build_hook_command([py_exec, inst_path, "context-inject"], "instinct-inject"),
            "timeout": 5,
        },
        {
            "id": "instinct-observe-fail",
            "event": "PostToolUseFailure",
            "matcher": "*",
            "command": _build_hook_command(
                [py_exec, inst_path, "observe-hook", "--event", "PostToolUseFailure"],
                "instinct-observe-fail",
            ),
            "timeout": 5,
        },
        {
            "id": "instinct-observe-end",
            "event": "SessionEnd",
            "matcher": None,
            "command": _build_hook_command(
                [py_exec, inst_path, "observe-hook", "--event", "SessionEnd"],
                "instinct-observe-end",
            ),
            "timeout": 5,
        },
        {
            "id": "prompt-gate",
            "event": "UserPromptSubmit",
            "matcher": None,
            "command": _build_hook_command([py_exec, cg_path, "prompt-gate"], "prompt-gate"),
            "timeout": 5,
        },
        {
            "id": "shield-pretool",
            "event": "PreToolUse",
            "matcher": "Bash|Write|Edit",
            "command": _build_hook_command([py_exec, shld_path, "guard-hook"], "shield-pretool"),
            "timeout": 5,
        },
    ]

    if profile is not None:
        if not _profiles.is_valid_profile(profile):
            raise ValueError(
                f"Invalid profile {profile!r}; expected one of {', '.join(_profiles.VALID_PROFILES)}"
            )
        selected_ids = set(_profiles.get_hooks_for_profile(profile))
    else:
        selected_ids = {
            "pre-compact",
            "post-compact",
            "instinct-inject",
            "instinct-observe-fail",
            "instinct-observe-end",
        }

    if with_prompt_gate:
        selected_ids.add("prompt-gate")
    if with_shield_guard:
        selected_ids.add("shield-pretool")

    return [spec for spec in all_specs if spec["id"] in selected_ids]


def extract_marker_id(command: Any) -> Optional[str]:
    if not isinstance(command, str):
        return None
    m = MARKER_RE.search(command)
    return m.group(1) if m else None


def find_installed_markers(settings: Dict[str, Any]) -> Dict[str, List[Tuple[str, str]]]:
    """Return mapping marker_id -> list of (event, command) found in settings['hooks']."""
    found: Dict[str, List[Tuple[str, str]]] = {}
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return found
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            hlist = grp.get("hooks")
            if not isinstance(hlist, list):
                continue
            for hook in hlist:
                if not isinstance(hook, dict):
                    continue
                cmd = hook.get("command")
                mid = extract_marker_id(cmd)
                if mid:
                    found.setdefault(mid, []).append((event, str(cmd)))
    return found


def count_non_ecc_hooks(settings: Dict[str, Any]) -> List[Tuple[str, Optional[str], str]]:
    """Snapshot all non-ECC hook entries (event, matcher, command) for preservation verification."""
    items: List[Tuple[str, Optional[str], str]] = []
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return items
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            matcher = grp.get("matcher")
            hlist = grp.get("hooks")
            if not isinstance(hlist, list):
                continue
            for hook in hlist:
                if not isinstance(hook, dict):
                    continue
                cmd = hook.get("command")
                if extract_marker_id(cmd) is None:
                    items.append((event, matcher, str(cmd)))
    return items


def _remove_cross_event_markers(
    hooks: Dict[str, Any],
    target_event_by_id: Dict[str, str],
) -> List[Dict[str, str]]:
    """Remove any managed marker id sitting under a stale/different event before install."""
    migrated: List[Dict[str, str]] = []
    empty_events: List[str] = []

    for ev, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        ev_touched = False
        new_groups: List[Any] = []
        for grp in groups:
            if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                new_groups.append(grp)
                continue
            grp_touched = False
            kept_hooks: List[Any] = []
            for h in grp["hooks"]:
                mid = extract_marker_id(h.get("command")) if isinstance(h, dict) else None
                if mid is not None and mid in target_event_by_id and target_event_by_id[mid] != ev:
                    grp_touched = True
                    ev_touched = True
                    migrated.append(
                        {"id": mid, "from_event": ev, "to_event": target_event_by_id[mid]}
                    )
                    continue
                kept_hooks.append(h)

            if grp_touched:
                if kept_hooks:
                    grp["hooks"] = kept_hooks
                    new_groups.append(grp)
            else:
                new_groups.append(grp)

        if ev_touched:
            if new_groups:
                hooks[ev] = new_groups
            else:
                empty_events.append(ev)

    for ev in empty_events:
        del hooks[ev]

    return migrated


def _make_group(matcher: Optional[str], hook_obj: Dict[str, Any]) -> Dict[str, Any]:
    if matcher is None:
        return {"hooks": [hook_obj]}
    return {"matcher": matcher, "hooks": [hook_obj]}


def _matcher_matches(existing_grp: Dict[str, Any], desired_matcher: Optional[str]) -> bool:
    if desired_matcher is None:
        return "matcher" not in existing_grp
    return existing_grp.get("matcher") == desired_matcher


def _prune_unselected_ecc_markers(
    hooks: Dict[str, Any],
    keep_ids: Sequence[str],
) -> List[Dict[str, str]]:
    """Remove ECC-managed markers not present in keep_ids while preserving all non-ECC hooks."""
    keep_set = set(keep_ids)
    removed: List[Dict[str, str]] = []
    empty_events: List[str] = []

    for ev, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        ev_touched = False
        new_groups: List[Any] = []
        for grp in groups:
            if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                new_groups.append(grp)
                continue
            grp_touched = False
            kept_hooks: List[Any] = []
            for h in grp["hooks"]:
                mid = extract_marker_id(h.get("command")) if isinstance(h, dict) else None
                if mid is not None and mid not in keep_set:
                    grp_touched = True
                    ev_touched = True
                    removed.append({"event": ev, "id": mid, "command": str(h.get("command", ""))})
                    continue
                kept_hooks.append(h)

            if grp_touched:
                if kept_hooks:
                    grp["hooks"] = kept_hooks
                    new_groups.append(grp)
            else:
                new_groups.append(grp)

        if ev_touched:
            if new_groups:
                hooks[ev] = new_groups
            else:
                empty_events.append(ev)

    for ev in empty_events:
        del hooks[ev]

    return removed


def plan_install(
    settings: Dict[str, Any],
    specs: Sequence[Dict[str, Any]],
    prune_other_ecc: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return (new_settings, plan_summary) without mutating the input dict."""
    updated = copy.deepcopy(settings)
    hooks = updated.get("hooks")
    if hooks is None:
        hooks = {}
        updated["hooks"] = hooks
    if not isinstance(hooks, dict):
        raise ValueError("settings.json 'hooks' field must be a JSON object")

    # Migrate any managed marker left over in another event to prevent cross-event duplicates.
    target_event_by_id = {spec["id"]: spec["event"] for spec in specs}
    migrated = _remove_cross_event_markers(hooks, target_event_by_id)
    removed = _prune_unselected_ecc_markers(hooks, list(target_event_by_id.keys())) if prune_other_ecc else []

    added: List[Dict[str, str]] = []
    modified: List[Dict[str, str]] = []
    unchanged: List[Dict[str, str]] = []
    deduped: List[Dict[str, str]] = []

    for spec in specs:
        event = spec["event"]
        mid = spec["id"]
        desired_matcher: Optional[str] = spec.get("matcher")
        desired_hook = {
            "type": "command",
            "command": spec["command"],
            "timeout": spec["timeout"],
        }

        groups = hooks.get(event)
        if groups is None:
            groups = []
            hooks[event] = groups
        if not isinstance(groups, list):
            raise ValueError(f"settings.json hooks['{event}'] must be a list")

        # Locate any existing entries carrying this exact marker id
        matches: List[Tuple[int, int]] = []
        for gi, grp in enumerate(groups):
            if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                continue
            for hi, h in enumerate(grp["hooks"]):
                if isinstance(h, dict) and extract_marker_id(h.get("command")) == mid:
                    matches.append((gi, hi))

        if not matches:
            groups.append(_make_group(desired_matcher, desired_hook))
            added.append({"event": event, "id": mid, "command": spec["command"]})
        else:
            first_gi, first_hi = matches[0]
            existing_grp = groups[first_gi]
            existing_hook = existing_grp["hooks"][first_hi]
            sole_in_group = len(existing_grp["hooks"]) == 1
            if (
                existing_hook.get("type") == desired_hook["type"]
                and existing_hook.get("command") == desired_hook["command"]
                and existing_hook.get("timeout") == desired_hook["timeout"]
                and (not sole_in_group or _matcher_matches(existing_grp, desired_matcher))
            ):
                unchanged.append({"event": event, "id": mid})
            else:
                existing_grp["hooks"][first_hi] = desired_hook
                if sole_in_group:
                    if desired_matcher is None:
                        existing_grp.pop("matcher", None)
                    else:
                        existing_grp["matcher"] = desired_matcher
                modified.append({"event": event, "id": mid, "command": spec["command"]})

            # Remove extra duplicates in reverse index order
            for dup_gi, dup_hi in reversed(matches[1:]):
                groups[dup_gi]["hooks"].pop(dup_hi)
                deduped.append({"event": event, "id": mid})
                if not groups[dup_gi]["hooks"]:
                    groups.pop(dup_gi)

    summary = {
        "action": "install",
        "added": added,
        "modified": modified,
        "unchanged": unchanged,
        "deduped": deduped,
        "migrated": migrated,
        "removed": removed,
        "changed": bool(added or modified or deduped or migrated or removed),
    }
    return updated, summary


def plan_uninstall(settings: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Remove only '# ecc-harness:*' hooks while preserving all other hooks 100%."""
    updated = copy.deepcopy(settings)
    hooks = updated.get("hooks")
    if not isinstance(hooks, dict):
        return updated, {"action": "uninstall", "removed": [], "changed": False}

    removed: List[Dict[str, str]] = []
    empty_events_to_delete: List[str] = []

    for event, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        event_had_ecc = False
        new_groups: List[Any] = []
        for grp in groups:
            if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                new_groups.append(grp)
                continue
            grp_had_ecc = False
            kept_hooks: List[Any] = []
            for h in grp["hooks"]:
                if isinstance(h, dict):
                    mid = extract_marker_id(h.get("command"))
                    if mid is not None:
                        grp_had_ecc = True
                        event_had_ecc = True
                        removed.append({"event": event, "id": mid, "command": str(h.get("command", ""))})
                        continue
                kept_hooks.append(h)

            if grp_had_ecc:
                if kept_hooks:
                    grp["hooks"] = kept_hooks
                    new_groups.append(grp)
                # else: group existed solely for ECC hook -> drop empty group
            else:
                new_groups.append(grp)

        if event_had_ecc:
            if new_groups:
                hooks[event] = new_groups
            else:
                empty_events_to_delete.append(event)

    for ev in empty_events_to_delete:
        del hooks[ev]

    return updated, {
        "action": "uninstall",
        "removed": removed,
        "changed": bool(removed),
    }


def _create_backup(settings_path: Path, raw_bytes: bytes) -> Path:
    """Create timestamped raw backup alongside settings.json without overwriting existing backups."""
    stamp = _redact.now_kst().strftime("%Y%m%d-%H%M%S")
    base_name = f"settings.before-ecc-harness-{stamp}.json"
    candidate = settings_path.parent / base_name
    counter = 2
    while candidate.exists() or candidate.is_symlink():
        candidate = settings_path.parent / f"settings.before-ecc-harness-{stamp}-{counter}.json"
        counter += 1
    _redact.atomic_write_text(
        candidate,
        raw_bytes.decode("utf-8"),
        base_dir=settings_path.parent,
    )
    return candidate


def _load_settings(settings_path: Path) -> Tuple[Dict[str, Any], bytes, bool]:
    if settings_path.is_symlink():
        raise ValueError(f"Refusing to operate on symlink settings file: {settings_path}")
    if not settings_path.exists():
        return {}, b"{}\n", False
    raw_bytes = settings_path.read_bytes()
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("settings.json root must be a JSON object")
    return data, raw_bytes, True


def _verify_after_write(
    settings_path: Path,
    expected_non_ecc: List[Tuple[str, Optional[str], str]],
    expected_ids: Sequence[str],
    expect_removed: bool = False,
    exact_ecc_ids: bool = False,
) -> Dict[str, Any]:
    """Re-parse settings.json from disk and verify integrity, markers, and non-ECC preservation."""
    reparsed = json.loads(settings_path.read_text(encoding="utf-8"))
    if not isinstance(reparsed, dict):
        raise ValueError("Post-write verification failed: root is not a JSON object")

    actual_non_ecc = count_non_ecc_hooks(reparsed)
    if actual_non_ecc != expected_non_ecc:
        raise ValueError(
            f"Post-write verification failed: non-ECC hooks changed ({len(expected_non_ecc)} -> {len(actual_non_ecc)})"
        )

    markers = find_installed_markers(reparsed)
    if expect_removed:
        if markers:
            raise ValueError(f"Post-write verification failed: lingering ECC markers: {sorted(markers.keys())}")
    else:
        for mid in expected_ids:
            occurrences = markers.get(mid, [])
            if len(occurrences) != 1:
                raise ValueError(
                    f"Post-write verification failed: expected exactly 1 entry for {mid}, got {len(occurrences)}"
                )
        if exact_ecc_ids and sorted(markers.keys()) != sorted(expected_ids):
            raise ValueError(
                f"Post-write verification failed: ECC marker mismatch ({sorted(markers.keys())} != {sorted(expected_ids)})"
            )

    return {
        "reparsed_ok": True,
        "non_ecc_hooks_preserved": len(actual_non_ecc),
        "ecc_markers_present": sorted(markers.keys()),
    }


def apply_config_changes(
    *,
    set_profile: Optional[str] = None,
    disable_hooks: Optional[str] = None,
    config_path: Optional[Path] = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Preview or atomically save ecc-harness config.json (profile / disabled_hooks)."""
    target_path = _profiles.get_config_path(config_path)
    cfg_exists = target_path.is_file() and not target_path.is_symlink()
    existing = _profiles.load_config(target_path)
    existing_profile = (
        _profiles.normalize_profile(existing.get("profile"))
        if _profiles.is_valid_profile(existing.get("profile"))
        else _profiles.DEFAULT_PROFILE
    )
    existing_disabled = _profiles.parse_hook_id_list(existing.get("disabled_hooks", []))

    if set_profile is not None:
        if not _profiles.is_valid_profile(set_profile):
            raise ValueError(
                f"Invalid profile {set_profile!r}; expected one of {', '.join(_profiles.VALID_PROFILES)}"
            )
        next_profile = _profiles.normalize_profile(set_profile)
    else:
        next_profile = existing_profile

    if disable_hooks is not None:
        next_disabled = _profiles.parse_hook_id_list(disable_hooks)
    else:
        next_disabled = existing_disabled

    changed = (not cfg_exists) or (existing.get("profile") != next_profile) or (existing_disabled != next_disabled)
    result: Dict[str, Any] = {
        "mode": "config",
        "dry_run": dry_run,
        "config_path": str(target_path),
        "existed": cfg_exists,
        "before": {
            "profile": existing.get("profile") if cfg_exists else None,
            "disabled_hooks": existing_disabled,
        },
        "after": {
            "profile": next_profile,
            "disabled_hooks": next_disabled,
        },
        "changed": changed,
        "writes": 0,
    }
    if dry_run or not changed:
        return result

    _profiles.save_config(
        {"profile": next_profile, "disabled_hooks": next_disabled},
        config_path=target_path,
    )
    result["writes"] = 1
    return result


def apply_changes(
    settings_path: Path,
    mode: str,
    harness_dir: Path,
    python_bin: Optional[str] = None,
    with_prompt_gate: bool = False,
    dry_run: bool = True,
    allow_worktree: bool = False,
    profile: Optional[str] = None,
    with_shield_guard: bool = False,
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run status, dry-run, apply, or uninstall against settings_path."""
    warnings: List[str] = []
    if mode == "install":
        warnings = validate_harness_dir(
            harness_dir=harness_dir,
            allow_worktree=allow_worktree,
            strict=(not dry_run),
        )

    specs = build_hook_specs(
        harness_dir=harness_dir,
        python_bin=python_bin,
        with_prompt_gate=with_prompt_gate,
        with_shield_guard=with_shield_guard,
        profile=profile,
    )
    settings, raw_bytes, existed = _load_settings(settings_path)
    non_ecc_before = count_non_ecc_hooks(settings)
    markers_before = find_installed_markers(settings)

    if mode == "status":
        all_known_specs = build_hook_specs(
            harness_dir=harness_dir,
            python_bin=python_bin,
            with_prompt_gate=True,
            with_shield_guard=True,
        )
        prof_state = _profiles.describe_profile_state(config_path=config_path)
        hook_runtime_map = prof_state["hook_states"]
        rows = []
        for s in all_known_specs:
            occ = markers_before.get(s["id"], [])
            rt = hook_runtime_map.get(s["id"], {"enabled": True, "reason": "", "profiles": []})
            rows.append(
                {
                    "id": s["id"],
                    "event": s["event"],
                    "matcher": s.get("matcher"),
                    "optional": s["id"] in ("prompt-gate", "shield-pretool"),
                    "profiles": rt.get("profiles", []),
                    "installed": len(occ) > 0,
                    "count": len(occ),
                    "runtime_enabled": bool(rt.get("enabled", True)),
                    "runtime_reason": str(rt.get("reason", "")),
                }
            )
        return {
            "mode": "status",
            "settings": str(settings_path),
            "exists": existed,
            "non_ecc_hooks": len(non_ecc_before),
            "profile": prof_state,
            "hooks": rows,
            "warnings": warnings,
            "writes": 0,
        }

    if mode == "uninstall":
        updated, summary = plan_uninstall(settings)
    else:
        updated, summary = plan_install(settings, specs, prune_other_ecc=(profile is not None))

    result: Dict[str, Any] = {
        "mode": mode,
        "dry_run": dry_run,
        "profile": _profiles.normalize_profile(profile) if profile is not None else None,
        "settings": str(settings_path),
        "non_ecc_hooks_before": len(non_ecc_before),
        "summary": summary,
        "warnings": warnings,
        "backup_path": None,
        "writes": 0,
    }

    if dry_run or not summary["changed"]:
        return result

    backup_path = _create_backup(settings_path, raw_bytes) if existed else None
    rendered = json.dumps(updated, ensure_ascii=False, indent=2) + "\n"
    try:
        _redact.atomic_write_text(settings_path, rendered, base_dir=settings_path.parent)
        verify = _verify_after_write(
            settings_path=settings_path,
            expected_non_ecc=non_ecc_before,
            expected_ids=[s["id"] for s in specs],
            expect_removed=(mode == "uninstall"),
            exact_ecc_ids=(mode == "install" and profile is not None),
        )
    except Exception:
        # Roll back atomically to exact prior raw bytes if post-write verification fails.
        if existed:
            try:
                _redact.atomic_write_text(
                    settings_path,
                    raw_bytes.decode("utf-8"),
                    base_dir=settings_path.parent,
                )
            except Exception:
                pass
        raise

    result["backup_path"] = str(backup_path) if backup_path else None
    result["writes"] = 1
    result["verification"] = verify
    return result


def _format_report(res: Dict[str, Any]) -> str:
    mode = res["mode"]
    if mode == "config":
        tag = "DRY-RUN (0 writes)" if res["dry_run"] else ("APPLIED" if res["writes"] else "NO-OP (already up to date)")
        lines = [
            f"ECC Hook Config [{tag}]",
            f"  Config: {res['config_path']} (existed={res['existed']})",
            f"  Profile: {res['before']['profile'] or '(default)'} -> {res['after']['profile']}",
            f"  Disabled hooks: {res['before']['disabled_hooks'] or '(none)'} -> {res['after']['disabled_hooks'] or '(none)'}",
        ]
        return "\n".join(lines)

    if mode == "status":
        prof = res.get("profile", {})
        disabled_str = ", ".join(prof.get("disabled_hooks", [])) or "(none)"
        lines = [
            f"ECC Hook Status — {res['settings']} (exists={res['exists']}, non-ECC hooks={res['non_ecc_hooks']})",
            f"  Active profile: {prof.get('profile', 'standard')} (source={prof.get('source', 'default')})",
            f"  Config file: {prof.get('config_path', '')} (exists={prof.get('config_exists', False)})",
            f"  Disabled hooks: {disabled_str}",
        ]
        for row in res["hooks"]:
            opt = " [optional]" if row["optional"] else ""
            ev_label = f"{row['event']}({row['matcher']})" if row.get("matcher") else row["event"]
            state = f"INSTALLED (x{row['count']})" if row["installed"] else "not installed"
            rt_tag = "ACTIVE" if row.get("runtime_enabled", True) else "INACTIVE"
            rt_reason = row.get("runtime_reason", "")
            lines.append(
                f"  - {ev_label:28s} ecc-harness:{row['id']:22s} : {state:15s} | runtime={rt_tag:8s} ({rt_reason}){opt}"
            )
        return "\n".join(lines)

    summary = res["summary"]
    tag = "DRY-RUN (0 writes)" if res["dry_run"] else ("APPLIED" if res["writes"] else "NO-OP (already up to date)")
    prof_label = f" | profile={res['profile']}" if res.get("profile") else ""
    lines = [
        f"ECC Hook Installer [{mode.upper()}{prof_label} | {tag}]",
        f"  Settings: {res['settings']}",
        f"  Existing non-ECC hooks preserved: {res['non_ecc_hooks_before']}",
    ]
    for w in res.get("warnings", []):
        lines.append(f"  WARNING: {w}")
    if mode == "install":
        removed_cnt = len(summary.get("removed", []))
        lines.append(
            f"  Plan: add={len(summary['added'])}, modify={len(summary['modified'])}, "
            f"migrated={len(summary.get('migrated', []))}, removed={removed_cnt}, "
            f"unchanged={len(summary['unchanged'])}, deduped={len(summary['deduped'])}"
        )
        for item in summary.get("migrated", []):
            lines.append(f"    > [{item['from_event']} -> {item['to_event']}] ecc-harness:{item['id']} (migrated)")
        for item in summary["added"]:
            lines.append(f"    + [{item['event']}] {item['command']}")
        for item in summary["modified"]:
            lines.append(f"    ~ [{item['event']}] {item['command']}")
        for item in summary.get("removed", []):
            lines.append(f"    - [{item['event']}] ecc-harness:{item['id']} (pruned by profile)")
        for item in summary["unchanged"]:
            lines.append(f"    = [{item['event']}] ecc-harness:{item['id']} (unchanged)")
    else:
        lines.append(f"  Plan: remove={len(summary['removed'])}")
        for item in summary["removed"]:
            lines.append(f"    - [{item['event']}] ecc-harness:{item['id']}")

    if res.get("backup_path"):
        lines.append(f"  Backup: {res['backup_path']}")
    if res.get("verification"):
        v = res["verification"]
        lines.append(
            f"  Verified: reparsed_ok={v['reparsed_ok']}, "
            f"non_ecc_preserved={v['non_ecc_hooks_preserved']}, "
            f"ecc_markers={v['ecc_markers_present']}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_hooks.py",
        description="Idempotent, non-destructive ECC Harness hook installer for ~/.claude/settings.json",
    )
    parser.add_argument(
        "--settings",
        default=str(Path.home() / ".claude/settings.json"),
        help="Target Claude settings.json path (default: ~/.claude/settings.json)",
    )
    parser.add_argument(
        "--harness-dir",
        default=str(Path(__file__).resolve().parent),
        help="Directory containing context_gate.py, instinct.py, profiles.py, and shield.py",
    )
    parser.add_argument(
        "--python",
        dest="python_bin",
        default=None,
        help="Python executable for hook commands (default: /usr/bin/python3 on macOS, else absolute python3)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without writing (default when --apply/--uninstall/--status are omitted)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply ECC hook or config changes with backup/atomic replace and verification",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove only '# ecc-harness:*' entries while preserving all other hooks",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show installation and runtime profile status of managed ECC hooks (read-only)",
    )
    parser.add_argument(
        "--profile",
        choices=list(_profiles.VALID_PROFILES),
        default=None,
        help="Select hook set by profile (minimal | standard | strict; strict auto-includes prompt-gate & shield-pretool)",
    )
    parser.add_argument(
        "--with-prompt-gate",
        action="store_true",
        help="Opt-in: also register UserPromptSubmit prompt-gate (off by default to avoid overlapping prompt_hook.py)",
    )
    parser.add_argument(
        "--with-shield-guard",
        action="store_true",
        help="Opt-in: also register PreToolUse shield-pretool guard hook (auto-included under --profile strict)",
    )
    parser.add_argument(
        "--set-profile",
        choices=list(_profiles.VALID_PROFILES),
        default=None,
        help="Preview or save default profile in config.json (dry-run by default; requires --apply to write)",
    )
    parser.add_argument(
        "--disable-hooks",
        default=None,
        help="Preview or save comma-separated disabled hook IDs in config.json (pass '' or 'none' to clear; requires --apply)",
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        default=None,
        help="Optional ecc-harness config.json path override for --status / --set-profile / --disable-hooks",
    )
    parser.add_argument(
        "--allow-worktree",
        action="store_true",
        help="Explicitly permit --apply from an ephemeral worktree path (blocked by default)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON output",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    is_config_cmd = args.set_profile is not None or args.disable_hooks is not None
    has_hook_action_flags = (
        args.profile is not None
        or bool(args.with_prompt_gate)
        or bool(args.with_shield_guard)
        or bool(args.uninstall)
    )

    if args.apply and args.uninstall:
        print("Error: --apply and --uninstall are mutually exclusive", file=sys.stderr)
        return 2
    if args.status and (args.apply or args.uninstall or is_config_cmd):
        print("Error: --status cannot be combined with --apply, --uninstall, --set-profile, or --disable-hooks", file=sys.stderr)
        return 2
    if is_config_cmd and has_hook_action_flags:
        print(
            "Error: --set-profile/--disable-hooks cannot be combined with hook install/uninstall flags "
            "(--profile, --with-prompt-gate, --with-shield-guard, --uninstall); run config and hook commands separately",
            file=sys.stderr,
        )
        return 2

    cfg_path = Path(args.config_path).expanduser() if args.config_path else None

    if is_config_cmd:
        dry_run = (not args.apply) or bool(args.dry_run)
        try:
            res = apply_config_changes(
                set_profile=args.set_profile,
                disable_hooks=args.disable_hooks,
                config_path=cfg_path,
                dry_run=dry_run,
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(_format_report(res))
        return 0

    if args.status:
        mode = "status"
        dry_run = True
    elif args.uninstall:
        mode = "uninstall"
        dry_run = bool(args.dry_run)
    elif args.apply:
        mode = "install"
        dry_run = bool(args.dry_run)
    else:
        mode = "install"
        dry_run = True

    try:
        res = apply_changes(
            settings_path=Path(args.settings).expanduser(),
            mode=mode,
            harness_dir=Path(args.harness_dir).expanduser(),
            python_bin=args.python_bin,
            with_prompt_gate=bool(args.with_prompt_gate),
            dry_run=dry_run,
            allow_worktree=bool(args.allow_worktree),
            profile=args.profile,
            with_shield_guard=bool(args.with_shield_guard),
            config_path=cfg_path,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(_format_report(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
