from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

try:
    import jsonschema
except ImportError:  # pragma: no cover - exercised by CLI environments without deps
    jsonschema = None

from .contract import APPROVAL_MAX_TTL_SECONDS, Check, ROOT, load_json
from .risk import _concrete_targets
from .routing import operation_catalog

def _parse_timestamp(value, field: str, errors: list[str]) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{field} must be a non-empty ISO-8601 string")
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        errors.append(f"{field} must be ISO-8601")
        return None
    if parsed.tzinfo is None:
        errors.append(f"{field} must include timezone")
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        errors.append(f"{field} is outside supported UTC datetime range")
        return None
def _single_use_replay_state(registry: Path, identity: str, execution_nonce: str, action_digest: str, *, consume: bool, kind: str) -> tuple[str, str | None]:
    """Check/atomically consume a single-use approval in a local SQLite registry.

    A production runtime may use another atomic store; this local implementation exists
    so the reference validator can prove first-use/second-use behavior.
    """
    if kind not in {"approval", "override"}:
        raise ValueError("unsupported replay ledger kind")
    table, id_column = f"{kind}_consumption", f"{kind}_id"
    if not consume:
        if not registry.exists():
            return "UNUSED", None
        try:
            conn = sqlite3.connect(registry.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            try:
                exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                row = conn.execute(f"SELECT 1 FROM {table} WHERE {id_column}=? OR execution_nonce=?", (identity, execution_nonce)).fetchone() if exists else None
                return ("REPLAY_DETECTED", f"{id_column} or execution_nonce has already been consumed") if row else ("UNUSED", None)
            finally:
                conn.close()
        except sqlite3.Error:
            return "INVALID", "replay ledger is unavailable or invalid"
    try:
        registry.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(registry), timeout=10, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({id_column} TEXT PRIMARY KEY, execution_nonce TEXT UNIQUE NOT NULL, action_digest TEXT NOT NULL, consumed_at TEXT NOT NULL)")
            row = conn.execute(f"SELECT execution_nonce, action_digest FROM {table} WHERE {id_column}=? OR execution_nonce=?", (identity, execution_nonce)).fetchone()
            if row is not None:
                return "REPLAY_DETECTED", f"{id_column} or execution_nonce has already been consumed"
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(f"SELECT 1 FROM {table} WHERE {id_column}=? OR execution_nonce=?", (identity, execution_nonce)).fetchone()
                if row is not None:
                    conn.execute("ROLLBACK")
                    return "REPLAY_DETECTED", f"{id_column} or execution_nonce has already been consumed"
                conn.execute(
                    f"INSERT INTO {table}({id_column}, execution_nonce, action_digest, consumed_at) VALUES (?,?,?,?)",
                    (identity, execution_nonce, action_digest, datetime.now(timezone.utc).isoformat()),
                )
                conn.execute("COMMIT")
                return "CONSUMED", None
            except sqlite3.IntegrityError:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                return "REPLAY_DETECTED", f"{id_column} or execution_nonce has already been consumed"
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return "INVALID", "replay ledger is unavailable or invalid"


def _approval_replay_state(registry: Path, approval_id: str, execution_nonce: str, action_digest: str, *, consume: bool) -> tuple[str, str | None]:
    return _single_use_replay_state(registry, approval_id, execution_nonce, action_digest, consume=consume, kind="approval")


def _validate_action_binding(data: dict, boundary: dict | None, *, kind: str, required_gate: str, consume: bool) -> tuple[str, list[str], list[str]]:
    """Common exact binding; inspection is allowed without a boundary, consumption is not."""
    errors, warnings = [], []
    if boundary is None:
        if consume:
            errors.append(f"cannot consume {kind} without a valid execution boundary")
        return "NOT_CHECKED", errors, warnings
    if boundary.get("status") != "PASS":
        errors.append(f"cannot bind {kind} to an invalid execution boundary")
    for field in ("action_digest", "correlation_id", "execution_nonce", "environment"):
        if data[field] != boundary.get(field):
            errors.append(f"{kind} {field} does not match the imminent action")
    for field, actual_field in (("operations", "actual_operations"), ("targets", "targets")):
        if set(data[field]) != set(boundary.get(actual_field, [])):
            errors.append(f"{kind} {field} does not exactly match runtime {actual_field}")
    if boundary.get("action_gate") != required_gate:
        message = f"{kind} object was supplied for action_gate={boundary.get('action_gate')!r}"
        (errors if consume else warnings).append(message)
    return ("INVALID" if errors else "VALID"), errors, warnings


def validate_approval_assertion(
    path: Path,
    contract: dict,
    boundary: dict | None = None,
    root: Path = ROOT,
    replay_registry: Path | None = None,
    consume: bool = False,
    reference_time: datetime | None = None,
    extension_registry: dict | None = None,
) -> dict:
    """Validate an explicit-approval object and, when supplied, bind it to one action.

    Local validation can prove schema/temporal/action binding. It deliberately cannot
    authenticate issuer identity or authority; that remains the responsibility of the
    higher-authority runtime/organization workflow.
    """
    cfg = contract.get("execution_boundary", {})
    schema_name = cfg.get("approval_assertion_schema", "APPROVAL_ASSERTION.schema.json")
    warnings = [
        "approval issuer identity/authority must be authenticated by a higher-authority runtime or organization workflow"
    ]
    if replay_registry is None:
        warnings.append("single-use replay status is unverified without an atomic approval consumption registry")
    errors: list[str] = []
    try:
        payload = load_json(path)
    except Exception as exc:
        return {
            "object_validity": "INVALID", "schema_status": "FAIL", "temporal": "NOT_CHECKED",
            "binding": "NOT_CHECKED", "authority": "UNVERIFIED", "authorization": "NOT_ESTABLISHED",
            "errors": [str(exc)], "warnings": warnings,
        }
    try:
        schema = load_json(root / schema_name)
    except Exception as exc:
        return {
            "object_validity": "INVALID", "schema_status": "FAIL", "temporal": "NOT_CHECKED",
            "binding": "NOT_CHECKED", "authority": "UNVERIFIED", "authorization": "NOT_ESTABLISHED",
            "errors": [f"approval assertion schema: {exc}"], "warnings": warnings,
        }
    if jsonschema is None:
        return {
            "object_validity": "INVALID", "schema_status": "FAIL", "temporal": "NOT_CHECKED",
            "binding": "NOT_CHECKED", "authority": "UNVERIFIED", "authorization": "NOT_ESTABLISHED",
            "errors": ["install dependencies: pip install -r requirements.txt"], "warnings": warnings,
        }
    try:
        jsonschema.validate(payload, schema)
    except Exception as exc:
        return {
            "object_validity": "INVALID", "schema_status": "FAIL", "temporal": "NOT_CHECKED",
            "binding": "NOT_CHECKED", "authority": "UNVERIFIED", "authorization": "NOT_ESTABLISHED",
            "errors": [str(exc)], "warnings": warnings,
        }

    approval = payload["approval"]
    catalog = operation_catalog(contract, extension_registry)
    unknown_ops = sorted(set(approval["operations"]) - set(catalog))
    if unknown_ops:
        errors.append("approval operations must use canonical operation IDs; unknown: " + ", ".join(unknown_ops))
    concrete_targets, target_errors = _concrete_targets(approval["targets"])
    errors.extend(target_errors)
    if len(concrete_targets) != len(approval["targets"]):
        errors.append("approval targets must be unique concrete targets")

    issued_errors: list[str] = []
    issued = _parse_timestamp(approval.get("issued_at"), "issued_at", issued_errors)
    expires = _parse_timestamp(approval.get("expires_at"), "expires_at", issued_errors)
    now = reference_time or datetime.now(timezone.utc)
    if issued is not None and expires is not None:
        if issued >= expires:
            issued_errors.append("issued_at must be earlier than expires_at")
        if issued > now:
            issued_errors.append("issued_at must not be in the future")
        if expires <= now:
            issued_errors.append("approval is expired")
        max_ttl = int(cfg.get("approval_max_ttl_seconds", APPROVAL_MAX_TTL_SECONDS))
        if (expires - issued).total_seconds() > max_ttl:
            issued_errors.append(f"approval TTL exceeds maximum of {max_ttl} seconds")
    errors.extend(issued_errors)
    temporal = "VALID" if issued is not None and expires is not None and not issued_errors else "INVALID"

    binding, binding_errors, binding_warnings = _validate_action_binding(
        approval, boundary, kind="approval", required_gate=cfg.get("approval_binding_required_for_gate", "REQUIRE_EXPLICIT_APPROVAL"), consume=consume
    )
    errors.extend(binding_errors)
    warnings.extend(binding_warnings)

    replay_protection = "UNVERIFIED"
    if consume and replay_registry is None:
        errors.append("consume=True requires replay_registry for atomic single-use enforcement")
        replay_protection = "INVALID"
    elif replay_registry is not None and not errors:
        replay_protection, replay_error = _approval_replay_state(
            replay_registry, approval["approval_id"], approval["execution_nonce"], approval["action_digest"], consume=consume
        )
        if replay_error:
            errors.append(replay_error)
            if binding == "VALID":
                binding = "INVALID"

    object_validity = "VALID" if not errors else "INVALID"
    return {
        "object_validity": object_validity,
        "schema_status": "PASS",
        "temporal": temporal,
        "binding": binding,
        "approval_id": approval.get("approval_id"),
        "correlation_id": approval.get("correlation_id"),
        "action_digest": approval.get("action_digest"),
        "execution_nonce": approval.get("execution_nonce"),
        "replay_protection": replay_protection,
        "authority": "UNVERIFIED",
        "authorization": "NOT_ESTABLISHED",
        "errors": errors,
        "warnings": warnings,
    }


def validate_consumption_cli_args(args, parser) -> None:
    """Reject mixed actions before any possible ledger or other side effect."""
    if (args.consume_approval or args.consume_override) and any((
        args.distribution, args.trusted_manifest, args.release_manifest, args.emit_trust_manifest,
        args.bootstrap_project, args.readiness, args.project_root, args.project_file,
        args.action_boundary and args.runtime_action,
        args.policy, args.compiled_policy, args.route is not None,
        args.consume_approval and (args.protected_override or args.override_ledger or args.consume_override),
        args.consume_override and (args.approval_assertion or args.approval_ledger),
    )):
        parser.error("approval/override consumption requires one imminent action and cannot be combined with other validation or write operations")
    if args.consume_approval and not args.approval_assertion:
        parser.error("--consume-approval requires --approval-assertion")
    if args.consume_override and not args.protected_override:
        parser.error("--consume-override requires --protected-override")
