from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .schemas import REVIEW_MODES, get_model_family


VALID_REVIEW_MODES = frozenset({"standard-dual", "degraded-single"})
PLACEHOLDER_TOKENS = frozenset({"", "-", "—", "none", "n/a"})
TRACK_SLOT_MAP = {
    "backend": "Code: Backend",
    "frontend": "Code: Frontend",
    "visual": "Code: Visual",
}


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "babbage"


def routing_json_path() -> Path:
    return config_dir() / "routing.json"


def routing_md_path() -> Path:
    return config_dir() / "routing.md"


def _pool_cooldown_script() -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidate = repo_root / "babbage" / "scripts" / "pool-cooldown.py"
    return candidate if candidate.is_file() else None


def _cooldown_ledger_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "babbage" / "cooldowns.json"


def _parse_utc(raw: str) -> datetime.datetime:
    normalized = re.sub(r"Z$", "+00:00", raw.strip())
    dt = datetime.datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError(f"Expected UTC timestamp: {raw}")
    return dt.astimezone(datetime.timezone.utc)


def cooldown_status(instances: list[str]) -> dict[str, dict[str, Any]]:
    unique = [i for i in dict.fromkeys(instances) if i and i.strip()]
    if not unique:
        return {}
    script = _pool_cooldown_script()
    if script is not None:
        proc = subprocess.run(
            [sys.executable, str(script), "status", "--instances", *unique],
            capture_output=True, text=True,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    path = _cooldown_ledger_path()
    if not path.is_file() or path.is_symlink():
        return {inst: {"status": "healthy"} for inst in unique}
    rows = json.loads(path.read_text(encoding="utf-8"))
    now = datetime.datetime.now(datetime.timezone.utc)
    result: dict[str, dict[str, Any]] = {}
    for inst in unique:
        row = rows.get(inst)
        if isinstance(row, dict) and ("until" in row or ("reset_at" in row and _parse_utc(row["reset_at"]) > now)):
            result[inst] = {"status": "cooling", **row}
        else:
            result[inst] = {"status": "healthy"}
    return result


def record_cooldown(instance_id: str, model: str, *, source: str, reset_at: str | None = None) -> dict[str, Any]:
    script = _pool_cooldown_script()
    if script is None:
        raise ValueError("pool-cooldown.py is not available in this installation")
    cmd = [
        sys.executable, str(script), "record",
        "--instance-id", instance_id, "--model", model,
        "--reason", "quota-exhausted", "--source", source,
    ]
    if reset_at:
        cmd.extend(["--reset-at", reset_at])
    else:
        cmd.extend(["--until", "manual-user-lift"])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError((proc.stderr or proc.stdout).strip() or "Failed to record cooldown")
    return json.loads(proc.stdout)


def clear_cooldown(instance_id: str, if_record: str) -> dict[str, Any]:
    script = _pool_cooldown_script()
    if script is None:
        raise ValueError("pool-cooldown.py is not available in this installation")
    proc = subprocess.run(
        [
            sys.executable, str(script), "clear",
            "--instance-id", instance_id, "--if-record", if_record, "--confirmed-by", "user",
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise ValueError((proc.stderr or proc.stdout).strip() or "Failed to clear cooldown")
    return json.loads(proc.stdout)


def _strip_code(cell: str) -> str:
    text = cell.strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        text = text[1:-1].strip()
    return text


def import_markdown_routing(md_path: Path) -> dict[str, Any]:
    if md_path.is_symlink() or not md_path.is_file():
        raise ValueError(f"Routing markdown not found: {md_path}")
    text = md_path.read_text(encoding="utf-8")
    review_mode = "standard-dual"
    mode_match = re.search(r"(?mi)^Review Mode:\s*([a-z0-9-]+)\s*$", text)
    if mode_match:
        candidate = mode_match.group(1).strip().lower()
        if candidate not in VALID_REVIEW_MODES:
            raise ValueError(f"Unsupported Review Mode in {md_path}: {candidate}")
        review_mode = candidate

    slots: dict[str, list[dict[str, Any]]] = {}
    in_table = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or not line.endswith("|"):
            if in_table:
                break
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) != 6:
            continue
        if cells[0].lower() == "slot" and cells[1].lower() == "instance id":
            in_table = True
            continue
        if all(set(c) <= {"-", ":", " "} for c in cells):
            continue
        if not in_table:
            continue
        raw_slot, raw_instance, raw_model, raw_effort, raw_extra, raw_family = (_strip_code(c) for c in cells)
        if raw_slot.lower().startswith("pool:"):
            slot = raw_slot.split(":", 1)[1].strip()
        else:
            slot = raw_slot
        if raw_instance.lower() in PLACEHOLDER_TOKENS or raw_model.lower() in PLACEHOLDER_TOKENS:
            continue
        extra: dict[str, Any] = {}
        if raw_extra and raw_extra.lower() not in PLACEHOLDER_TOKENS:
            parsed = json.loads(raw_extra)
            if not isinstance(parsed, dict):
                raise ValueError(f"Extra Options must be a JSON object for slot {slot}")
            extra = parsed
        family = raw_family.lower() if raw_family.lower() not in PLACEHOLDER_TOKENS else ""
        if not family:
            family = get_model_family(raw_model)
        slots.setdefault(slot, []).append({
            "instance_id": raw_instance,
            "model": raw_model,
            "effort": raw_effort,
            "extra_options": extra,
            "family": family,
        })

    if not slots:
        raise ValueError(f"No routing entries parsed from {md_path}")
    return {
        "schema_version": "1.0",
        "review_mode": review_mode,
        "default_delivery_mode": "pr",
        "slots": slots,
    }


def validate_routing_config(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("Routing config must be a JSON object")
    review_mode = str(data.get("review_mode", "standard-dual")).strip().lower()
    if review_mode not in VALID_REVIEW_MODES:
        raise ValueError(f"Invalid review_mode: {review_mode}")
    default_delivery = str(data.get("default_delivery_mode", "pr")).strip().lower()
    if default_delivery not in {"pr", "local"}:
        raise ValueError(f"Invalid default_delivery_mode: {default_delivery}")
    raw_slots = data.get("slots")
    if not isinstance(raw_slots, dict) or not raw_slots:
        raise ValueError("Routing config must include a non-empty 'slots' object")
    normalized_slots: dict[str, list[dict[str, Any]]] = {}
    for slot_name, entries in raw_slots.items():
        if not isinstance(slot_name, str) or not slot_name.strip():
            raise ValueError("Slot name must be a non-empty string")
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            raise ValueError(f"Slot {slot_name!r} must be a list of route entries")
        cleaned: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"Invalid route entry in slot {slot_name!r}")
            inst = str(entry.get("instance_id", "")).strip()
            model = str(entry.get("model", "")).strip()
            if not inst or not model:
                raise ValueError(f"Route entry in {slot_name!r} requires instance_id and model")
            family = str(entry.get("family", "")).strip().lower()
            if not family:
                family = get_model_family(model)
            extra = entry.get("extra_options", {})
            if not isinstance(extra, dict):
                raise ValueError(f"extra_options in {slot_name!r} must be an object")
            cleaned.append({
                "instance_id": inst,
                "model": model,
                "effort": str(entry.get("effort", "")).strip(),
                "extra_options": extra,
                "family": family,
            })
        if cleaned:
            normalized_slots[slot_name.strip()] = cleaned
    return {
        "schema_version": "1.0",
        "review_mode": review_mode,
        "default_delivery_mode": default_delivery,
        "slots": normalized_slots,
    }


def save_routing_config(config: dict[str, Any], path: Path | None = None) -> Path:
    validated = validate_routing_config(config)
    target = path or routing_json_path()
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError(f"Unsafe routing config path: {target}")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(json.dumps(validated, ensure_ascii=False, indent=2) + "\n")
            handle.close()
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
    return target


def load_routing_config(path: Path | None = None) -> dict[str, Any] | None:
    if path is not None:
        if path.suffix.lower() == ".md":
            return validate_routing_config(import_markdown_routing(path))
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Routing config not found: {path}")
        return validate_routing_config(json.loads(path.read_text(encoding="utf-8")))
    json_path = routing_json_path()
    if json_path.is_file() and not json_path.is_symlink():
        return validate_routing_config(json.loads(json_path.read_text(encoding="utf-8")))
    md_path = routing_md_path()
    if md_path.is_file() and not md_path.is_symlink():
        return validate_routing_config(import_markdown_routing(md_path))
    return None


def family_overrides(config: dict[str, Any] | None) -> dict[str, str]:
    if not config:
        return {}
    mapping: dict[str, str] = {}
    for entries in config.get("slots", {}).values():
        for entry in entries:
            model = entry.get("model", "").strip().lower()
            family = entry.get("family", "").strip().lower()
            if model and family:
                mapping[model] = family
    return mapping


def _find_slot(slots: dict[str, list[dict[str, Any]]], name: str) -> list[dict[str, Any]] | None:
    if name in slots:
        return slots[name]
    lower = name.lower()
    for key, entries in slots.items():
        if key.lower() == lower:
            return entries
    return None


def _pick_healthy(entries: list[dict[str, Any]], statuses: dict[str, dict[str, Any]], *, forbidden_families: set[str] | None = None) -> tuple[dict[str, Any] | None, list[str]]:
    skipped: list[str] = []
    forbidden = forbidden_families or set()
    for entry in entries:
        if entry["family"] in forbidden:
            continue
        state = statuses.get(entry["instance_id"], {"status": "healthy"})
        if state.get("status") == "cooling":
            skipped.append(entry["instance_id"])
            continue
        return entry, skipped
    return None, skipped


EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra")


def _effort_value(notation: str, worker_effort: str = "") -> str | None:
    token = notation.lower().strip()
    if token in PLACEHOLDER_TOKENS:
        return None
    match = re.fullmatch(r"(low|medium|high|xhigh|max|ultra|ultrathink|=car(?:-1)?)(?: \((floor|ceiling) (low|medium|high|xhigh|max|ultra)\))?", token)
    if not match:
        raise ValueError(f"Unknown effort notation: {notation}")
    value, bound_type, bound = match.groups()
    if value.startswith("=car"):
        baseline = _effort_value(worker_effort)
        if baseline is None:
            raise ValueError("Relative verifier effort requires a fixed worker effort")
        index = EFFORT_LEVELS.index("ultra" if baseline == "ultrathink" else baseline)
        value = EFFORT_LEVELS[max(0, index - int(value.endswith("-1")))]
    if bound:
        index = EFFORT_LEVELS.index("ultra" if value == "ultrathink" else value)
        bound_index = EFFORT_LEVELS.index(bound)
        value = EFFORT_LEVELS[(max if bound_type == "floor" else min)(index, bound_index)]
    return value


def t3_target(entry: dict[str, Any], *, worker_effort: str = "") -> dict[str, Any]:
    options = dict(entry["extra_options"])
    # Provider-specific option names belong in the local route, not in an instance ID map.
    effort_key = options.pop("effort_key", None) or "reasoningEffort"
    effort = _effort_value(entry["effort"], worker_effort)
    if effort is not None:
        options.setdefault(effort_key, effort)
    return {"instanceId": entry["instance_id"], "model": entry["model"], "options": options}


def _rotate(entries: list[dict[str, Any]], offset: int) -> list[dict[str, Any]]:
    if not entries:
        return entries
    index = offset % len(entries)
    return entries[index:] + entries[:index]


def resolve_route(
    config: dict[str, Any],
    *,
    track: str = "backend",
    task_kind: str = "CODE",
    review_mode: str = "auto",
    rotation: int = 0,
    worker_target: str | None = None,
) -> dict[str, Any]:
    slots = config["slots"]
    all_instances = [e["instance_id"] for entries in slots.values() for e in entries]
    statuses = cooldown_status(all_instances)
    kind = task_kind.upper()
    mode = review_mode.lower()
    if mode not in REVIEW_MODES:
        raise ValueError(f"Invalid review_mode: {review_mode!r}")

    if kind == "SWEEPER":
        worker_candidates = _find_slot(slots, "Sweeper") or []
    elif kind == "EXPLORE":
        worker_candidates = _find_slot(slots, "Deep Exploration") or _find_slot(slots, "Sharded Exploration") or []
    elif kind == "RUNNER":
        worker_candidates = _find_slot(slots, "Runner") or _find_slot(slots, "Gate Runner") or _find_slot(slots, "Code: Backend") or []
    else:
        canonical = TRACK_SLOT_MAP.get(track.lower(), f"Code: {track}")
        worker_candidates = _find_slot(slots, canonical) or _find_slot(slots, "Code: Backend") or []

    if worker_target:
        worker_candidates = [e for e in worker_candidates if f"{e['instance_id']}/{e['model']}" == worker_target]
        if not worker_candidates:
            raise ValueError(f"Worker target {worker_target} is not configured for track={track}")
    worker, skipped = _pick_healthy(_rotate(worker_candidates, rotation), statuses)
    if worker is None:
        raise ValueError(f"No healthy worker route available for kind={kind}, track={track}, target={worker_target or 'any'} (cooling: {skipped})")

    if mode == "lite":
        if kind != "CODE":
            raise ValueError("Lite requires CODE")
        return {"worker": worker, "verifiers": [], "review_mode": mode, "skipped_cooling": skipped}

    if kind in {"EXPLORE", "RUNNER"}:
        return {
            "worker": worker,
            "verifiers": [],
            "review_mode": "single",
            "skipped_cooling": skipped,
        }

    if kind == "SWEEPER" and mode != "dual":
        sv_candidates = _find_slot(slots, "Sweeper Verifier") or _find_slot(slots, "Review Primary 1") or []
        verifier, v_skipped = _pick_healthy(_rotate(sv_candidates, rotation), statuses, forbidden_families={worker["family"]})
        skipped.extend(v_skipped)
        if verifier is None:
            raise ValueError(f"No cross-family Sweeper Verifier available (worker family: {worker['family']})")
        return {
            "worker": worker,
            "verifiers": [verifier],
            "review_mode": "single",
            "skipped_cooling": list(dict.fromkeys(skipped)),
        }

    eff_mode = mode
    if eff_mode == "auto":
        eff_mode = "dual" if config.get("review_mode") == "standard-dual" else "single"
    needed = 2 if eff_mode == "dual" else 1

    review_pool: list[dict[str, Any]] = []
    review_slots = ("Review Primary 1", "Review Primary 2", "Review Fallback")
    if kind == "SWEEPER":
        review_slots = ("Sweeper Verifier", *review_slots)
    for slot_name in review_slots:
        entries = _find_slot(slots, slot_name)
        if entries:
            review_pool.extend(_rotate(entries, rotation))

    chosen_verifiers: list[dict[str, Any]] = []
    used_families = {worker["family"]}
    for _ in range(needed):
        candidate, v_skipped = _pick_healthy(review_pool, statuses, forbidden_families=used_families)
        skipped.extend(v_skipped)
        if candidate is None:
            break
        chosen_verifiers.append(candidate)
        used_families.add(candidate["family"])

    if len(chosen_verifiers) < needed:
        raise ValueError(
            f"Need {needed} distinct cross-family verifier(s) for review_mode={eff_mode}, "
            f"found {len(chosen_verifiers)} (worker family={worker['family']})"
        )
    return {
        "worker": worker,
        "verifiers": chosen_verifiers,
        "review_mode": eff_mode,
        "skipped_cooling": list(dict.fromkeys(skipped)),
    }
