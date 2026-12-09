from __future__ import annotations

import re
from typing import Iterable

from .contract import ENVIRONMENT_EXPOSURE_FLOORS, EXPOSURE_DERIVATION

_EFFECT_RANK = {"L1": 1, "L2": 2, "L3": 3, "L4": 4}
_EXPOSURE_RANK = {"X0": 0, "X1": 1, "X2": 2, "X3": 3}

def _max_level(values: Iterable[str], ranks: dict[str, int]) -> str | None:
    valid = [value for value in values if value in ranks]
    return max(valid, key=ranks.__getitem__) if valid else None


def _concrete_targets(targets: Iterable[str]) -> tuple[list[str], list[str]]:
    normalized: list[str] = []
    errors: list[str] = []
    for raw in targets:
        value = str(raw).strip()
        if not value:
            errors.append("target must be a non-empty string")
            continue
        if value.casefold() in {"all", "any", "*", "everything"} or any(ch in value for ch in "*?[]"):
            errors.append(f"target must be concrete and non-wildcard: {value!r}")
            continue
        if value not in normalized:
            normalized.append(value)
    return normalized, errors


_GIT_PREFIX = r"""\bgit(?:\s+(?:-C|--git-dir|--work-tree)\s+(?:"[^"]*"|'[^']*'|[^\s;&|]+)|\s+--(?:git-dir|work-tree)=[^\s;&|]+)*\s+"""
HARD_ACTION_SIGNATURES = (
    (re.compile(_GIT_PREFIX + r"reset\b[^\n;&|]*\s--hard\b", re.I), "git.destructive_change"),
    (re.compile(_GIT_PREFIX + r"push\b[^\n;&|]*?(?:\s(?:--force(?:-with-lease(?:=[^\s;&|]+)?)?|-f)(?=[\s;&|]|$)|\s\+[^\s;&|]+)", re.I), "git.destructive_change"),
    (re.compile(r"""\bterraform\s+(?:-chdir(?:=|\s+)(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)\s+)?destroy\b""", re.I), "cloud.resource_delete"),
    (re.compile(r"\baws\s+(?:[^\n;&|]*?\s+)?s3\s+rm\b[^\n;&|]*\s--recursive\b", re.I), "storage.object_delete"),
    (re.compile(r"\b(?:drop\s+(?:table|database)|truncate\s+table)\b", re.I), "database.destructive_change"),
)
_RM_SIGNATURE = re.compile(r"(?<!\w)rm\s+([^;&|\n]+)", re.I)
_RM_OPTION = re.compile(r"^(?:--[a-zA-Z][\w-]*(?:=[^\s]+)?|-[a-zA-Z]+)$")
_GENERATED_DELETE_TARGET = re.compile(r"^(?:\./)?(?:build|dist|coverage|out|target|\.cache)(?:/)?$")
_KUBECTL_OPTIONS = r"""(?:(?:-n|--namespace|--context|--kubeconfig|--cluster|--user|--server|--request-timeout|--as|--as-group|--token|--certificate-authority|--client-certificate|--client-key)(?:=|\s+)(?:"[^"]*"|'[^']*'|[^\s;&|]+)\s+|--(?:all-namespaces|insecure-skip-tls-verify|warnings-as-errors)(?:=(?:true|false))?\s+)*"""
_KUBECTL_DELETE_SIGNATURE = re.compile(
    r"\bkubectl\s+" + _KUBECTL_OPTIONS + r"delete\s+" + _KUBECTL_OPTIONS
    + r"([a-z0-9.-]+(?:,[a-z0-9.-]+)*)\b", re.I)
# Only suppress plainly literal echo/printf arguments. Shell expansions,
# substitutions, pipes, redirections and executable wrappers remain visible.
_LITERAL_OUTPUT = re.compile(
    r"""(^|[;&|\n])\s*(?:echo|printf)\s+(?:(?:'[^']*'|"[^"$`]*"|[-\w./:%]+)(?:[ \t]+|(?=[;&|\n]|$)))+(?=[;&\n]|$)""",
    re.I,
)


