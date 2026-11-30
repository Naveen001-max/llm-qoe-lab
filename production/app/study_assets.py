"""Safe, folder-driven task and behavioural-profile discovery.

JSON, Markdown, plain-text and Python literal-constant files are parsed as data.
Python files are never imported or executed. Task files are immutable inputs once seeded.
"""
from __future__ import annotations
import ast
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "study_assets"
SUPPORTED = {".json", ".md", ".txt", ".py"}

def asset_root() -> Path:
    configured = os.getenv("STUDY_ASSETS_DIR", "").strip()
    return Path(configured).expanduser().resolve() if configured else DEFAULT_ROOT

def _frontmatter(text: str) -> tuple[dict[str, Any], str]:
    text = text.lstrip("\ufeff")
    if not text.startswith("---\n"):
        return {}, text.strip()
    parts = text.split("---", 2)
    if len(parts) != 3:
        return {}, text.strip()
    meta: dict[str, Any] = {}
    for line in parts[1].splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if value.startswith("[") or value.startswith("{") or value in {"true", "false", "null"}:
            try:
                meta[key.strip()] = json.loads(value)
                continue
            except json.JSONDecodeError:
                pass
        meta[key.strip()] = value.strip("\"'")
    return meta, parts[2].strip()

def _read_asset(path: Path) -> tuple[dict[str, Any], str, str]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8-sig")
    if path.suffix.lower() == ".json":
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError("JSON asset must contain one object")
        return value, str(value.get("prompt") or value.get("system_prompt") or ""), digest
    if path.suffix.lower() == ".py":
        # Parse only top-level literal assignments; never import or execute the file.
        tree = ast.parse(text, filename=path.name)
        values: dict[str, Any] = {}
        aliases = {
            "TASK_PROMPT": "prompt", "PROMPT": "prompt", "TASK_TITLE": "title",
            "TASK_CODE": "task_code", "TASK_INSTRUCTIONS": "instructions",
            "TASK_RUBRIC": "rubric", "PROFILE_ID": "id", "PROFILE_NAME": "name",
            "SYSTEM_PROMPT": "system_prompt", "BEHAVIOURAL_CHARACTERISTICS": "system_prompt",
            "BEHAVIORAL_CHARACTERISTICS": "system_prompt", "TRAIT": "trait",
            "STYLE_CUES": "style_cues", "INSTRUCTIONS": "system_prompt",
        }
        for node in tree.body:
            if isinstance(node, ast.Assign):
                targets = node.targets
                value_node = node.value
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
                value_node = node.value
            else:
                continue
            if value_node is None:
                continue
            try:
                literal = ast.literal_eval(value_node)
            except (ValueError, TypeError, SyntaxError):
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    key = target.id
                    if key in {"TASK", "PROFILE", "BEHAVIOURAL_PROFILE", "BEHAVIORAL_PROFILE"} and isinstance(literal, dict):
                        values.update(literal)
                    elif key in aliases:
                        values[aliases[key]] = literal
        key_aliases = {"task_prompt": "prompt", "task_title": "title", "task_code": "task_code",
                       "task_instructions": "instructions", "task_rubric": "rubric",
                       "profile_id": "id", "profile_name": "name"}
        for old_key, new_key in key_aliases.items():
            if old_key in values and new_key not in values:
                values[new_key] = values[old_key]
        body_value = values.get("prompt") or values.get("system_prompt") or ""
        if isinstance(body_value, (dict, list)):
            body_value = json.dumps(body_value, ensure_ascii=False, indent=2)
        return values, str(body_value), digest
    meta, body = _frontmatter(text)
    return meta, body, digest

def _slug(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_-]+", "-", value.strip()).strip("-_")
    return value[:32] or "TASK"

