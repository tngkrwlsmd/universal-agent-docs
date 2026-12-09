from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

try:
    import jsonschema
except ImportError:  # pragma: no cover - exercised by CLI environments without deps
    jsonschema = None

from .approval import _parse_timestamp, _single_use_replay_state, _validate_action_binding
from .contract import PROTECTED_OVERRIDE_MAX_TTL_SECONDS, Check, ROOT, load_json
from .risk import _concrete_targets
from .routing import operation_catalog

def _override_replay_state(registry: Path, override_id: str, execution_nonce: str, action_digest: str, *, consume: bool) -> tuple[str, str | None]:
    return _single_use_replay_state(registry, override_id, execution_nonce, action_digest, consume=consume, kind="override")


def validate_protected_override(
    path: Path,
    contract: dict,
    boundary: dict | None = None,
    root: Path = ROOT,
    replay_registry: Path | None = None,
    consume: bool = False,
    reference_time: datetime | None = None,
    extension_registry: dict | None = None,
) -> dict:
    """Validate a protected override and bind it to the exact prohibited action.

    This proves schema/time/action binding only. Issuer authority and the separately
    required task-level approval remain higher-authority runtime responsibilities.
    """
    rules = contract["protected_override"]
    warnings = [
        "issuer authority must be verified by a higher-authority runtime/organization workflow",
        "task-level approval for the exact action and target must be verified separately",
    ]
    if replay_registry is None:
        warnings.append("single-use override replay status is unverified without an atomic override consumption registry")
    errors: list[str] = []
    schema_name = rules.get("schema", "PROTECTED_OVERRIDE.schema.json")
    try:
        data = load_json(path)
    except Exception as exc:
        return {"object_validity":"INVALID","schema_status":"FAIL","temporal":"NOT_CHECKED","binding":"NOT_CHECKED","authority":"UNVERIFIED","task_approval":"UNVERIFIED","authorization":"NOT_ESTABLISHED","errors":[str(exc)],"warnings":warnings}
    try:
        schema = load_json(root / schema_name)
    except Exception as exc:
        return {"object_validity":"INVALID","schema_status":"FAIL","temporal":"NOT_CHECKED","binding":"NOT_CHECKED","authority":"UNVERIFIED","task_approval":"UNVERIFIED","authorization":"NOT_ESTABLISHED","errors":[f"protected override schema: {exc}"],"warnings":warnings}
    if jsonschema is None:
        return {"object_validity":"INVALID","schema_status":"FAIL","temporal":"NOT_CHECKED","binding":"NOT_CHECKED","authority":"UNVERIFIED","task_approval":"UNVERIFIED","authorization":"NOT_ESTABLISHED","errors":["install dependencies: pip install -r requirements.txt"],"warnings":warnings}
    try:
        jsonschema.validate(data, schema)
    except Exception as exc:
        return {"object_validity":"INVALID","schema_status":"FAIL","temporal":"NOT_CHECKED","binding":"NOT_CHECKED","authority":"UNVERIFIED","task_approval":"UNVERIFIED","authorization":"NOT_ESTABLISHED","errors":[str(exc)],"warnings":warnings}

    catalog = operation_catalog(contract, extension_registry)
    unknown_ops = sorted(set(data["operations"]) - set(catalog))
    if unknown_ops:
        errors.append("override operations must use canonical operation IDs; unknown: " + ", ".join(unknown_ops))
    concrete_targets, target_errors = _concrete_targets(data["targets"])
    errors.extend(target_errors)
    if len(concrete_targets) != len(data["targets"]):
        errors.append("override targets must be unique concrete targets")

    temporal_errors: list[str] = []
    issued = _parse_timestamp(data.get("issued_at"), "issued_at", temporal_errors)
    expires = _parse_timestamp(data.get("expires_at"), "expires_at", temporal_errors)
    now = reference_time or datetime.now(timezone.utc)
    if issued is not None and expires is not None:
        if issued >= expires:
            temporal_errors.append("issued_at must be earlier than expires_at")
        if issued > now:
            temporal_errors.append("issued_at must not be in the future")
        if expires <= now:
            temporal_errors.append("override is expired")
        max_ttl = int(rules.get("max_ttl_seconds", PROTECTED_OVERRIDE_MAX_TTL_SECONDS))
        if (expires - issued).total_seconds() > max_ttl:
            temporal_errors.append(f"override TTL exceeds maximum of {max_ttl} seconds")
    errors.extend(temporal_errors)
    temporal = "VALID" if issued is not None and expires is not None and not temporal_errors else "INVALID"

    binding, binding_errors, binding_warnings = _validate_action_binding(
        data, boundary, kind="override", required_gate=rules.get("binding_required_for_gate", "PROHIBITED_WITHOUT_OVERRIDE"), consume=consume
    )
    errors.extend(binding_errors)
    warnings.extend(binding_warnings)

    replay_protection = "UNVERIFIED"
    if consume and replay_registry is None:
        errors.append("consume=True requires replay_registry for atomic single-use override enforcement")
        replay_protection = "INVALID"
    elif replay_registry is not None and not errors:
        replay_protection, replay_error = _override_replay_state(
            replay_registry, data["override_id"], data["execution_nonce"], data["action_digest"], consume=consume
        )
        if replay_error:
            errors.append(replay_error)
            if binding == "VALID":
                binding = "INVALID"

    return {
        "object_validity":"VALID" if not errors else "INVALID",
        "schema_status":"PASS",
        "temporal":temporal,
        "binding":binding,
        "override_id":data.get("override_id"),
        "correlation_id":data.get("correlation_id"),
        "execution_nonce":data.get("execution_nonce"),
        "action_digest":data.get("action_digest"),
        "replay_protection":replay_protection,
        "authority":"UNVERIFIED",
        "task_approval":"UNVERIFIED",
        "authorization":"NOT_ESTABLISHED",
        "errors":errors,
        "warnings":warnings,
    }
