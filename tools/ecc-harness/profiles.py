#!/usr/bin/env python3
"""ECC Harness hook profiles (minimal | standard | strict) and runtime hook control.

Python 3.9+ standard library only.
Priority order for profile resolution:
  1. Environment variable ECC_HOOK_PROFILE (minimal | standard | strict, case-insensitive)
  2. Optional read-only config file (ECC_CONFIG_PATH or ~/.local/share/ecc-harness/config.json)
  3. Default "standard"

Invalid profile values always fall back safely to "standard" without raising.
Individual hooks can be disabled via ECC_DISABLED_HOOKS (comma-separated) unioned with
config.json's `disabled_hooks` array.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple, Union

try:
    from . import redact as _redact
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import redact as _redact


VALID_PROFILES: Tuple[str, ...] = ("minimal", "standard", "strict")
DEFAULT_PROFILE = "standard"

ENV_PROFILE = "ECC_HOOK_PROFILE"
ENV_DISABLED_HOOKS = "ECC_DISABLED_HOOKS"
ENV_CONFIG_PATH = "ECC_CONFIG_PATH"
ENV_SHIELD_GUARD_FORCE = "ECC_SHIELD_GUARD_FORCE"

_HOOK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# Declarative profile membership (used by install_hooks.py --profile and status display).
HOOK_PROFILES: Dict[str, FrozenSet[str]] = {
    "pre-compact": frozenset({"minimal", "standard", "strict"}),
    "post-compact": frozenset({"minimal", "standard", "strict"}),
    "instinct-inject": frozenset({"standard", "strict"}),
    "instinct-observe-fail": frozenset({"standard", "strict"}),
    "instinct-observe-end": frozenset({"standard", "strict"}),
    "prompt-gate": frozenset({"strict"}),
    "shield-pretool": frozenset({"strict"}),
}

# Runtime activation matrix.
# Note: prompt-gate is opt-in during standard install (--with-prompt-gate), so if explicitly
# installed while profile is standard/unset, it remains enabled at runtime in advisory mode
# (switching to enforce by default under strict, and off under minimal).
# Conversely, shield-pretool is strictly active only under strict (or ECC_SHIELD_GUARD_FORCE=1).
_RUNTIME_HOOK_PROFILES: Dict[str, FrozenSet[str]] = {
    "pre-compact": frozenset({"minimal", "standard", "strict"}),
    "post-compact": frozenset({"minimal", "standard", "strict"}),
    "instinct-inject": frozenset({"standard", "strict"}),
    "instinct-observe-fail": frozenset({"standard", "strict"}),
    "instinct-observe-end": frozenset({"standard", "strict"}),
    "instinct-observe-prompt": frozenset({"standard", "strict"}),
    "prompt-gate": frozenset({"standard", "strict"}),
    "shield-pretool": frozenset({"strict"}),
}

ALL_KNOWN_HOOK_IDS: Tuple[str, ...] = tuple(HOOK_PROFILES.keys())


def is_valid_profile(value: Any) -> bool:
    """Return True if value is a supported profile string (case-insensitive)."""
    if not isinstance(value, str):
        return False
    return value.strip().lower() in VALID_PROFILES


def normalize_profile(value: Any, default: str = DEFAULT_PROFILE) -> str:
    """Normalize a profile name; safely fall back to default ('standard') on invalid input."""
    fallback = default if default in VALID_PROFILES else DEFAULT_PROFILE
    if not isinstance(value, str):
        return fallback
    cleaned = value.strip().lower()
    return cleaned if cleaned in VALID_PROFILES else fallback


def get_config_path(override: Optional[Union[str, Path]] = None) -> Path:
    """Resolve optional ecc-harness config.json path (read-only during runtime hooks)."""
    if override is not None and str(override).strip():
        return Path(str(override)).expanduser()
    env_path = os.environ.get(ENV_CONFIG_PATH, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".local" / "share" / "ecc-harness" / "config.json"


def load_config(config_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Read-only, fail-safe loader for ecc-harness config.json.

    Never creates files or directories, refuses symlinks, and returns {} on missing/corrupt input.
    """
    try:
        path = get_config_path(config_path)
        if path.is_symlink() or not path.is_file():
            return {}
        raw = path.read_bytes()[:65536]
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def parse_hook_id_list(raw: Any) -> List[str]:
    """Parse a comma-separated string or iterable of hook IDs into a deduplicated sorted list."""
    tokens: List[str] = []
    if isinstance(raw, str):
        for part in raw.split(","):
            tok = part.strip().lower()
            if tok and tok != "none" and _HOOK_ID_RE.fullmatch(tok):
                tokens.append(tok)
    elif isinstance(raw, (list, tuple, set, frozenset)):
        for item in raw:
            if isinstance(item, str):
                tok = item.strip().lower()
                if tok and tok != "none" and _HOOK_ID_RE.fullmatch(tok):
                    tokens.append(tok)
    return sorted(set(tokens))