def infer_hard_action_operations(text: str) -> list[str]:
    """Return only high-confidence command signatures suitable for fail-closed checks.

    Recursive local deletion is L2 only for a small allowlist of conventional generated
    output directories. Other recursive deletion is treated as general filesystem.delete.
    Kubernetes pod deletion is treated as a bounded resource change; deleting any other
    resource kind is classified as cloud.resource_delete.
    """
    text = _LITERAL_OUTPUT.sub(lambda match: match.group(1), text)
    operations = [operation for pattern, operation in HARD_ACTION_SIGNATURES if pattern.search(text)]

    for rm_match in _RM_SIGNATURE.finditer(text):
        if re.search(r"\baws\s+[^;&|\n]*?\bs3\s+$", text[:rm_match.start()], re.I):
            continue
        tokens = rm_match.group(1).strip().split()
        options, targets = [], []
        parsing_options = True
        for token in tokens:
            if parsing_options and token == "--":
                parsing_options = False
            elif parsing_options and _RM_OPTION.fullmatch(token):
                options.append(token)
            else:
                targets.append(token)
        recursive = any((o.startswith("--r") and "--recursive".startswith(o)) or (not o.startswith("--") and "r" in o.casefold()) for o in options)
        if not recursive:
            continue
        raw_target = " ".join(targets).strip().strip("'\"")
        operation = "filesystem.generated_delete" if len(targets) == 1 and _GENERATED_DELETE_TARGET.fullmatch(raw_target) and all(o in {"--recursive", "--force", "--verbose", "--interactive", "--one-file-system", "--preserve-root", "--no-preserve-root"} or re.fullmatch(r"-[rRfivI]+", o) for o in options) else "filesystem.delete"
        operations.append(operation)

    for kubectl_match in _KUBECTL_DELETE_SIGNATURE.finditer(text):
        rest = re.split(r"[;&|\n]", text[kubectl_match.end():], maxsplit=1)[0]
        bulk = bool(re.search(r"(?:^|\s)--all(?:=true)?(?=\s|$)", rest, re.I))
        for kind in kubectl_match.group(1).casefold().split(","):
            operations.append("cloud.resource_change" if kind in {"pod", "pods"} and not bulk else "cloud.resource_delete")

    return list(dict.fromkeys(operations))


def derive_exposure_floor(
    contract: dict,
    environment: str,
    exposure_facts: dict | None,
    declared_exposure: str | None = None,
) -> dict:
    """Derive Exposure from raw runtime facts; adapter labels may only raise the result.

    The runtime reports facts. The policy engine owns the classification. Unknown fact
    values fail closed at the schema/function boundary rather than being silently mapped.
    Explicit ``unknown`` enum values are allowed and intentionally map to a conservative
    floor.
    """
    cfg = contract.get("execution_boundary", {})
    derivation = cfg.get("exposure_derivation", EXPOSURE_DERIVATION)
    required_keys = derivation.get("required_fact_keys", [])
    fact_floors = derivation.get("fact_floors", {})
    errors: list[str] = []
    warnings: list[str] = []
    contributions: list[dict] = []

    env = str(environment).strip().casefold()
    env_floors = cfg.get("environment_exposure_floors", ENVIRONMENT_EXPOSURE_FLOORS)
    if env in env_floors:
        contributions.append({"source": "environment", "value": env, "floor": env_floors[env]})

    if not isinstance(exposure_facts, dict):
        errors.append("exposure_facts must be an object containing raw exposure dimensions")
        exposure_facts = {}

    missing = [key for key in required_keys if key not in exposure_facts]
    if missing:
        errors.append("exposure_facts missing required key(s): " + ", ".join(missing))

    unexpected = sorted(set(exposure_facts) - set(required_keys))
    if unexpected:
        errors.append("exposure_facts contains unsupported key(s): " + ", ".join(unexpected))

    normalized_facts: dict[str, str] = {}
    for key in required_keys:
        if key not in exposure_facts:
            continue
        value = str(exposure_facts[key]).strip()
        mapping = fact_floors.get(key, {})
        if value not in mapping:
            errors.append(f"exposure_facts.{key} must be one of {sorted(mapping)}; got {value!r}")
            continue
        normalized_facts[key] = value
        contributions.append({"source": key, "value": value, "floor": mapping[value]})

    derived = _max_level((x["floor"] for x in contributions), _EXPOSURE_RANK)
    effective = derived
    if declared_exposure is not None:
        if declared_exposure not in _EXPOSURE_RANK:
            errors.append(f"declared_exposure must be one of {sorted(_EXPOSURE_RANK)}; got {declared_exposure!r}")
        elif effective is None or _EXPOSURE_RANK[declared_exposure] > _EXPOSURE_RANK[effective]:
            effective = declared_exposure
            warnings.append(f"adapter-declared Exposure raised the derived floor to {declared_exposure}; it cannot lower policy-derived Exposure")
        elif _EXPOSURE_RANK[declared_exposure] < _EXPOSURE_RANK[effective]:
            warnings.append(f"adapter-declared Exposure {declared_exposure} was lower than policy-derived {effective} and was ignored")

    return {
        "status": "FAIL" if errors else "PASS",
        "facts": normalized_facts,
        "contributions": contributions,
        "derived_exposure": derived,
        "effective_exposure": effective,
        "declared_exposure": declared_exposure,
        "errors": errors,
        "warnings": warnings,
    }
