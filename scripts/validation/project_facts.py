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
    result = json.loads(raw, object_pairs_hook=unique, parse_constant=reject, parse_float=finite)
    # Reject lone surrogate code points before hashing or UTF-8 serialization.
    def check_text(value):
        if isinstance(value, str):
            value.encode("utf-8", errors="strict")
        elif isinstance(value, dict):
            for key, item in value.items():
                check_text(key)
                check_text(item)
        elif isinstance(value, list):
            for item in value:
                check_text(item)
    check_text(result)
    return result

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
            if not isinstance(value, str):
                errors.append(f"facts.{key}.value must be a string")
            if not isinstance(status, str) or status not in PROJECT_FACT_STATUSES:
                errors.append(f"facts.{key}.status must be one of {sorted(PROJECT_FACT_STATUSES)}")
            if not isinstance(evidence, str):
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
            if "facts" in component:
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
                        if not isinstance(item.get("value"), str):
                            errors.append(f"components[{idx}].facts.{key}.value must be a string")
                        if not isinstance(item.get("status"), str) or item.get("status") not in PROJECT_FACT_STATUSES:
                            errors.append(f"components[{idx}].facts.{key}.status must be one of {sorted(PROJECT_FACT_STATUSES)}")
                        if not isinstance(item.get("evidence"), str):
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
    try:
        return parsed.astimezone(timezone.utc), None
    except (OverflowError, ValueError):
        return None, "reviewed_at is outside supported UTC datetime range"


def _normalized_value(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).strip()).casefold()


def _normalized_command(value: str) -> str:
    # Commands are case-sensitive; whitespace inside a quoted argument is significant.
    return value.strip()


