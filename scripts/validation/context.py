from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Iterable

from .contract import AGENTS_PATH, POLICIES_PATH, ROOT, CONTRACT_PATH, SUPPORTED_SCHEMA_VERSIONS, load_json
from .integrity import verify_trust_manifest
from .readiness import extract_policy_sections
from .routing import operation_catalog, route_policies


def extract_always_on_invariants(path: Path = AGENTS_PATH) -> str:
    text = path.read_text(encoding="utf-8")
    start_token = "## 2. Always-on invariants"
    end_token = "\n## 3. "
    start = text.find(start_token)
    if start < 0:
        raise ValueError("AGENTS.md is missing the always-on invariants section")
    end = text.find(end_token, start)
    if end < 0:
        end = len(text)
    return text[start:end].strip()


def _compact_policy_section(section: str, operations: set[str]) -> str:
    """Keep normative prose; defer only explicitly identified reference/report material."""
    lines = section.splitlines()
    kept: list[str] = []
    skipping = False
    reference = False
    for index, line in enumerate(lines):
        if line.startswith("### "):
            heading = line[4:].strip()
            skipping = "completion report" in heading.casefold() or heading == "Execution completion evidence"
            reference = index + 1 < len(lines) and lines[index + 1] == "<!-- compiled-context:reference -->"
            if heading == "Execution completion evidence":
                kept.extend([line, "외부 부작용·민감 접근·capability 제약이 중요한 작업은 원문 보고 양식(--policy execution)을 확인한다.", ""])
            if reference:
                kept.extend([line, "", "세부 항목은 해당 primary-owner 원문(`--policy`)에서 확인한다. 관련 위험에는 반드시 적용한다.", ""])
                continue
        elif line.startswith("## "):
            skipping = reference = False
        if reference:
            if line == "<!-- compiled-context:reference -->":
                continue
            if line.startswith("- "):
                # Include explicitly selected canonical scenarios, defer other reference bullets.
                if line.startswith("- **`test.scenario.") and any(f"`{operation}`" in line for operation in operations):
                    kept.append(line)
                continue
            kept.append(line)
            continue
        if not skipping:
            kept.append(line)
    return "\n".join(kept).strip()


def compile_policy_view(
    contract: dict,
    task_text: str = "",
    operations: Iterable[str] = (),
    resources: Iterable[str] = (),
    routing_mode: str = "advisory",
    extension_registry: dict | None = None,
) -> dict:
    """Compile task-specific context without creating a new policy Source of Truth."""
    routing = route_policies(
        contract,
        task_text,
        operations,
        resources,
        routing_mode,
        extension_registry=extension_registry,
    )
    catalog = operation_catalog(contract, extension_registry)
    operation_contracts = []
    for operation_id in routing["canonical_operations"]:
        operation = catalog[operation_id]
        operation_contracts.append({
            key: operation[key]
            for key in (
                "id", "policies", "effect_floor", "requires_execution_policy",
                "lifecycle_status", "extension_namespace", "supported_adapters",
                "exposure_floor", "production_effect",
            )
            if key in operation
        })
    raw_policy_sections = extract_policy_sections(contract, routing["policies"], POLICIES_PATH)
    policy_sections = {
        policy_id: _compact_policy_section(section, set(routing["canonical_operations"]))
        for policy_id, section in raw_policy_sections.items()
    }
    always_on = extract_always_on_invariants()
    extension_used = any("extension_namespace" in item for item in operation_contracts)
    return {
        "status": routing["routing_status"],
        "sources": {
            "always_on_invariants": "AGENTS.md#2-always-on-invariants",
            "machine_contract": "POLICY_CONTRACT.json",
            "human_policy": "POLICIES.md",
        },
        "always_on_invariants": always_on,
        "routing": routing,
        "operations": operation_contracts,
        "policy_sections": policy_sections,
        "operation_extension": (
            {
                "digest": extension_registry.get("combined_digest"),
                "namespaces": extension_registry.get("namespaces", []),
                "integrity": extension_registry.get("integrity", "UNVERIFIED"),
                "authority": extension_registry.get("authority", "NOT_ESTABLISHED"),
            }
            if extension_registry and extension_used else None
        ),
        "context_metrics": {
            "full_policy_chars": len(POLICIES_PATH.read_text(encoding="utf-8")),
            "selected_policy_chars": sum(len(section) for section in policy_sections.values()),
            "always_on_chars": len(always_on),
        },
    }


