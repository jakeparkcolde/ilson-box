#!/usr/bin/env python3
"""ECC Continuous Learning v2.1 — Project-isolated automatic instinct learning.

Python 3.9+ standard library only.
Storage layout under ECC_INSTINCT_ROOT (default: ~/.local/share/instincts):
  - projects/<project_id>/instincts.json
  - projects/<project_id>/observations.jsonl
  - global/instincts.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from . import profiles as _profiles
    from . import redact as _redact
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import profiles as _profiles
    import redact as _redact


MIN_CONFIDENCE = 0.3
MAX_CONFIDENCE = 0.9
REPEAT_DELTA = 0.15
DECAY_DELTA = 0.1
DEFAULT_CONFIDENCE = 0.4
PROMOTE_MIN_PROJECTS = 2
HIGH_CONFIDENCE_THRESHOLD = 0.7
MAX_EVIDENCE = 10
MAX_STDIN_BYTES = 1024 * 1024
MAX_TRANSCRIPT_TAIL_BYTES = 128 * 1024
MAX_OBSERVATIONS_TAIL_BYTES = 64 * 1024
MAX_REDACT_INPUT_CHARS = 8192

_CORRECTION_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("ko_dont_do_that", re.compile(r"그렇게\s*하지\s*말고|하지\s*말고|하지\s*마")),
    ("ko_from_now_on", re.compile(r"앞으로는|앞으로\s+\S+")),
    ("ko_instead", re.compile(r"대신\s+\S+|말고\s+\S+")),
    ("ko_always_never", re.compile(r"항상\s+\S+|절대\s+\S+|꼭\s+\S+|기억해")),
    (
        "en_directive",
        re.compile(
            r"(?i)\b(?:never|always|don't|do not|stop doing|instead of|from now on|make sure to|remember to)\b"
        ),
    ),
)

_ID_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]+")
_TOKEN_RE = re.compile(r"[A-Za-z0-9가-힣_-]{2,}")

_OBSERVE_EVENT_HOOK_ID: Dict[str, str] = {
    "PostToolUseFailure": "instinct-observe-fail",
    "SessionEnd": "instinct-observe-end",
    "UserPromptSubmit": "instinct-observe-prompt",
}


def get_instinct_root(override: Optional[str] = None) -> Path:
    """Resolve the instinct storage root directory."""
    raw = override or os.environ.get("ECC_INSTINCT_ROOT") or str(Path.home() / ".local/share/instincts")
    return Path(raw).expanduser()


def clamp_confidence(value: float) -> float:
    """Clamp confidence strictly to [0.3, 0.9]; non-finite values fall back to DEFAULT_CONFIDENCE."""
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return DEFAULT_CONFIDENCE
    if not math.isfinite(fval):
        return DEFAULT_CONFIDENCE
    return round(max(MIN_CONFIDENCE, min(MAX_CONFIDENCE, fval)), 4)


def normalize_key(trigger: str, action: str) -> Tuple[str, str]:
    """Build canonical comparison key for (trigger, action)."""
    t = " ".join((trigger or "").strip().lower().split())
    a = " ".join((action or "").strip().lower().split())
    return (t, a)


def compute_instinct_id(trigger: str, action: str, domain: str = "general", explicit_id: Optional[str] = None) -> str:
    """Return sanitized explicit id or deterministic slug+hash id."""
    if explicit_id:
        cleaned = _ID_SANITIZE_RE.sub("-", explicit_id.strip()).strip("-_")
        if cleaned:
            return cleaned[:64]
    norm_t, norm_a = normalize_key(trigger, action)
    digest = hashlib.sha256(f"{norm_t}\n{norm_a}".encode("utf-8")).hexdigest()[:10]
    dom = _redact.safe_slug(domain, fallback="general", max_len=20)
    return f"{dom}-{digest}"


def _extract_instinct_list(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("instincts"), list):
        return [item for item in raw["instincts"] if isinstance(item, dict)]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _load_json_safe(path: Path) -> Any:
    if not path.exists() or path.is_symlink():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _project_store_paths(root: Path, project_id: str) -> Tuple[Path, Path]:
    safe_pid = _ID_SANITIZE_RE.sub("", project_id)[:32] or "unknown"
    proj_dir = root / "projects" / safe_pid
    return proj_dir / "instincts.json", proj_dir / "observations.jsonl"


def _global_store_path(root: Path) -> Path:
    return root / "global" / "instincts.json"


def _append_evidence(existing: List[str], new_item: Optional[str]) -> List[str]:
    items = [_redact.redact_text(x) for x in existing if isinstance(x, str) and x.strip()]
    if new_item:
        red = _redact.redact_text(new_item).strip()
        if red and (not items or items[-1] != red):
            items.append(red)
    return items[-MAX_EVIDENCE:]


def _dedupe_list(items: Sequence[str]) -> List[str]:
    seen: List[str] = []
    for item in items:
        if isinstance(item, str) and item and item not in seen:
            seen.append(item)
    return seen


def record_instinct(
    cwd: Optional[str],
    trigger: str,
    action: str,
    domain: str = "general",
    evidence: Optional[str] = None,
    confidence: float = DEFAULT_CONFIDENCE,
    explicit_id: Optional[str] = None,
    contradict: bool = False,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create or reinforce/decay a project-scoped instinct atomically."""
    store_root = root if root is not None else get_instinct_root()
    proj = _redact.resolve_project(cwd)
    project_id = proj["project_id"]
    project_name = proj["project_name"]

    red_trigger = _redact.redact_text(trigger).strip()
    red_action = _redact.redact_text(action).strip()
    red_domain = _redact.safe_slug(_redact.redact_text(domain or "general"), fallback="general", max_len=32)
    red_evidence = _redact.redact_text(evidence).strip() if evidence else None

    if not red_trigger or not red_action:
        raise ValueError("Both trigger and action must be non-empty")

    instinct_path, _ = _project_store_paths(store_root, project_id)
    target_key = normalize_key(red_trigger, red_action)
    target_id = compute_instinct_id(red_trigger, red_action, red_domain, explicit_id=explicit_id)
    now = _redact.iso_kst()

    result_holder: Dict[str, Any] = {}

    def _updater(current: Any) -> Dict[str, Any]:
        items = _extract_instinct_list(current)
        matched: Optional[Dict[str, Any]] = None
        for item in items:
            if explicit_id and item.get("id") == target_id:
                matched = item
                break
            if normalize_key(str(item.get("trigger", "")), str(item.get("action", ""))) == target_key:
                matched = item
                break

        if matched is not None:
            old_conf = float(matched.get("confidence", DEFAULT_CONFIDENCE))
            delta = -DECAY_DELTA if contradict else REPEAT_DELTA
            matched["confidence"] = clamp_confidence(old_conf + delta)
            matched["observations_count"] = int(matched.get("observations_count", 1)) + 1
            matched["evidence"] = _append_evidence(matched.get("evidence", []), red_evidence)
            matched["seen_projects"] = _dedupe_list(list(matched.get("seen_projects", [])) + [project_id])
            if domain and domain != "general":
                matched["domain"] = red_domain
            matched["updated_at"] = now
            result_holder["instinct"] = dict(matched)
            result_holder["status"] = "decayed" if contradict else "reinforced"
        else:
            initial_conf = clamp_confidence(confidence - DECAY_DELTA if contradict else confidence)
            created: Dict[str, Any] = {
                "id": target_id,
                "trigger": red_trigger,
                "action": red_action,
                "domain": red_domain,
                "confidence": initial_conf,
                "scope": "project",
                "project_id": project_id,
                "project_name": project_name,
                "seen_projects": [project_id],
                "evidence": _append_evidence([], red_evidence),
                "observations_count": 1,
                "created_at": now,
                "updated_at": now,
            }
            items.append(created)
            result_holder["instinct"] = dict(created)
            result_holder["status"] = "created"

        return {
            "version": 1,
            "scope": "project",
            "project_id": project_id,
            "project_name": project_name,
            "root": proj["root"],
            "updated_at": now,
            "instincts": items,
        }

    _redact.locked_update_json(
        instinct_path,
        updater=_updater,
        default_factory=lambda: {"version": 1, "scope": "project", "instincts": []},
        base_dir=store_root,
        redact=True,
    )
    return result_holder


