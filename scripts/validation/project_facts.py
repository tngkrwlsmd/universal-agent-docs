"""Pure project-facts checks shared with the trusted central policy auditor."""
from __future__ import annotations
import json
import math
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

PROJECT_START = "<!-- project-facts:start -->"
PROJECT_END = "<!-- project-facts:end -->"
PROJECT_FACT_KEYS = ("repository_root", "primary_source", "build_command", "test_command", "runtime", "deploy_command", "deploy_target")
PROJECT_FACT_STATUSES = {"Confirmed", "Inferred", "Unknown", "N/A"}

def strict_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = value
        return result
    def reject(value):
        raise ValueError("non-finite JSON number")
    def finite(value):
        result = float(value)
        if not math.isfinite(result):
            reject(value)
        return result
    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject, parse_float=finite)

def parse_facts_text(text):
    if text.count(PROJECT_START) != 1 or text.count(PROJECT_END) != 1:
        raise ValueError("PROJECT.md project-facts markers are missing or ambiguous")
    body = text.split(PROJECT_START, 1)[1].split(PROJECT_END, 1)[0]
    match = re.fullmatch(r"\s*```json\s*([\s\S]*?)\s*```\s*", body)
    if not match:
        raise ValueError("PROJECT.md project-facts JSON block is missing")
    return strict_json(match.group(1))

def validate_project_facts_shape(data: object) -> list[str]:
    """Validate PROJECT.md's machine block defensively without assuming nested types."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["project facts root must be a JSON object"]

    profile = data.get("profile")
    if not isinstance(profile, str) or not profile.strip():
        errors.append("profile must be a non-empty string")

    facts = data.get("facts")
    if not isinstance(facts, dict):
        errors.append("facts must be an object")
    else:
        for key in PROJECT_FACT_KEYS:
            if key not in facts:
                errors.append(f"facts.{key} is required")
        for key, item in facts.items():
            if not isinstance(item, dict):
                errors.append(f"facts.{key} must be an object")
                continue
            for field in ("value", "status", "evidence"):
                if field not in item:
                    errors.append(f"facts.{key}.{field} is required")
            value = item.get("value")
            status = item.get("status")
            evidence = item.get("evidence")
            if value is not None and not isinstance(value, str):
                errors.append(f"facts.{key}.value must be a string")
            if not isinstance(status, str) or status not in PROJECT_FACT_STATUSES:
                errors.append(f"facts.{key}.status must be one of {sorted(PROJECT_FACT_STATUSES)}")
            if evidence is not None and not isinstance(evidence, str):
                errors.append(f"facts.{key}.evidence must be a string")

    components = data.get("components")
    if not isinstance(components, list):
        errors.append("components must be an array")
    else:
        for idx, component in enumerate(components):
            if not isinstance(component, dict):
                errors.append(f"components[{idx}] must be an object")
                continue
            for field in ("name", "path", "responsibility"):
                value = component.get(field)
                if not isinstance(value, str):
                    errors.append(f"components[{idx}].{field} must be a string")
            component_facts = component.get("facts")
            if component_facts is not None:
                if not isinstance(component_facts, dict):
                    errors.append(f"components[{idx}].facts must be an object")
                else:
                    allowed_component_facts = {"build_command", "test_command", "runtime", "deploy_command", "deploy_target"}
                    for key, item in component_facts.items():
                        if key not in allowed_component_facts:
                            errors.append(f"components[{idx}].facts.{key} is not supported")
                            continue
                        if not isinstance(item, dict):
                            errors.append(f"components[{idx}].facts.{key} must be an object")
                            continue
                        for field in ("value", "status", "evidence"):
                            if field not in item:
                                errors.append(f"components[{idx}].facts.{key}.{field} is required")
                        if item.get("value") is not None and not isinstance(item.get("value"), str):
                            errors.append(f"components[{idx}].facts.{key}.value must be a string")
                        if not isinstance(item.get("status"), str) or item.get("status") not in PROJECT_FACT_STATUSES:
                            errors.append(f"components[{idx}].facts.{key}.status must be one of {sorted(PROJECT_FACT_STATUSES)}")
                        if item.get("evidence") is not None and not isinstance(item.get("evidence"), str):
                            errors.append(f"components[{idx}].facts.{key}.evidence must be a string")

    review = data.get("review")
    if not isinstance(review, dict):
        errors.append("review must be an object")
    else:
        for field in ("reviewed_revision", "reviewed_at"):
            value = review.get(field)
            if not isinstance(value, str):
                errors.append(f"review.{field} must be a string")
        reviewed_paths = review.get("reviewed_paths", [])
        if not isinstance(reviewed_paths, list) or any(not isinstance(x, str) or not x.strip() for x in reviewed_paths):
            errors.append("review.reviewed_paths must be an array of non-empty strings when provided")
    return errors


def _reviewed_at_timestamp(value: str) -> tuple[datetime | None, str | None]:
    raw = value.strip()
    if not raw:
        return None, "reviewed_at is missing"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            parsed = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)
            return parsed, None
        except ValueError:
            return None, "reviewed_at must be a valid ISO-8601 date or timezone-aware datetime"
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, "reviewed_at must be a valid ISO-8601 date or timezone-aware datetime"
    if parsed.tzinfo is None:
        return None, "reviewed_at datetime must include timezone"
    return parsed.astimezone(timezone.utc), None


def _normalized_value(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).strip()).casefold()


def _command_literal_is_active(target: Path, content: str, literal: str) -> tuple[bool, str]:
    """Best-effort source-aware command check.

    It deliberately does not claim that a command will execute successfully. The goal
    is narrower: avoid treating a comment-only occurrence as command-source evidence.
    """
    wanted = _normalized_value(literal)
    name = target.name.casefold()
    if name == "package.json":
        try:
            doc = strict_json(content)
        except Exception as exc:
            return False, f"package.json parse failed: {exc}"
        scripts = doc.get("scripts") if isinstance(doc, dict) else None
        if not isinstance(scripts, dict):
            return False, "package.json has no scripts object"
        values = [value for value in scripts.values() if isinstance(value, str)]
        if any(wanted == _normalized_value(value) for value in values):
            return True, "matched package.json scripts value"
        return False, "literal was not an exact package.json scripts value"

    lines = re.sub(r"<!--.*?(?:-->|$)", "", content, flags=re.DOTALL).splitlines()
    active_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "//", ";", "<!--")):
            continue
        active_lines.append(line)
    for line in active_lines:
        if wanted in _normalized_value(line):
            if name in {"makefile", "gnumakefile"} or name.endswith(".mk"):
                return True, "matched non-comment Makefile line"
            return True, "matched non-comment source line"
    return False, "literal appears only in comments or is absent"