def render_compiled_policy_view(view: dict) -> str:
    lines = [
        "# Compiled policy view",
        "",
        "Sources: AGENTS.md (always-on invariants), POLICY_CONTRACT.json (machine semantics), "
        "POLICIES.md (selected human primary-owner sections).",
        "",
        view["always_on_invariants"],
        "",
        "## Contract-derived operation summary",
    ]
    if not view["operations"]:
        lines.append("- No canonical operation resolved.")
    for operation in view["operations"]:
        suffix = ""
        if operation.get("extension_namespace"):
            suffix = (
                f"; extension={operation['extension_namespace']}; "
                f"supported_adapters={','.join(operation.get('supported_adapters', []))}"
            )
        lines.append(
            f"- `{operation['id']}`: effect_floor={operation['effect_floor']}; "
            f"policies={','.join(operation.get('policies', []))}; "
            f"requires_execution_policy={str(operation.get('requires_execution_policy', False)).lower()}"
            f"{suffix}"
        )
    if view.get("operation_extension"):
        extension = view["operation_extension"]
        lines.extend([
            "",
            f"Operation extension digest: `{extension['digest']}`",
            f"Operation extension integrity: {extension['integrity']}; authority: {extension['authority']}",
        ])
    warnings = view["routing"].get("warnings", [])
    errors = view["routing"].get("errors", [])
    if warnings or errors:
        lines.extend(["", "## Routing diagnostics"])
        lines.extend(f"- warning: {item}" for item in warnings)
        lines.extend(f"- error: {item}" for item in errors)
    if view["policy_sections"]:
        lines.extend(["", "## Applicable primary-owner policy sections", ""])
        lines.append("\n\n".join(view["policy_sections"].values()))
    return "\n".join(lines).rstrip() + "\n"


def run_verified_core_query(args, parser) -> int:
    """Fast, non-authorizing guidance using an independently trusted core manifest."""
    if not args.trusted_manifest or not (args.policy or args.compiled_policy or args.route is not None):
        parser.error("--verified-query requires --trusted-manifest and a policy or route query")
    if args.policy and (args.compiled_policy or args.route is not None):
        parser.error("--verified-query accepts one guidance query at a time")
    if any((args.action_boundary, args.runtime_action, args.readiness, args.project_root, args.project_file,
            args.distribution, args.release_manifest, args.emit_trust_manifest, args.approval_assertion,
            args.approval_ledger, args.consume_approval, args.protected_override, args.override_ledger,
            args.consume_override, args.bootstrap_project, args.bootstrap_output, args.bootstrap_force,
            args.operation_extension, args.adapter_capabilities, args.trusted_extension_digest, args.trusted_capability_digest)):
        parser.error("--verified-query is only for core read-only guidance; cannot be combined with validation, extension, or consumption actions")
    result = {"bundle": {"status": "NOT_RUN", "checks": [], "mode": "trusted_core_query"}}
    try:
        contract = load_json(CONTRACT_PATH)
        integrity = verify_trust_manifest(args.trusted_manifest, ROOT)
        result["integrity"] = integrity
        if integrity["status"] != "PASS" or contract.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError("trusted core manifest or schema version mismatch")
        if args.compiled_policy:
            view = compile_policy_view(contract, args.route or "", args.operation, args.resource, args.routing_mode)
            result["compiled_policy"] = view
            rendered, status = render_compiled_policy_view(view), view["status"]
        elif args.policy:
            sections = extract_policy_sections(contract, args.policy, POLICIES_PATH)
            result["policy_sections"] = sections
            rendered, status = "\n\n".join(sections.values()), "PASS"
        else:
            routing = route_policies(contract, args.route, args.operation, args.resource, args.routing_mode)
            result["routing"] = routing
            rendered, status = json.dumps(routing, ensure_ascii=False, indent=2), routing["routing_status"]
    except (ValueError, OSError, KeyError, TypeError) as exc:
        result["error"] = str(exc)
        rendered, status = str(exc), "FAIL"
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif "error" in result:
        print(rendered, file=sys.stderr)
    else:
        print("Trusted core integrity: PASS; full bundle validation: NOT_RUN", file=sys.stderr)
        print(rendered)
    return int(status == "FAIL")