def load_project_instincts(project_id: str, root: Optional[Path] = None) -> List[Dict[str, Any]]:
    store_root = root if root is not None else get_instinct_root()
    instinct_path, _ = _project_store_paths(store_root, project_id)
    return _extract_instinct_list(_load_json_safe(instinct_path))


def load_global_instincts(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    store_root = root if root is not None else get_instinct_root()
    return _extract_instinct_list(_load_json_safe(_global_store_path(store_root)))


def load_all_project_instincts(root: Optional[Path] = None) -> Dict[str, List[Dict[str, Any]]]:
    store_root = root if root is not None else get_instinct_root()
    projects_dir = store_root / "projects"
    out: Dict[str, List[Dict[str, Any]]] = {}
    if not projects_dir.is_dir() or projects_dir.is_symlink():
        return out
    for child in sorted(projects_dir.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        inst_file = child / "instincts.json"
        items = _extract_instinct_list(_load_json_safe(inst_file))
        if items:
            out[child.name] = items
    return out


def find_promotion_candidates(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Find project instincts seen across >= 2 distinct projects."""
    store_root = root if root is not None else get_instinct_root()
    all_projects = load_all_project_instincts(store_root)
    global_items = load_global_instincts(store_root)
    global_keys = {
        normalize_key(str(item.get("trigger", "")), str(item.get("action", ""))): item
        for item in global_items
    }

    groups: Dict[Tuple[str, str], List[Tuple[str, Dict[str, Any]]]] = {}
    for pid, items in all_projects.items():
        for item in items:
            key = normalize_key(str(item.get("trigger", "")), str(item.get("action", "")))
            if not key[0] or not key[1]:
                continue
            groups.setdefault(key, []).append((pid, item))

    candidates: List[Dict[str, Any]] = []
    for key, entries in groups.items():
        project_ids: List[str] = []
        project_names: List[str] = []
        ids: List[str] = []
        evidence: List[str] = []
        max_conf = MIN_CONFIDENCE
        total_obs = 0
        representative = entries[0][1]

        for pid, item in entries:
            for sp in _dedupe_list([pid] + list(item.get("seen_projects", []))):
                if sp not in project_ids:
                    project_ids.append(sp)
            pname = str(item.get("project_name", ""))
            if pname and pname not in project_names:
                project_names.append(pname)
            iid = str(item.get("id", ""))
            if iid and iid not in ids:
                ids.append(iid)
            conf = clamp_confidence(float(item.get("confidence", DEFAULT_CONFIDENCE)))
            if conf >= max_conf:
                max_conf = conf
                representative = item
            total_obs += int(item.get("observations_count", 1))
            for ev in item.get("evidence", []):
                if isinstance(ev, str) and ev and ev not in evidence:
                    evidence.append(ev)

        if len(project_ids) < PROMOTE_MIN_PROJECTS:
            continue

        already_global = key in global_keys
        existing_global_projects = (
            list(global_keys[key].get("seen_projects", [])) if already_global else []
        )
        candidates.append(
            {
                "id": compute_instinct_id(
                    str(representative.get("trigger", "")),
                    str(representative.get("action", "")),
                    str(representative.get("domain", "general")),
                ),
                "source_ids": ids,
                "trigger": str(representative.get("trigger", "")),
                "action": str(representative.get("action", "")),
                "domain": str(representative.get("domain", "general")),
                "confidence": max_conf,
                "seen_projects": sorted(project_ids),
                "project_names": project_names,
                "observations_count": total_obs,
                "evidence": evidence[-MAX_EVIDENCE:],
                "already_global": already_global,
                "needs_update": (not already_global)
                or (set(project_ids) - set(existing_global_projects) != set()),
            }
        )

    candidates.sort(key=lambda x: (-float(x["confidence"]), -len(x["seen_projects"]), x["id"]))
    return candidates


def promote_instincts(
    target_id: Optional[str] = None,
    auto: bool = False,
    dry_run: bool = False,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Promote eligible multi-project instincts into global/instincts.json without duplicates."""
    store_root = root if root is not None else get_instinct_root()
    candidates = find_promotion_candidates(store_root)

    selected: List[Dict[str, Any]] = []
    if target_id:
        for cand in candidates:
            if cand["id"] == target_id or target_id in cand["source_ids"]:
                selected.append(cand)
        if not selected:
            return {
                "ok": False,
                "error": f"No eligible promotion candidate matching id '{target_id}' (requires >= {PROMOTE_MIN_PROJECTS} distinct projects)",
                "promoted": [],
                "updated": [],
                "skipped": [],
            }
    elif auto or target_id is None:
        selected = candidates

    if dry_run or not selected:
        return {
            "ok": True,
            "dry_run": dry_run,
            "candidates": selected,
            "promoted": [],
            "updated": [],
            "skipped": [],
        }

    promoted: List[Dict[str, Any]] = []
    updated: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    now = _redact.iso_kst()

    def _updater(current: Any) -> Dict[str, Any]:
        items = _extract_instinct_list(current)
        by_key = {
            normalize_key(str(it.get("trigger", "")), str(it.get("action", ""))): it
            for it in items
        }

        for cand in selected:
            key = normalize_key(cand["trigger"], cand["action"])
            existing = by_key.get(key)
            if existing is not None:
                merged_projects = sorted(set(existing.get("seen_projects", [])) | set(cand["seen_projects"]))
                new_conf = clamp_confidence(max(float(existing.get("confidence", DEFAULT_CONFIDENCE)), cand["confidence"]))
                merged_ev = _dedupe_list(list(existing.get("evidence", [])) + list(cand["evidence"]))[-MAX_EVIDENCE:]
                changed = (
                    merged_projects != sorted(set(existing.get("seen_projects", [])))
                    or new_conf != float(existing.get("confidence", DEFAULT_CONFIDENCE))
                    or merged_ev != list(existing.get("evidence", []))
                )
                if changed:
                    existing["seen_projects"] = merged_projects
                    existing["confidence"] = new_conf
                    existing["observations_count"] = max(
                        int(existing.get("observations_count", 1)), int(cand["observations_count"])
                    )
                    existing["evidence"] = merged_ev
                    existing["updated_at"] = now
                    updated.append(dict(existing))
                else:
                    skipped.append(dict(existing))
            else:
                new_item: Dict[str, Any] = {
                    "id": cand["id"],
                    "trigger": cand["trigger"],
                    "action": cand["action"],
                    "domain": cand["domain"],
                    "confidence": clamp_confidence(cand["confidence"]),
                    "scope": "global",
                    "project_id": "global",
                    "project_name": "global",
                    "seen_projects": sorted(cand["seen_projects"]),
                    "evidence": list(cand["evidence"])[-MAX_EVIDENCE:],
                    "observations_count": int(cand["observations_count"]),
                    "created_at": now,
                    "updated_at": now,
                }
                items.append(new_item)
                by_key[key] = new_item
                promoted.append(dict(new_item))

        return {
            "version": 1,
            "scope": "global",
            "updated_at": now,
            "instincts": items,
        }

    _redact.locked_update_json(
        _global_store_path(store_root),
        updater=_updater,
        default_factory=lambda: {"version": 1, "scope": "global", "instincts": []},
        base_dir=store_root,
        redact=True,
    )
    return {
        "ok": True,
        "dry_run": False,
        "promoted": promoted,
        "updated": updated,
        "skipped": skipped,
    }


def _merge_project_and_global(
    project_items: List[Dict[str, Any]],
    global_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Combine project and global instincts, deduplicating by (trigger, action)."""
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in global_items + project_items:
        key = normalize_key(str(item.get("trigger", "")), str(item.get("action", "")))
        if not key[0] or not key[1]:
            continue
        prev = merged.get(key)
        if prev is None:
            merged[key] = dict(item)
        else:
            prev_conf = float(prev.get("confidence", 0.0))
            cur_conf = float(item.get("confidence", 0.0))
            if cur_conf > prev_conf or (cur_conf == prev_conf and item.get("scope") == "project"):
                merged[key] = dict(item)
    ordered = list(merged.values())
    ordered.sort(key=lambda x: str(x.get("updated_at", "")), reverse=True)
    ordered.sort(
        key=lambda x: (
            float(x.get("confidence", 0.0)),
            int(x.get("observations_count", 0)),
        ),
        reverse=True,
    )
    return ordered


def get_status(cwd: Optional[str] = None, root: Optional[Path] = None) -> Dict[str, Any]:
    """Gather project + global instincts, promotion candidates, and evolve candidates."""
    store_root = root if root is not None else get_instinct_root()
    proj = _redact.resolve_project(cwd)
    proj_items = load_project_instincts(proj["project_id"], store_root)
    glob_items = load_global_instincts(store_root)
    combined = _merge_project_and_global(proj_items, glob_items)
    promo_cands = find_promotion_candidates(store_root)
    evolve_cands = [
        it for it in combined if float(it.get("confidence", 0.0)) >= HIGH_CONFIDENCE_THRESHOLD
    ]
    return {
        "project": proj,
        "store_root": str(store_root),
        "project_instincts": sorted(proj_items, key=lambda x: -float(x.get("confidence", 0.0))),
        "global_instincts": sorted(glob_items, key=lambda x: -float(x.get("confidence", 0.0))),
        "all_instincts": combined,
        "promotion_candidates": promo_cands,
        "evolve_candidates": evolve_cands,
    }


def _extract_correction_matches(text: str) -> List[str]:
    matched: List[str] = []
    for name, pat in _CORRECTION_PATTERNS:
        if pat.search(text):
            matched.append(name)
    return matched


def _summarize_tool_input(tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        for k in ("command", "file_path", "path", "pattern", "url", "query"):
            if k in tool_input and tool_input[k]:
                red = _redact.redact_text(str(tool_input[k])[:MAX_REDACT_INPUT_CHARS])
                first_line = next((ln.strip() for ln in red.splitlines() if ln.strip()), "")
                return f"{k}={first_line[:160]}"
        raw_dump = json.dumps(tool_input, ensure_ascii=False)[:MAX_REDACT_INPUT_CHARS]
        return _redact.redact_text(raw_dump)[:160]
    if tool_input is None:
        return ""
    red = _redact.redact_text(str(tool_input)[:MAX_REDACT_INPUT_CHARS])
    first_line = next((ln.strip() for ln in red.splitlines() if ln.strip()), "")
    return first_line[:160]


def _count_recent_failure_signature(
    obs_path: Path,
    signature: str,
    tail_lines: int = 50,
    max_tail_bytes: int = MAX_OBSERVATIONS_TAIL_BYTES,
) -> int:
    """Count matching recent failure signatures by reading at most the last 64KB of observations.jsonl."""
    if not obs_path.is_file() or obs_path.is_symlink():
        return 0
    try:
        size = obs_path.stat().st_size
        with obs_path.open("rb") as fh:
            if size > max_tail_bytes:
                fh.seek(size - max_tail_bytes)
                fh.readline()  # discard truncated first line
            raw_bytes = fh.read(max_tail_bytes)
        lines = raw_bytes.decode("utf-8", errors="replace").splitlines()[-tail_lines:]
    except OSError:
        return 0
    count = 0
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("kind") == "tool_failure" and obj.get("signature") == signature:
            count += 1
    return count


def _extract_transcript_user_texts(transcript_path: Path) -> List[str]:
    """Read up to MAX_TRANSCRIPT_TAIL_BYTES from transcript JSONL and extract user text snippets."""
    if not transcript_path.is_file() or transcript_path.is_symlink():
        return []
    try:
        size = transcript_path.stat().st_size
        with transcript_path.open("rb") as fh:
            if size > MAX_TRANSCRIPT_TAIL_BYTES:
                fh.seek(size - MAX_TRANSCRIPT_TAIL_BYTES)
                fh.readline()  # discard partial first line
            raw_bytes = fh.read(MAX_TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return []

    texts: List[str] = []
    for raw_line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            entry = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        role = entry.get("role") or entry.get("type")
        msg = entry.get("message")
        if isinstance(msg, dict) and not role:
            role = msg.get("role")
        if role not in ("user", "human"):
            if not (isinstance(msg, dict) and msg.get("role") == "user"):
                continue
        content = msg.get("content") if isinstance(msg, dict) and "content" in msg else entry.get("content")
        if isinstance(content, str) and content.strip():
            texts.append(content.strip())
        elif isinstance(content, list):
            parts = [
                blk.get("text", "").strip()
                for blk in content
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str)
            ]
            joined = " ".join(p for p in parts if p)
            if joined:
                texts.append(joined)
    return texts


def observe_hook(event: str, payload: Dict[str, Any], root: Optional[Path] = None) -> int:
    """Process a hook event fail-safely and append redacted observations to observations.jsonl."""
    try:
        hook_id = _OBSERVE_EVENT_HOOK_ID.get(event, "instinct-observe-fail")
        if not _profiles.is_hook_enabled(hook_id):
            return 0
        if not isinstance(payload, dict):
            return 0
        store_root = root if root is not None else get_instinct_root()
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) and payload.get("cwd") else os.getcwd()
        proj = _redact.resolve_project(cwd)
        _, obs_path = _project_store_paths(store_root, proj["project_id"])
        session_id = _redact.redact_text(str(payload.get("session_id", ""))[:256])[:128]
        now = _redact.iso_kst()

        if event == "PostToolUseFailure":
            tool_name = _redact.redact_text(str(payload.get("tool_name") or payload.get("tool") or "unknown")[:256])[:64]
            err_raw = (
                payload.get("error")
                or payload.get("error_message")
                or payload.get("stderr")
                or payload.get("tool_response")
                or ""
            )
            if isinstance(err_raw, (dict, list)):
                err_str = json.dumps(err_raw, ensure_ascii=False)
            else:
                err_str = str(err_raw)
            # Redact BEFORE extracting line / truncating to prevent partial secret leaks at boundaries.
            red_err = _redact.redact_text(err_str[:MAX_REDACT_INPUT_CHARS])
            first_line = next((ln.strip() for ln in red_err.splitlines() if ln.strip()), "")[:200]
            sig_text = _redact.redact_text(f"{tool_name}: {first_line}")

            safe_obs = _redact.ensure_safe_path(store_root, obs_path)
            safe_obs.parent.mkdir(parents=True, exist_ok=True)
            lock_path = safe_obs.parent / f".{safe_obs.name}.lock"
            with _redact.file_lock(lock_path):
                prev_count = _count_recent_failure_signature(safe_obs, sig_text)
                record = {
                    "timestamp": now,
                    "event": event,
                    "session_id": session_id,
                    "project_id": proj["project_id"],
                    "project_name": proj["project_name"],
                    "kind": "tool_failure",
                    "tool_name": tool_name,
                    "signature": sig_text,
                    "input_summary": _summarize_tool_input(payload.get("tool_input")),
                    "repeat_count": prev_count + 1,
                    "repeated": (prev_count + 1) >= 2,
                }
                _redact.append_jsonl_unlocked(safe_obs, record, redact=True)

        elif event == "UserPromptSubmit":
            prompt_text = str(
                payload.get("prompt") or payload.get("user_prompt") or payload.get("message") or ""
            ).strip()
            if not prompt_text:
                return 0
            matched = _extract_correction_matches(prompt_text)
            if not matched:
                return 0
            record = {
                "timestamp": now,
                "event": event,
                "session_id": session_id,
                "project_id": proj["project_id"],
                "project_name": proj["project_name"],
                "kind": "user_correction",
                "matched_patterns": matched,
                "excerpt": _redact.redact_text(prompt_text[:MAX_REDACT_INPUT_CHARS])[:400],
            }
            _redact.locked_append_jsonl(obs_path, record, base_dir=store_root, redact=True)

        elif event == "SessionEnd":
            reason = _redact.redact_text(str(payload.get("reason") or "completed")[:256])[:64]
            corrections_logged = 0
            tpath_raw = payload.get("transcript_path")
            if isinstance(tpath_raw, str) and tpath_raw.strip():
                tpath = Path(tpath_raw).expanduser()
                user_texts = _extract_transcript_user_texts(tpath)
                for ut in user_texts[-20:]:
                    matched = _extract_correction_matches(ut)
                    if matched and corrections_logged < 5:
                        _redact.locked_append_jsonl(
                            obs_path,
                            {
                                "timestamp": now,
                                "event": event,
                                "session_id": session_id,
                                "project_id": proj["project_id"],
                                "project_name": proj["project_name"],
                                "kind": "user_correction",
                                "matched_patterns": matched,
                                "excerpt": _redact.redact_text(ut[:MAX_REDACT_INPUT_CHARS])[:400],
                            },
                            base_dir=store_root,
                            redact=True,
                        )
                        corrections_logged += 1

            summary_record = {
                "timestamp": now,
                "event": event,
                "session_id": session_id,
                "project_id": proj["project_id"],
                "project_name": proj["project_name"],
                "kind": "session_end",
                "reason": reason,
                "corrections_found": corrections_logged,
            }
            _redact.locked_append_jsonl(obs_path, summary_record, base_dir=store_root, redact=True)
    except Exception:
        return 0
    return 0


def _parse_ledger_readonly(ledger_path: Path) -> List[Dict[str, str]]:
    """Read skill-candidates/ledger.md (read-only) into structured entries."""
    if not ledger_path.is_file():
        return []
    entries: List[Dict[str, str]] = []
    try:
        lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        parts = [p.strip() for p in stripped[2:].split("|")]
        if len(parts) < 3:
            continue
        entries.append(
            {
                "date": parts[0],
                "home": parts[1],
                "signature": parts[2],
                "steps": parts[3] if len(parts) > 3 else "",
                "record": parts[4] if len(parts) > 4 else "",
                "raw": stripped,
            }
        )
    return entries


def _cross_reference_ledger(
    entries: List[Dict[str, str]],
    proj: Dict[str, str],
    instincts: List[Dict[str, Any]],
) -> List[Dict[str, str]]:
    """Find ledger lines related to the project or high-confidence instinct keywords."""
    if not entries:
        return []
    keywords = set()
    proj_name = proj["project_name"].lower()
    if len(proj_name) >= 2:
        keywords.add(proj_name)
    for inst in instincts:
        for field in ("domain", "trigger", "action"):
            for tok in _TOKEN_RE.findall(str(inst.get(field, "")).lower()):
                if len(tok) >= 3 and tok not in ("general", "always", "never", "when", "with", "that", "this"):
                    keywords.add(tok)

    matched: List[Dict[str, str]] = []
    for entry in entries:
        hay = f"{entry['home']} {entry['signature']} {entry['steps']}".lower()
        if proj_name in entry["home"].lower() or any(kw in hay for kw in keywords):
            matched.append(entry)
    return matched[:15]


def _refuse_skills_auto_install(out_path: Path) -> Path:
    """Strictly forbid writing evolved drafts inside ~/.claude/skills, settings*.json, or through non-OS symlinks."""
    return _redact.refuse_protected_claude_path(
        out_path,
        check_settings=True,
        label="evolved skill draft",
    )


def evolve_draft(
    cwd: Optional[str],
    min_confidence: float = HIGH_CONFIDENCE_THRESHOLD,
    ledger_path: Optional[str] = None,
    out_path: Optional[str] = None,
    root: Optional[Path] = None,
) -> str:
    """Generate a review-only SKILL.md draft from high-confidence instincts grouped by domain."""
    store_root = root if root is not None else get_instinct_root()
    proj = _redact.resolve_project(cwd)
    combined = _merge_project_and_global(
        load_project_instincts(proj["project_id"], store_root),
        load_global_instincts(store_root),
    )
    eligible = [it for it in combined if float(it.get("confidence", 0.0)) >= min_confidence]

    by_domain: Dict[str, List[Dict[str, Any]]] = {}
    for item in eligible:
        dom = str(item.get("domain") or "general")
        by_domain.setdefault(dom, []).append(item)

    ledger_matches: List[Dict[str, str]] = []
    if ledger_path:
        lp = Path(ledger_path).expanduser()
        ledger_matches = _cross_reference_ledger(_parse_ledger_readonly(lp), proj, eligible)

    skill_slug = f"evolved-{_redact.safe_slug(proj['project_name'], fallback='project', max_len=28)}"
    now = _redact.iso_kst()

    lines: List[str] = [
        "---",
        f"name: {skill_slug}",
        f"description: Draft skill evolved from high-confidence ECC instincts for {proj['project_name']} (review & approval required before installing).",
        "status: draft-pending-approval",
        f"generated_at: {now}",
        f"min_confidence: {min_confidence}",
        "---",
        "",
        f"# {skill_slug} (승인 검토용 SKILL.md 초안)",
        "",
        "> **주의**: 이 문서는 자동 생성된 승인 검토용 초안입니다. `~/.claude/skills/`에 자동 설치되지 않았습니다.",
        "> 사람(Jake) 검토 및 승인 후에만 공식 스킬로 승격하세요.",
        "",
        f"- 대상 프로젝트: `{proj['project_name']}` (`{proj['project_id']}`)",
        f"- 추출 기준: `confidence >= {min_confidence:.2f}` ({len(eligible)}건)",
        f"- 생성 시각: {now}",
        "",
    ]

    if not eligible:
        lines.append("## 추출된 고신뢰 인스틱트 없음")
        lines.append("")
        lines.append(f"현재 신뢰도 `{min_confidence:.2f}` 이상인 인스틱트가 없습니다.")
    else:
        lines.append("## 도메인별 학습 규칙")
        lines.append("")
        for dom in sorted(by_domain.keys()):
            lines.append(f"### Domain: `{dom}`")
            lines.append("")
            for item in by_domain[dom]:
                conf = float(item.get("confidence", 0.0))
                scope = str(item.get("scope", "project"))
                obs = int(item.get("observations_count", 1))
                trig = _redact.redact_text(item.get("trigger", ""))
                act = _redact.redact_text(item.get("action", ""))
                lines.append(f"- **[{item.get('id', 'unknown')}]** (confidence `{conf:.2f}`, scope `{scope}`, obs `{obs}`)")
                lines.append(f"  - When: {trig}")
                lines.append(f"  - Do: {act}")
                evs = item.get("evidence", [])
                if evs:
                    lines.append(f"  - Latest evidence: {_redact.redact_text(evs[-1])}")
            lines.append("")

    if ledger_matches:
        lines.append("## 기존 skill-candidates/ledger.md 교차 참조 (읽기 전용)")
        lines.append("")
        for entry in ledger_matches:
            already = " *(이미 스킬화됨)*" if "→ skill" in entry["raw"] else ""
            lines.append(
                f"- `{entry['date']}` | `{_redact.redact_text(entry['home'])}` | {_redact.redact_text(entry['signature'])}{already}"
            )
        lines.append("")

    lines.extend(
        [
            "## 승인 체크리스트",
            "",
            "- [ ] 비밀값·개인정보가 포함되지 않았는지 확인",
            "- [ ] 규칙 충돌·과잉 일반화 여부 검토",
            "- [ ] 승인 후 정식 저장소 및 `~/.claude/skills/` 링크 등록",
            "",
        ]
    )

    draft = _redact.redact_text("\n".join(lines))
    if out_path:
        dest = _refuse_skills_auto_install(Path(out_path))
        _redact.atomic_write_text(dest, draft, base_dir=dest.parent)
    return draft


def build_context_inject_payload(
    cwd: Optional[str],
    max_items: int = 5,
    max_chars: int = 1200,
    root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Build SessionStart hookSpecificOutput JSON with top high-confidence instincts."""
    if not _profiles.is_hook_enabled("instinct-inject"):
        return None
    store_root = root if root is not None else get_instinct_root()
    proj = _redact.resolve_project(cwd)
    combined = _merge_project_and_global(
        load_project_instincts(proj["project_id"], store_root),
        load_global_instincts(store_root),
    )
    high = [
        it for it in combined if float(it.get("confidence", 0.0)) >= HIGH_CONFIDENCE_THRESHOLD
    ][: max(0, int(max_items))]
    if not high or max_chars <= 0:
        return None

    header = f"[ECC Instincts | {proj['project_name']}]"
    lines: List[str] = [header]
    used = len(header)

    for item in high:
        dom = str(item.get("domain") or "general")
        conf = float(item.get("confidence", 0.0))
        scope = "G" if item.get("scope") == "global" else "P"
        trig = _redact.redact_text(item.get("trigger", "")).replace("\n", " ").strip()
        act = _redact.redact_text(item.get("action", "")).replace("\n", " ").strip()
        bullet = f"- [{scope}/{dom} {conf:.2f}] {trig} -> {act}"

        remaining = max_chars - used - 1  # -1 for newline
        if remaining <= 12:
            break
        if len(bullet) > remaining:
            bullet = bullet[: max(0, remaining - 3)].rstrip() + "..."
        lines.append(bullet)
        used += 1 + len(bullet)

    if len(lines) == 1:
        return None

    context_text = "\n".join(lines)[:max_chars]
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context_text,
        }
    }


def _read_stdin_json_safe() -> Dict[str, Any]:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read(MAX_STDIN_BYTES)
        if not raw or not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _format_status_text(st: Dict[str, Any]) -> str:
    proj = st["project"]
    lines = [
        f"ECC Instinct Status — {proj['project_name']} ({proj['project_id']})",
        f"Store root: {st['store_root']}",
        f"Project instincts: {len(st['project_instincts'])} | Global instincts: {len(st['global_instincts'])}",
        "",
    ]
    if st["all_instincts"]:
        lines.append("Instincts (sorted by confidence):")
        for it in st["all_instincts"]:
            lines.append(
                f"  - [{it.get('scope')}|{it.get('domain')}|{float(it.get('confidence', 0)):.2f}] "
                f"{it.get('id')}: {it.get('trigger')} -> {it.get('action')} "
                f"(obs={it.get('observations_count', 1)})"
            )
    else:
        lines.append("Instincts: (none)")

    lines.append("")
    lines.append(f"Promotion candidates (seen_projects >= {PROMOTE_MIN_PROJECTS}): {len(st['promotion_candidates'])}")
    for c in st["promotion_candidates"]:
        tag = "already-global" if c["already_global"] else "ready"
        lines.append(
            f"  - [{tag}|{float(c['confidence']):.2f}] {c['id']} (projects={len(c['seen_projects'])}): "
            f"{c['trigger']} -> {c['action']}"
        )

    lines.append("")
    lines.append(f"Skill evolution candidates (confidence >= {HIGH_CONFIDENCE_THRESHOLD}): {len(st['evolve_candidates'])}")
    for e in st["evolve_candidates"]:
        lines.append(f"  - [{e.get('domain')}|{float(e.get('confidence', 0)):.2f}] {e.get('id')}: {e.get('trigger')}")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="instinct.py", description="ECC Continuous Learning v2.1 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser("record", help="Record or reinforce a project-scoped instinct")
    p_rec.add_argument("--cwd", default=None, help="Project working directory")
    p_rec.add_argument("--trigger", required=True, help="When this instinct applies")
    p_rec.add_argument("--action", required=True, help="Recommended action")
    p_rec.add_argument("--domain", default="general", help="Domain tag")
    p_rec.add_argument("--evidence", default=None, help="Supporting evidence (auto-redacted)")
    p_rec.add_argument("--confidence", type=float, default=DEFAULT_CONFIDENCE, help="Initial confidence (0.3-0.9)")
    p_rec.add_argument("--id", dest="explicit_id", default=None, help="Optional explicit instinct ID")
    p_rec.add_argument("--contradict", action="store_true", help="Apply contradiction/decay (-0.1) instead of +0.15")
    p_rec.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_obs = sub.add_parser("observe-hook", help="Fail-safe hook receiver appending redacted observations")
    p_obs.add_argument(
        "--event",
        required=True,
        choices=["PostToolUseFailure", "SessionEnd", "UserPromptSubmit"],
        help="Claude hook event name",
    )

    p_st = sub.add_parser("status", help="List project + global instincts and candidates")
    p_st.add_argument("--cwd", default=None, help="Project working directory")
    p_st.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_pro = sub.add_parser("promote", help="Promote multi-project instincts to global store")
    p_pro.add_argument("--id", dest="target_id", default=None, help="Specific instinct ID to promote")
    p_pro.add_argument("--auto", action="store_true", help="Promote all eligible multi-project instincts")
    p_pro.add_argument("--dry-run", action="store_true", help="Preview promotion candidates without writing")
    p_pro.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_evo = sub.add_parser("evolve", help="Generate review-only SKILL.md draft from high-confidence instincts")
    p_evo.add_argument("--cwd", default=None, help="Project working directory")
    p_evo.add_argument("--min-confidence", type=float, default=HIGH_CONFIDENCE_THRESHOLD)
    p_evo.add_argument("--ledger", default=None, help="Optional path to skill-candidates/ledger.md (read-only)")
    p_evo.add_argument("--out", default=None, help="Optional draft output path (cannot be under ~/.claude/skills)")

    p_inj = sub.add_parser("context-inject", help="SessionStart hook: emit top high-confidence instincts")
    p_inj.add_argument("--cwd", default=None, help="Project working directory (defaults to stdin payload cwd)")
    p_inj.add_argument("--max-items", type=int, default=5)
    p_inj.add_argument("--max-chars", type=int, default=1200)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Hook commands must never crash or return non-zero even on unexpected errors.
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    is_hook_cmd = len(raw_argv) > 0 and raw_argv[0] in ("observe-hook", "context-inject")

    try:
        parser = build_parser()
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        if is_hook_cmd:
            return 0
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.command == "observe-hook":
        try:
            hook_id = _OBSERVE_EVENT_HOOK_ID.get(args.event, "instinct-observe-fail")
            if not _profiles.is_hook_enabled(hook_id):
                return 0
            payload = _read_stdin_json_safe()
            return observe_hook(args.event, payload)
        except Exception:
            return 0

    if args.command == "context-inject":
        try:
            if not _profiles.is_hook_enabled("instinct-inject"):
                return 0
            cwd = args.cwd
            if not cwd:
                payload = _read_stdin_json_safe()
                cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
            out = build_context_inject_payload(
                cwd=cwd,
                max_items=args.max_items,
                max_chars=args.max_chars,
            )
            if out:
                print(json.dumps(out, ensure_ascii=False))
        except Exception:
            return 0
        return 0

    try:
        if args.command == "record":
            res = record_instinct(
                cwd=args.cwd,
                trigger=args.trigger,
                action=args.action,
                domain=args.domain,
                evidence=args.evidence,
                confidence=args.confidence,
                explicit_id=args.explicit_id,
                contradict=args.contradict,
            )
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                inst = res["instinct"]
                print(
                    f"[{res['status']}] {inst['id']} (confidence={inst['confidence']:.2f}, "
                    f"obs={inst['observations_count']}, project={inst['project_name']})"
                )
            return 0

        if args.command == "status":
            st = get_status(cwd=args.cwd)
            if args.as_json:
                print(json.dumps(st, ensure_ascii=False, indent=2))
            else:
                print(_format_status_text(st))
            return 0

        if args.command == "promote":
            res = promote_instincts(
                target_id=args.target_id,
                auto=args.auto,
                dry_run=args.dry_run,
            )
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                if not res.get("ok"):
                    print(res.get("error", "Promotion failed"), file=sys.stderr)
                else:
                    print(
                        f"Promoted: {len(res['promoted'])}, Updated: {len(res['updated'])}, "
                        f"Skipped: {len(res['skipped'])}"
                    )
            return 0 if res.get("ok") else 1

        if args.command == "evolve":
            draft = evolve_draft(
                cwd=args.cwd,
                min_confidence=args.min_confidence,
                ledger_path=args.ledger,
                out_path=args.out,
            )
            if args.out:
                print(f"Draft written to {args.out}")
            else:
                print(draft)
            return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