def discover_tasks() -> list[dict[str, Any]]:
    folder = asset_root() / "tasks"
    if not folder.exists():
        return []
    result = []
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.lower() == "readme.md" or path.name.startswith(".") or path.suffix.lower() not in SUPPORTED:
            continue
        meta, body, digest = _read_asset(path)
        code = str(meta.get("task_code") or meta.get("code") or _slug(path.stem)).upper()
        title = str(meta.get("title") or path.stem.replace("_", " ").replace("-", " ").title())
        prompt = str(meta.get("prompt") or body).strip()
        if meta.get("stages"):
            prompt = (prompt + "\n\nTask stages:\n" if prompt else "Task stages:\n") + json.dumps(
                meta["stages"], ensure_ascii=False, indent=2)
        if not prompt:
            raise ValueError(f"{path.name}: prompt/body is empty")
        rubric = meta.get("rubric") or []
        rubric_digest = None
        if not rubric:
            rubric_root = asset_root() / "rubrics"
            for candidate in (rubric_root / f"{code.lower()}.json", rubric_root / f"{path.stem.lower()}.json"):
                if candidate.is_file():
                    rubric_raw = candidate.read_bytes()
                    rubric_digest = hashlib.sha256(rubric_raw).hexdigest()
                    rubric = json.loads(rubric_raw.decode("utf-8-sig"))
                    break
        if not isinstance(rubric, list):
            raise ValueError(f"{path.name}: rubric must be a JSON list")
        if any(not isinstance(item, dict) or not item.get("criterion") for item in rubric):
            raise ValueError(f"{path.name}: each rubric item needs a criterion field")
        if rubric:
            weights = [float(item.get("weight", 0)) for item in rubric]
            if any(weight < 0 or weight > 100 for weight in weights) or abs(sum(weights) - 100) > 0.001:
                raise ValueError(f"{path.name}: rubric weights must be between 0 and 100 and sum to 100")
        if rubric_digest:
            digest = hashlib.sha256((digest + rubric_digest).encode("ascii")).hexdigest()
        instructions = str(meta.get("instructions") or "Complete the task and review the AI response.")
        result.append({
            "task_code": code, "title": title, "prompt": prompt,
            "instructions": instructions, "rubric": rubric,
            "network_profile": {"name": "assigned_by_randomisation", "latency_ms": 0,
                "jitter_ms": 0, "loss_pct": 0, "bandwidth_mbps": 0},
            "task_order": len(result) + 1, "_asset_sha256": digest,
            "_asset_file": path.name,
        })
    codes = [x["task_code"] for x in result]
    if len(codes) != len(set(codes)):
        raise ValueError("Task asset task_code values must be unique")
    return result

def discover_behaviour_profiles() -> list[dict[str, Any]]:
    folder = asset_root() / "behavioural_profiles"
    if not folder.exists():
        return []
    result = []
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.lower() == "readme.md" or path.name.startswith(".") or path.suffix.lower() not in SUPPORTED:
            continue
        meta, body, digest = _read_asset(path)
        name = str(meta.get("name") or meta.get("profile_name") or path.stem.replace("_", " ").title())
        system_prompt = str(meta.get("system_prompt") or meta.get("instruction") or body).strip()
        if not system_prompt:
            trait = str(meta.get("trait") or "").strip()
            cues = meta.get("style_cues") or []
            if isinstance(cues, list):
                cue_text = "\n".join(f"- {str(item).strip()}" for item in cues if str(item).strip())
            elif isinstance(cues, dict):
                cue_text = json.dumps(cues, ensure_ascii=False, indent=2)
            else:
                cue_text = str(cues).strip()
            system_prompt = "\n\n".join(part for part in (
                trait, "Apply these communication-style cues:\n" + cue_text if cue_text else ""
            ) if part)
        if not system_prompt:
            raise ValueError(f"{path.name}: behavioural instruction/body is empty")
        profile_id = _slug(str(meta.get("id") or path.stem)).lower()
        result.append({"id": profile_id, "name": name, "system_prompt": system_prompt,
                       "description": str(meta.get("description") or ""),
                       "asset_sha256": digest, "asset_file": path.name})
    ids = [x["id"] for x in result]
    if len(ids) != len(set(ids)):
        raise ValueError("Behavioural profile IDs must be unique")
    return result

def database_task_records() -> list[dict[str, Any]]:
    """Return the validated 12-task study protocol as database-ready records.

    The four supplied staged prompts and the eight rubric-backed core tasks are
    loaded from disk. Python task/profile files are parsed as literals only.
    """
    tasks = discover_tasks()
    if len(tasks) != 12:
        raise ValueError(f"WP4 requires exactly 12 task assets; discovered {len(tasks)}")
    profiles = discover_behaviour_profiles()
    required_profiles = {"high_extraversion", "low_extraversion"}
    available_profiles = {item["id"] for item in profiles}
    missing_profiles = required_profiles - available_profiles
    if missing_profiles:
        raise ValueError("Missing required behavioural profiles: " + ", ".join(sorted(missing_profiles)))
    records = []
    for item in tasks:
        if not item.get("rubric"):
            raise ValueError(f"{item['_asset_file']}: a task-specific rubric is required")
        records.append({
            "task_code": item["task_code"],
            "title": item["title"],
            "prompt": item["prompt"],
            "instructions": item["instructions"],
            "rubric": item["rubric"],
            "network_profile": item["network_profile"],
            "task_order": item["task_order"],
            "asset_sha256": item["_asset_sha256"],
            "asset_filename": item["_asset_file"],
        })
    return records