def _command_literal_is_active(target: Path, content: str, literal: str) -> tuple[bool, str]:
    """Recognize exact documented/active command lines in supported source formats.

    This is not a shell interpreter. Ambiguous or unsupported forms require manual
    evidence; matching a command does not establish successful execution.
    """
    wanted = _normalized_command(literal)
    if not wanted or "\n" in wanted or "\r" in wanted:
        return False, "command evidence requires one nonempty command line"
    name = target.name.casefold()
    if name == "package.json":
        try:
            doc = strict_json(content)
        except Exception as exc:
            return False, f"package.json parse failed: {exc}"
        scripts = doc.get("scripts") if isinstance(doc, dict) else None
        if not isinstance(scripts, dict):
            return False, "package.json has no scripts object"
        return (True, "matched package.json scripts value") if any(
            isinstance(v, str) and wanted == _normalized_command(v) for v in scripts.values()
        ) else (False, "literal was not an exact package.json scripts value")

    def matches(line: str) -> bool:
        line = line.strip()
        if line.startswith(("#", "//", ";")):
            return False
        # A PowerShell call operator invoking a configured shell/interpreter
        # can provide the exact script argument as the documented command.
        wrapper = re.fullmatch(r"&\s+\$env:[A-Za-z0-9_]*(?:BASH|PYTHON|NODE|PWSH|POWERSHELL)\s+(.+)", line, re.I)
        candidate = wrapper.group(1) if wrapper else line
        return candidate == wanted or re.fullmatch(re.escape(wanted) + r"\s+#.*", candidate) is not None

    lines = re.sub(r"<!--.*?(?:-->|$)", "", content, flags=re.DOTALL).splitlines()
    candidates: list[str] = []
    if name in {"makefile", "gnumakefile"} or name.endswith(".mk"):
        in_target = False
        continuation = False
        define_depth = 0
        for line in lines:
            if not line.startswith("\t") and re.match(r"^\s*(?:(?:override|export|private)\s+)*define(?:\s|$)", line):
                define_depth += 1
                continue
            if define_depth:
                if re.match(r"^\s*endef(?:\s|$)", line):
                    define_depth -= 1
                continue
            if continuation:
                continuation = line.rstrip().endswith("\\")
                continue
            if line.startswith("\t") and in_target:
                candidates.append(line[1:].lstrip("@+-"))
            elif line.strip() and not line.lstrip().startswith("#"):
                in_target = bool(re.match(r"^[^\s#=]+(?:\s+[^\s#=]+)*\s*:(?!=)", line))
            continuation = line.rstrip().endswith("\\")
    elif target.suffix.casefold() in {".yml", ".yaml"}:
        # A run key must belong to a step mapping, not env/with/other nested data.
        # Root-level run snippets are also supported as standalone documentation.
        run_indent = None
        steps_indent = None
        step_indent = None
        for line in lines:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            indent = len(line) - len(line.lstrip())
            if run_indent is not None:
                if indent > run_indent:
                    candidates.append(line)
                    continue
                candidates.append(None)  # independent shell step
                run_indent = None
            if steps_indent is not None and indent <= steps_indent and not (
                    indent == steps_indent and line.lstrip().startswith("- ")):
                steps_indent = step_indent = None
            if re.fullmatch(r"steps:\s*", line.strip()):
                steps_indent, step_indent = indent, None
                continue
            if steps_indent is not None and indent >= steps_indent and line.lstrip().startswith("- "):
                if step_indent is None or indent == step_indent:
                    step_indent = indent
            match = re.fullmatch(r"\s*(?:-\s+)?run:\s*(.*)", line)
            in_step = step_indent is not None and (
                (indent == step_indent and line.lstrip().startswith("- "))
                or (indent == step_indent + 2 and not line.lstrip().startswith("- ")))
            if match and (in_step or indent == 0 and steps_indent is None):
                body = match.group(1).strip()
                if re.fullmatch(r"\|[+-]?", body):
                    run_indent = indent + (2 if line.lstrip().startswith("- ") else 0)
                elif body and not body.startswith((">", "#")):
                    candidates.extend((body, None))
    elif target.suffix.casefold() in {".md", ".markdown"}:
        fenced = False
        accepted = False
        fence_char = ""
        fence_len = 0
        for line in lines:
            marker = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", line)
            if marker:
                if not fenced:
                    fenced, fence_char, fence_len = True, marker.group(1)[0], len(marker.group(1))
                    language = marker.group(2).strip().casefold().split()
                    accepted = not language or language[0] in {"bash", "sh", "shell", "powershell", "pwsh", "cmd", "bat", "console", "zsh"}
                elif marker.group(1)[0] == fence_char and len(marker.group(1)) >= fence_len and not marker.group(2).strip():
                    fenced = accepted = False
                continue
            if fenced:
                if accepted:
                    candidates.append(line)
            elif line.startswith(("    ", "\t")):
                candidates.append(line)
            elif re.fullmatch(r"`[^`]+`", line.strip()):
                candidates.append(line.strip()[1:-1])
    elif target.suffix.casefold() in {".sh", ".ps1", ".bat", ".cmd", ".txt"}:
        candidates = lines

    # Shell here-document and PowerShell here-string bodies are data, not commands.
    active = []
    heredocs = []
    quote = None
    continuation = False
    block_comment = False
    for line in candidates:
        if line is None:
            heredocs.clear()
            quote = None
            continuation = block_comment = False
            continue
        stripped = line.strip()
        if heredocs:
            delimiter, strip_tabs = heredocs[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate.strip() == delimiter:
                heredocs.pop(0)
            continue
        if stripped.startswith("#"):
            continue
        # Ignore multiline PowerShell comments and shell/PowerShell strings.
        if block_comment:
            if "#>" in line:
                block_comment = False
            continue
        if "<#" in line and target.suffix.casefold() in {".ps1", ".yml", ".yaml", ".md", ".markdown"}:
            if "#>" not in line.split("<#", 1)[1]:
                block_comment = True
            continue
        was_data = quote is not None or continuation
        escaped = False
        for ch in line:
            if escaped:
                escaped = False
            elif ch in {"\\", "`"} and quote != "'":
                escaped = True
            elif quote is not None:
                if ch == quote:
                    quote = None
            elif ch in {"'", '"'}:
                quote = ch
            elif ch == "#":
                break
        continuation = escaped
        if was_data:
            continue
        active.append(line)
        for match in re.finditer(r"(?<!<)<<(-?)[ \t]*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line):
            heredocs.append((match.group(2), bool(match.group(1))))
        if re.search(r"@['\"]\s*$", line):
            heredocs.append((stripped[-1] + "@", False))
        if heredocs:
            quote = None
            continuation = False
    candidates = active
    if any(matches(line) for line in candidates):
        return True, "matched exact command in supported source position"
    return False, "literal is absent from a supported command position; manual evidence required"