def _refuse_protected_config_target(target: Path) -> Path:
    """Block symlink targets/ancestors and protected Claude config/skills paths (case-insensitive safe)."""
    return _redact.refuse_protected_claude_path(target, check_settings=True, label="config")


def save_config(
    data: Dict[str, Any],
    config_path: Optional[Union[str, Path]] = None,
) -> Path:
    """Atomically write validated ecc-harness config.json (only for explicit CLI config commands)."""
    if not isinstance(data, dict):
        raise ValueError("Config payload must be a JSON object")

    raw_profile = data.get("profile", DEFAULT_PROFILE)
    if not is_valid_profile(raw_profile):
        raise ValueError(
            f"Invalid profile {raw_profile!r}; expected one of {', '.join(VALID_PROFILES)}"
        )
    profile = normalize_profile(raw_profile)
    disabled_hooks = parse_hook_id_list(data.get("disabled_hooks", []))

    target = get_config_path(config_path)
    safe_target = _refuse_protected_config_target(target)

    payload: Dict[str, Any] = {
        "version": 1,
        "profile": profile,
        "disabled_hooks": disabled_hooks,
        "updated_at": _redact.iso_kst(),
    }
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    return _redact.atomic_write_text(safe_target, rendered, base_dir=safe_target.parent)


def resolve_profile_info(config_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Resolve effective profile, its source, and config metadata without ever raising."""
    cfg_path = get_config_path(config_path)
    cfg_exists = False
    try:
        cfg_exists = cfg_path.is_file() and not cfg_path.is_symlink()
    except OSError:
        cfg_exists = False

    cfg = load_config(cfg_path)
    raw_env = os.environ.get(ENV_PROFILE)
    env_trimmed = raw_env.strip() if isinstance(raw_env, str) else ""

    if env_trimmed:
        if is_valid_profile(env_trimmed):
            profile = normalize_profile(env_trimmed)
            source = "env"
        else:
            profile = DEFAULT_PROFILE
            source = "env-fallback"
    elif "profile" in cfg:
        raw_cfg_prof = cfg.get("profile")
        if is_valid_profile(raw_cfg_prof):
            profile = normalize_profile(raw_cfg_prof)
            source = "config"
        else:
            profile = DEFAULT_PROFILE
            source = "config-fallback"
    else:
        profile = DEFAULT_PROFILE
        source = "default"

    env_disabled = parse_hook_id_list(os.environ.get(ENV_DISABLED_HOOKS, ""))
    cfg_disabled = parse_hook_id_list(cfg.get("disabled_hooks", []))
    disabled = sorted(set(env_disabled) | set(cfg_disabled))

    return {
        "profile": profile,
        "source": source,
        "env_profile": env_trimmed or None,
        "config_path": str(cfg_path),
        "config_exists": cfg_exists,
        "config_profile": cfg.get("profile") if isinstance(cfg.get("profile"), str) else None,
        "disabled_hooks": disabled,
        "env_disabled_hooks": env_disabled,
        "config_disabled_hooks": cfg_disabled,
    }


def get_active_profile(config_path: Optional[Union[str, Path]] = None) -> str:
    """Return effective active hook profile ('minimal' | 'standard' | 'strict')."""
    try:
        return str(resolve_profile_info(config_path=config_path)["profile"])
    except Exception:
        return DEFAULT_PROFILE


def get_disabled_hooks(config_path: Optional[Union[str, Path]] = None) -> FrozenSet[str]:
    """Return union of ECC_DISABLED_HOOKS and config.json disabled_hooks."""
    try:
        return frozenset(resolve_profile_info(config_path=config_path)["disabled_hooks"])
    except Exception:
        return frozenset()


def _is_shield_guard_forced() -> bool:
    raw = os.environ.get(ENV_SHIELD_GUARD_FORCE, "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def explain_hook_state(
    hook_id: str,
    profile: Optional[str] = None,
    config_path: Optional[Union[str, Path]] = None,
) -> Tuple[bool, str]:
    """Return (enabled, human_reason) for a hook_id under current or supplied profile."""
    hid = (hook_id or "").strip().lower()
    eff_profile = normalize_profile(profile) if profile is not None else get_active_profile(config_path)
    disabled = get_disabled_hooks(config_path)

    if hid in disabled:
        return False, "disabled via ECC_DISABLED_HOOKS/config"

    if hid == "shield-pretool" and _is_shield_guard_forced():
        return True, f"forced via {ENV_SHIELD_GUARD_FORCE}=1"

    allowed_profiles = _RUNTIME_HOOK_PROFILES.get(hid, frozenset({"standard", "strict"}))
    if eff_profile in allowed_profiles:
        if hid == "prompt-gate":
            mode = resolve_prompt_gate_default_mode(profile=eff_profile)
            return True, f"active in {eff_profile} (default mode={mode})"
        return True, f"active in {eff_profile}"
    return False, f"inactive in {eff_profile} (requires {', '.join(sorted(allowed_profiles))})"


def is_hook_enabled(
    hook_id: str,
    profile: Optional[str] = None,
    config_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Return True if hook_id should execute at runtime under current profile/disabled settings."""
    try:
        enabled, _ = explain_hook_state(hook_id, profile=profile, config_path=config_path)
        return enabled
    except Exception:
        return True


def get_hooks_for_profile(profile: str) -> List[str]:
    """Return ordered hook IDs belonging to a declarative install profile."""
    norm = normalize_profile(profile)
    return [hid for hid in ALL_KNOWN_HOOK_IDS if norm in HOOK_PROFILES[hid]]


def resolve_prompt_gate_default_mode(
    profile: Optional[str] = None,
    config_path: Optional[Union[str, Path]] = None,
) -> str:
    """Return default prompt-gate mode for active profile: strict -> enforce, else advisory."""
    eff_profile = normalize_profile(profile) if profile is not None else get_active_profile(config_path)
    return "enforce" if eff_profile == "strict" else "advisory"


def describe_profile_state(config_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Return structured status snapshot of active profile, disabled hooks, and per-hook runtime states."""
    info = resolve_profile_info(config_path=config_path)
    eff_profile = info["profile"]
    hook_states: Dict[str, Dict[str, Any]] = {}
    for hid in ALL_KNOWN_HOOK_IDS:
        enabled, reason = explain_hook_state(hid, profile=eff_profile, config_path=config_path)
        hook_states[hid] = {
            "enabled": enabled,
            "reason": reason,
            "profiles": sorted(HOOK_PROFILES[hid]),
        }
    info["hook_states"] = hook_states
    return info


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="profiles.py",
        description="Inspect ECC Harness hook profile state (read-only).",
    )
    parser.add_argument("--config", default=None, help="Optional config.json path override")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    state = describe_profile_state(config_path=args.config)
    if args.as_json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(f"ECC Hook Profile: {state['profile']} (source={state['source']})")
        print(f"Config path: {state['config_path']} (exists={state['config_exists']})")
        disabled_str = ", ".join(state["disabled_hooks"]) if state["disabled_hooks"] else "(none)"
        print(f"Disabled hooks: {disabled_str}")
        for hid in ALL_KNOWN_HOOK_IDS:
            hs = state["hook_states"][hid]
            flag = "ACTIVE" if hs["enabled"] else "INACTIVE"
            print(f"  - {hid:22s} : {flag:8s} ({hs['reason']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