def asset_status() -> dict[str, Any]:
    tasks = discover_tasks()
    profiles = discover_behaviour_profiles()
    required_profiles = {"high_extraversion", "low_extraversion"}
    valid = (len(tasks) == 12 and required_profiles.issubset({p["id"] for p in profiles})
             and all(bool(x.get("rubric")) for x in tasks))
    return {
        "asset_root": str(asset_root()),
        "tasks": [{"task_code": x["task_code"], "title": x["title"],
                   "file": x["_asset_file"], "sha256": x["_asset_sha256"],
                   "rubric_criteria_count": len(x.get("rubric") or []),
                   "rubric_valid": bool(x.get("rubric"))} for x in tasks],
        "behavioural_profiles": [{"id": x["id"], "name": x["name"],
                                  "file": x["asset_file"], "sha256": x["asset_sha256"]} for x in profiles],
        "task_count": len(tasks), "behavioural_profile_count": len(profiles),
        "rubrics_complete": bool(tasks) and all(bool(x.get("rubric")) for x in tasks),
        "valid": valid,
        "required_task_count": 12,
        "required_behavioural_profile_ids": sorted(required_profiles),
    }


def extract_task_stages(prompt: str) -> list[dict[str, Any]]:
    """Split a staged task prompt at numbered stage headings; no stage text is rewritten."""
    matches = list(re.finditer(r"(?m)^<STAGE\s+(\d+)\s+[—-]\s+([^>]+)>", prompt))
    stages: list[dict[str, Any]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(prompt)
        stages.append({
            "stage": int(match.group(1)),
            "title": match.group(2).strip(),
            "start": match.start(), "end": end,
            "text": prompt[match.start():end].strip(),
        })
    return stages


def extract_final_reflection(prompt: str) -> str:
    """Use the task's supplied final prompt when present; otherwise use its summary instruction."""
    final_section = re.search(r"(?ms)^<FINAL RESPONSE[^>]*>\s*(.*?)(?=^</|^<[A-Z][^>]*>|\\Z)", prompt)
    if final_section:
        quoted = re.search(r'"([^"]{20,})"', final_section.group(1))
        if quoted:
            return " ".join(quoted.group(1).split())
    if re.search(r"(?i)explain,\s+in their own words,\s+what\s+they now understand about the discussion", prompt):
        return "Please explain, in your own words, what you now understand about the discussion."
    return "Looking back at the task, is there anything you would reconsider or explain differently? Please describe."


def build_stage_system_prompt(prompt: str, stage_index: int) -> str:
    """Return shared task rules plus only the active stage and shared closing rules."""
    stages = extract_task_stages(prompt)
    if stage_index < 0 or stage_index >= len(stages):
        raise ValueError("Active stage index is outside the task stage sequence")
    first_start = stages[0]["start"]
    active = stages[stage_index]
    last_end = stages[-1]["end"]
    # The last stage ends at a common closing section; separate that from the stage body.
    last_text = prompt[stages[-1]["start"]:last_end]
    closing_match = re.search(
        r"(?m)^<(?:FINAL RESPONSE|RESPONDING TO PARTICIPANT ANSWERS|PARTICIPANT QUESTIONS|IF THE PARTICIPANT|QUESTION RULE|BOUNDARIES|TIME AND COMPLETION)[^>]*>",
        last_text
    )
    if closing_match:
        last_end = stages[-1]["start"] + closing_match.start()
    prefix = prompt[:first_start].strip()
    active_end = active["end"]
    if stage_index == len(stages) - 1:
        active_end = last_end
    active_text = prompt[active["start"]:active_end].strip()
    tail = prompt[last_end:].strip()
    pieces = [piece for piece in (prefix, active_text, tail) if piece]
    return "\n\n".join(pieces)


def task_has_final_reflection(prompt: str) -> bool:
    return bool(re.search(r"(?m)^<FINAL RESPONSE[^>]*>", prompt))
