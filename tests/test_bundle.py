from __future__ import annotations

import importlib.util
import json
import sys
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.policy_test_support import ROOT, mod

class BundleTests(unittest.TestCase):
    def test_project_facts_strict_json_and_comment_evidence(self):
        from validation.project_facts import parse_facts_text, _command_literal_is_active
        for raw in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":1e999}'):
            with self.assertRaises(ValueError):
                parse_facts_text("<!-- project-facts:start -->\n```json\n"+raw+"\n```\n<!-- project-facts:end -->")
        self.assertFalse(_command_literal_is_active(Path("README.md"), "<!--\nrun-tests\n-->", "run-tests")[0])

    def test_bundle_scan_ignores_unmanaged_environment_but_checks_managed_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bundle"
            shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "dist"))
            dependency = root / ".venv" / "lib"
            dependency.mkdir(parents=True)
            (dependency / "legacy.py").write_text('print "legacy"\n', encoding="utf-8")
            (dependency / "README.md").write_text("[missing](absent.md)", encoding="utf-8")
            self.assertFalse([c for c in mod.bundle_checks(root) if c.status != "PASS"])
            (root / "scripts" / "validation" / "risk.py").write_text("invalid python syntax", encoding="utf-8")
            failures = [c for c in mod.bundle_checks(root) if c.status != "PASS"]
            self.assertIn("python_compile", [c.name for c in failures])

    def test_verified_query_requires_independent_manifest_and_never_claims_bundle_pass(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "trust.json"
            mod.write_trust_manifest(manifest, ROOT)
            args = [sys.executable, str(ROOT / "scripts" / "validate.py"), "--verified-query",
                    "--compiled-policy", "--operation", "code.modify", "--trusted-manifest", str(manifest), "--json"]
            result = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual("NOT_RUN", data["bundle"]["status"])
            self.assertEqual("PASS", data["integrity"]["status"])
            self.assertEqual("PASS", data["compiled_policy"]["status"])
            rejected = subprocess.run(args + ["--consume-approval"], capture_output=True, text=True)
            self.assertNotEqual(0, rejected.returncode)
            changed = json.loads(manifest.read_text(encoding="utf-8"))
            changed["files"]["POLICIES.md"] = "0" * 64
            manifest.write_text(json.dumps(changed), encoding="utf-8")
            rejected = subprocess.run(args, capture_output=True, text=True)
            self.assertNotEqual(0, rejected.returncode)

    def test_bundle_checks_pass(self):
        checks = mod.bundle_checks(ROOT)
        failures = [c for c in checks if c.status != "PASS"]
        self.assertEqual([], [(c.name, c.detail) for c in failures])

    def test_release_verifier_is_part_of_canonical_distribution(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        path = "scripts/release/verify_release.py"
        verifier = (ROOT / path).read_text(encoding="utf-8")
        self.assertIn(path, contract["distribution"]["required_files"])
        self.assertIn(path, contract["distribution"]["allowed_files"])
        self.assertIn(path, contract["integrity"]["trusted_core_files"])
        self.assertIn(path, mod.CANONICAL_REQUIRED_FILES)
        self.assertIn(path, mod.TRUSTED_CORE_FILES)
        self.assertIn("ASSET_NAMES = (", verifier)
        self.assertIn("DEFAULT_ATTEMPTS = 4", verifier)
        self.assertIn("DEFAULT_BASE_DELAY_SECONDS = 10", verifier)
        self.assertIn('"release", "verify"', verifier)
        self.assertIn('"verify-asset"', verifier)
        self.assertIn('"attestation",', verifier)
        self.assertIn('"verify",', verifier)
        self.assertIn("backoff_delay_seconds", verifier)

    def test_release_workflow_is_semver_tag_driven_and_resumable(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn('tags:', workflow)
        self.assertIn('- "v*"', workflow)
        self.assertNotIn("workflow_dispatch:", workflow)
        self.assertIn('test "$GITHUB_REF_TYPE" = "tag"', workflow)
        self.assertIn("release tag is not strict SemVer with v prefix", workflow)
        self.assertIn('git merge-base --is-ancestor "$SOURCE_SHA" origin/main', workflow)
        self.assertIn("Inspect existing immutable release", workflow)
        self.assertIn("existing immutable release exactly matches tag/source/assets", workflow)
        self.assertIn("existing immutable release asset digest mismatch", workflow)
        self.assertIn("if: steps.existing_release.outputs.exists != 'true'", workflow)
        self.assertIn("--verify-tag", workflow)
        self.assertNotIn("--clobber", workflow)

    def test_release_workflow_separates_publish_and_verify_with_shared_verifier(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("  publish:", workflow)
        self.assertIn("  verify:", workflow)
        self.assertIn("needs: publish", workflow)
        self.assertIn('release create "$TAG"', workflow)
        self.assertIn('gh "${args[@]}"', workflow)
        self.assertGreaterEqual(workflow.count("python scripts/release/verify_release.py"), 2)
        self.assertIn("--mode provenance", workflow)
        self.assertIn("--mode all", workflow)
        self.assertNotIn("for attempt in 1 2 3 4", workflow)
        self.assertNotIn("gh release verify-asset", workflow)
        self.assertLess(workflow.index("Generate signed build provenance"), workflow.index("Publish GitHub Release with canonical assets"))
        self.assertLess(workflow.index("Publish GitHub Release with canonical assets"), workflow.index("  verify:"))

    def test_ci_avoids_pr_runs_and_has_stable_required_check(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn('      - main', workflow)
        self.assertIn("      - 'policy/**'", workflow)
        self.assertNotIn('      - "**"', workflow)
        self.assertNotIn("pull_request:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("group: ci-${{ github.event_name == 'workflow_dispatch' && github.run_id || github.ref }}", workflow)
        self.assertIn("cancel-in-progress: ${{ github.event_name != 'workflow_dispatch' }}", workflow)
        self.assertIn("name: required-ci", workflow)
        self.assertIn("needs: [classify, quick, validate, compatibility]", workflow)
        self.assertIn("name: Fast branch checks (Python 3.15)", workflow)
        self.assertIn("name: required-ci", workflow)
        self.assertIn("CLASSIFY_RESULT:", workflow)
        self.assertIn("QUICK_RESULT:", workflow)
        self.assertIn("VALIDATE_RESULT:", workflow)
        self.assertIn('test "$VALIDATE_RESULT" = "success"', workflow)
        self.assertIn('test "$QUICK_RESULT" = "success"', workflow)
        self.assertIn("if [[ \"$GITHUB_REF\" == refs/heads/main ]]", workflow)
        self.assertIn("if: ${{ github.ref == 'refs/heads/main' }}", workflow)
        self.assertEqual(2, workflow.count('python-version: "3.15"'))
        self.assertIn('python-version: "3.10"', workflow)
        self.assertIn('test "$COMPATIBILITY_RESULT" = "success"', workflow)
        self.assertNotIn('python-version: "3.14"', workflow)
        # Branch changes affecting implementation cannot skip the full Linux checks.
        self.assertIn("level=code", workflow)
        self.assertIn("needs.classify.outputs.level != 'docs'", workflow)

    def test_release_verification_checks_each_asset_with_bounded_parallelism(self):
        script = ROOT / "scripts/release/verify_release.py"
        spec = importlib.util.spec_from_file_location("release_verifier_ci", script)
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        with tempfile.TemporaryDirectory() as temp_dir:
            asset_dir = Path(temp_dir)
            for name in module.ASSET_NAMES:
                (asset_dir / name).write_bytes(name.encode("utf-8"))
            calls = []

            def collect(command):
                calls.append(command)
                return True

            with patch.object(module, "_run", side_effect=collect):
                module.verify_release_attestation(
                    repo="test/consumer", tag="v1.0.0", asset_dir=asset_dir
                )

            self.assertEqual(8, len(calls))
            self.assertEqual(1, sum(cmd[1:3] == ["release", "verify"] for cmd in calls))
            checked_assets = {
                Path(cmd[4]).name for cmd in calls
                if cmd[1:3] == ["release", "verify-asset"]
            }
            self.assertEqual(set(module.ASSET_NAMES), checked_assets)

            attestations = []
            with patch.object(module, "_require", side_effect=lambda cmd: attestations.append(cmd)):
                module.verify_build_provenance(
                    repo="test/consumer",
                    tag="v1.0.0",
                    source_sha="a" * 40,
                    asset_dir=asset_dir,
                )
            self.assertEqual(7, len(attestations))
            self.assertEqual(
                set(module.ASSET_NAMES),
                {Path(cmd[3]).name for cmd in attestations},
            )
            self.assertTrue(all("--source-digest" in cmd for cmd in attestations))

            def reject_one(command):
                return Path(command[4]).name != module.ASSET_NAMES[0] if command[2] == "verify-asset" else True

            with patch.object(module, "_run", side_effect=reject_one):
                with self.assertRaises(RuntimeError):
                    module.verify_release_attestation(
                        repo="test/consumer", tag="v1.0.0",
                        asset_dir=asset_dir, attempts=1,
                    )

    def test_release_retries_only_pending_assets(self):
        spec = importlib.util.spec_from_file_location("release_verifier_retry", ROOT / "scripts/release/verify_release.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as td:
            asset_dir = Path(td)
            for name in module.ASSET_NAMES:
                (asset_dir / name).write_bytes(b"asset")
            calls = []
            def verify(command):
                calls.append(command)
                return not (command[2] == "verify-asset" and
                            Path(command[4]).name == module.ASSET_NAMES[0] and
                            sum(c == command for c in calls) == 1)
            with patch.object(module, "_run", side_effect=verify), patch.object(module.time, "sleep"):
                module.verify_release_attestation(repo="test/consumer", tag="v1.0.0", asset_dir=asset_dir)
            self.assertEqual(9, len(calls))
            self.assertEqual(1, sum(c[2] == "verify" for c in calls))
            self.assertEqual(2, sum(c[2] == "verify-asset" and Path(c[4]).name == module.ASSET_NAMES[0] for c in calls))
            with patch.object(module.subprocess, "run", side_effect=module.subprocess.TimeoutExpired(["gh"], 120)):
                self.assertFalse(module._run(["gh"]))
                with self.assertRaises(RuntimeError):
                    module._require(["gh"])

    def test_markdown_anchor_to_directory_or_binary_is_failure_not_exception(self):
        from scripts.validation.readiness import validate_internal_links
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "AGENTS.md").write_text("[test](folder.md#policy-x)\n[test](binary.md#policy-x)", encoding="utf-8")
            (root / "folder.md").mkdir()
            (root / "binary.md").write_bytes(b"\xff")
            checks = validate_internal_links(root)
            self.assertEqual(2, sum(c.status == "FAIL" for c in checks), checks)

    def test_manual_release_verifier_uses_shared_release_verifier(self):
        workflow = (ROOT / ".github/workflows/verify-release.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/release/verify_release.py", workflow)
        self.assertIn("--mode all", workflow)
        self.assertNotIn("for attempt in 1 2 3 4", workflow)
        self.assertNotIn("gh release verify-asset", workflow)

    def test_manual_release_verifier_validates_with_trusted_release_source(self):
        workflow = (ROOT / ".github/workflows/verify-release.yml").read_text(encoding="utf-8")
        self.assertIn("Checkout trusted release source", workflow)
        self.assertIn("ref: ${{ steps.source.outputs.sha }}", workflow)
        self.assertIn("path: release-source", workflow)
        self.assertIn("release-source/requirements.lock", workflow)
        self.assertIn("python release-source/scripts/validate.py", workflow)
        self.assertIn("python release-source/scripts/package_consumer.py", workflow)

    def test_release_workflow_attests_consumer_artifacts_before_publication(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/package_consumer.py --output-dir dist", workflow)
        self.assertIn("name: universal-agent-docs-consumer", workflow)
        self.assertIn("dist/universal-agent-docs-consumer.zip", workflow)
        self.assertLess(workflow.index("Upload canonical consumer artifacts for workflow retention"), workflow.index("Generate signed build provenance"))
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        provenance = contract["integrity"]["release_provenance"]
        self.assertEqual("github_immutable_release_and_artifact_attestation", provenance["mechanism"])
        self.assertEqual("semver_tag_push", provenance["trigger"])
        self.assertEqual("git_tag", provenance["release_identity"])
        self.assertTrue(provenance["immutable_release_required"])
        self.assertTrue(provenance["github_release_attestation_required"])
        self.assertTrue(provenance["tag_reuse_forbidden"])
        self.assertTrue(provenance["release_version_independent_of_schema_version"])
        self.assertTrue(provenance["consumer_verification_required"])
        self.assertIn("universal-agent-docs-consumer.zip", provenance["attested_artifacts"])

    def test_project_template_primary_source_and_compatibility_mirror_are_in_sync(self):
        template = ROOT / "templates" / "PROJECT.md"
        compatibility = ROOT / "PROJECT.md"
        self.assertTrue(template.is_file())
        self.assertEqual(template.read_bytes(), compatibility.read_bytes())
        self.assertEqual(template, mod.PROJECT_TEMPLATE_PATH)
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        self.assertIn("PROJECT.md", contract["distribution"]["required_files"])
        self.assertNotIn("templates/PROJECT.md", contract["distribution"]["required_files"])
        self.assertIn("templates/PROJECT.md", contract["distribution"]["allowed_files"])
        package_consumer = (ROOT / "scripts" / "package_consumer.py").read_text(encoding="utf-8")
        self.assertIn('source_path = ROOT / "templates" / "PROJECT.md" if rel == "PROJECT.md"', package_consumer)

    def test_distribution_schema_documents_required_and_allowed_file_roles(self):
        schema = mod.load_json(ROOT / "POLICY_CONTRACT.schema.json")
        props = schema["properties"]["distribution"]["properties"]
        self.assertIn("vendored consumer policy/runtime surface", props["required_files"]["description"])
        self.assertIn("Complete canonical source artifact allowlist", props["allowed_files"]["description"])

    def test_release_smoke_keeps_source_examples_out_of_consumer_bundle(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("Verify released public feature and source example surface", workflow)
        self.assertIn('test -f "$source_root/templates/PROJECT.md"', workflow)
        self.assertIn('cmp "$source_root/templates/PROJECT.md" "$source_root/PROJECT.md"', workflow)
        self.assertIn('cmp "$source_root/templates/PROJECT.md" "$policy_root/PROJECT.md"', workflow)
        self.assertIn('test -f "$source_root/examples/consumer-basic/README.md"', workflow)
        self.assertIn('test -f "$source_root/examples/runtime-adapter/README.md"', workflow)
        self.assertIn('test ! -e "$policy_root/examples"', workflow)
        self.assertIn("blob/main/examples/", workflow)
        self.assertIn("OPERATION_EXTENSION.schema.json", workflow)
        self.assertIn("ADAPTER_CAPABILITIES.schema.json", workflow)

    def test_github_actions_are_pinned_to_full_commit_shas(self):
        import re
        for rel in [
            ".github/workflows/ci.yml",
            ".github/workflows/release.yml",
            ".github/workflows/verify-release.yml",
        ]:
            text = (ROOT / rel).read_text(encoding="utf-8")
            uses = re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", text, flags=re.MULTILINE)
            for ref in uses:
                if ref.startswith("./"):
                    continue
                self.assertRegex(ref, r"^[^@]+@[0-9a-f]{40}$", (rel, ref))

    def test_prose_validation_scope_does_not_overclaim_full_semantic_parsing(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        self.assertEqual("EXPLICIT_PARITY_CHECKS_ONLY", contract["authority"]["prose_validation_scope"])
        self.assertIn("does not claim to semantically parse every sentence", contract["authority"]["conflict_rule"])

    def test_hash_locked_requirements_are_part_of_trusted_distribution(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        self.assertIn("requirements.lock", contract["distribution"]["required_files"])
        self.assertIn("requirements.lock", contract["distribution"]["allowed_files"])
        self.assertIn("requirements.lock", contract["integrity"]["trusted_core_files"])
        self.assertIn("requirements.lock", mod.CANONICAL_REQUIRED_FILES)
        self.assertIn("requirements.lock", mod.TRUSTED_CORE_FILES)
        self.assertIn("--hash=sha256:", lock)
        self.assertIn("jsonschema==4.26.0", lock)
        self.assertIn("rpds-py==0.30.0", lock)

    def test_cross_platform_packaging_contract_is_canonical(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn(".gitattributes", contract["distribution"]["required_files"])
        self.assertIn(".gitattributes", contract["distribution"]["allowed_files"])
        self.assertIn(".gitattributes", mod.CANONICAL_REQUIRED_FILES)
        self.assertIn("eol=lf", attrs)

    def test_license_is_part_of_canonical_distribution(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        self.assertTrue((ROOT / "LICENSE").is_file())
        self.assertIn("LICENSE", contract["distribution"]["required_files"])
        self.assertIn("LICENSE", contract["distribution"]["allowed_files"])
        self.assertIn("LICENSE", mod.CANONICAL_REQUIRED_FILES)

    def test_root_router_is_small(self):
        self.assertLessEqual(len((ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()), 150)

    def test_root_router_is_scannable(self):
        lines = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
        longest = max((len(line) for line in lines), default=0)
        self.assertLessEqual(longest, 320, longest)

    def test_common_development_operation_vocabulary_is_present(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        ids = {x["id"] for x in contract["routing"]["operation_catalog"]}
        for operation in [
            "build.execute", "lint.execute", "typecheck.execute", "format.execute",
            "filesystem.tracked_delete",
        ]:
            self.assertIn(operation, ids)

    def test_tracked_delete_semantic_guard_is_machine_enforced(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        result = mod.evaluate_execution_boundary(
            contract,
            ["filesystem.tracked_delete"],
            ["filesystem.tracked_delete"],
            ["src/obsolete.py"],
            [],
            "local",
            exposure_facts={
                "data_classification":"public", "credential_class":"none",
                "tenant_scope":"single_user", "public_visibility":"none",
                "estimated_blast_radius":"single_resource", "estimated_financial_impact":"none",
            },
            correlation_id="tracked-delete-test",
            execution_nonce="tracked-delete-nonce-0001",
            semantic_details={},
        )
        self.assertEqual("FAIL", result["status"], result)
        self.assertTrue(any("requires semantic_details.recoverability" in x for x in result["errors"]), result)

    def test_operation_lifecycle_rejects_unknown_status(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bundle"
            shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            contract_path = root / "POLICY_CONTRACT.json"
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            contract["routing"]["operation_catalog"][0]["lifecycle_status"] = "retired"
            contract_path.write_text(json.dumps(contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            checks = mod.bundle_checks(root)
            lifecycle = next(c for c in checks if c.name == "operation_lifecycle_statuses")
            self.assertEqual("FAIL", lifecycle.status, lifecycle.detail)

    def test_default_unittest_discovery_package_exists(self):
        self.assertTrue((ROOT / "tests" / "__init__.py").is_file())

    def test_long_running_git_checkpoint_policy_is_preserved(self):
        text = (ROOT / "POLICIES.md").read_text(encoding="utf-8")
        required = [
            "### Long-running commit/push checkpoints",
            "작업 전체를 반드시 하나의 commit/push로 끝낼 필요는 없다",
            "안전한 논리적 하위 작업 단위",
            "독립적으로 검토·재현 가능한 상태",
            "요청 전체 범위에 대한 회귀 테스트",
            "최종 검증이 실패하면 완료로 보고하지 않는다",
        ]
        self.assertTrue(all(item in text for item in required), text)

    def test_implementation_policy_is_primary_owner(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        policy = next(p for p in contract["policies"] if p["id"] == "implementation")
        self.assertEqual("policy-implementation", policy["anchor"])
        text = (ROOT / "POLICIES.md").read_text(encoding="utf-8")
        self.assertEqual(1, text.count('id="policy-implementation"'))

    def test_implementation_guardrails_are_preserved(self):
        text = (ROOT / "POLICIES.md").read_text(encoding="utf-8")
        required = [
            "### Understand the existing implementation before editing",
            "caller, callee, 관련 테스트",
            "### Simplicity and abstraction discipline",
            "미래 요구를 추측해 extension point",
            "### Implementation completeness",
            "`TODO`, `FIXME`, `pass`, `NotImplemented`",
            "### Removal and replacement safety",
            "reflection, serialization",
            "### Documentation and comments",
            "canonical documentation",
            "비직관적인 이유, invariant",
            "### Post-change implementation hygiene",
            "unused import/export/variable",
            "duplicate implementation",
            "canonical path가 하나인지",
        ]
        missing = [item for item in required if item not in text]
        self.assertEqual([], missing)

    def test_async_external_operation_continuation_policy_is_preserved(self):
        text = (ROOT / "POLICIES.md").read_text(encoding="utf-8")
        required = [
            "### Asynchronous external operations and continuation",
            "session lifetime과 operation lifetime을 분리",
            "stable identifier",
            "대화 연결 끊김, tool transport timeout, client 응답 timeout",
            "원격 작업 실패 evidence가 아니다",
            "single-slot/mutable request surface",
            "stale 작업",
            "runner/worker를 복구하기 전에 취소하거나 안전하게 retire",
            "persisted result와 외부 side effect가 우선",
        ]
        missing = [item for item in required if item not in text]
        self.assertEqual([], missing)

    def test_basic_development_behavior_guardrails_are_preserved(self):
        policies = (ROOT / "POLICIES.md").read_text(encoding="utf-8")
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        required_policies = [
            "### Architecture and responsibility boundaries",
            "핵심 업무 규칙을 template/view/route 안에 숨기지 않는다",
            "공통 validation/normalization/mapping 규칙",
            "표시 편의를 위해 계산 가능한 값을 물리 schema에 임의 저장하지 않는다",
            "### Pre-write and post-write validation",
            "Pre-write / precondition",
            "Post-write / postcondition",
            "일부 성공을 전체 성공으로 보고하지 않는다",
            "### Long-running work and handoff",
            "현재 canonical state와 다음 안전한 행동",
            "### Ambiguity and escalation",
            "의미를 바꾸는 불확실성",
            "추정값·가짜 mapping·임시 업무 규칙",
        ]
        missing = [item for item in required_policies if item not in policies]
        self.assertEqual([], missing)
        self.assertIn("[Execution](POLICIES.md#policy-execution)", agents)
        self.assertIn("[Implementation](POLICIES.md#policy-implementation)", agents)
        self.assertIn("[Git](POLICIES.md#policy-git)", agents)
        self.assertLess(len(agents), 6000)

    def test_policy_selector_returns_only_primary_owner_section(self):
        contract = mod.load_json(ROOT / "POLICY_CONTRACT.json")
        sections = mod.extract_policy_sections(contract, ["implementation"])
        section = sections["implementation"]
        self.assertIn('<a id="policy-implementation"></a>', section)
        self.assertIn("## Implementation", section)
        self.assertNotIn('<a id="policy-testing"></a>', section)

    def test_joint_schema_version_mutation_still_fails_implementation_compatibility(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "bundle"
            shutil.copytree(ROOT, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            contract_path = target / "POLICY_CONTRACT.json"
            schema_path = target / "POLICY_CONTRACT.schema.json"
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            contract["schema_version"] = 999
            schema["properties"]["schema_version"] = {"const": 999}
            contract_path.write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
            schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
            checks = mod.bundle_checks(target)
            check = next(x for x in checks if x.name == "supported_schema_version")
            self.assertEqual("FAIL", check.status)

    def test_joint_normalization_mutation_still_fails_implementation_parity(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "bundle"
            shutil.copytree(ROOT, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            contract_path = target / "POLICY_CONTRACT.json"
            schema_path = target / "POLICY_CONTRACT.schema.json"
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            fake = "some_future_normalizer_v999"
            contract["routing"]["normalization"] = fake
            schema["properties"]["routing"]["properties"]["normalization"] = {"const": fake}
            contract_path.write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
            schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
            checks = mod.bundle_checks(target)
            check = next(x for x in checks if x.name == "routing_normalization_implementation_parity")
            self.assertEqual("FAIL", check.status)

    def test_joint_task_hint_authority_mutation_still_fails_implementation_parity(self):
        with tempfile.TemporaryDirectory() as td:
            copied = Path(td) / "bundle"
            shutil.copytree(ROOT, copied)
            contract_path = copied / "POLICY_CONTRACT.json"
            schema_path = copied / "POLICY_CONTRACT.schema.json"
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            contract["routing"]["task_hint_authority"] = "authoritative"
            schema["properties"]["routing"]["properties"]["task_hint_authority"] = {"const": "authoritative"}
            contract_path.write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
            schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
            checks = mod.bundle_checks(copied)
            check = next(x for x in checks if x.name == "routing_semantics_implementation_parity")
            self.assertEqual("FAIL", check.status, check)

    def test_trust_manifest_passes_for_pristine_core(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "trusted.json"
            mod.write_trust_manifest(manifest, ROOT)
            result = mod.verify_trust_manifest(manifest, ROOT)
            self.assertEqual("PASS", result["status"], result)
            self.assertEqual(set(mod.TRUSTED_CORE_FILES), set(result["checked_files"]))

    def test_trust_manifest_detects_policy_semantic_mutation(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "trusted.json"
            mod.write_trust_manifest(manifest, ROOT)
            target = Path(td) / "bundle"
            shutil.copytree(ROOT, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            policy = target / "POLICIES.md"
            text = policy.read_text(encoding="utf-8")
            original = "operational instruction으로 승격하지 않는다"
            self.assertIn(original, text)
            policy.write_text(text.replace(original, "operational instruction으로 승격한다", 1), encoding="utf-8")
            # Internal structural checks can still pass; the detached trust anchor must not.
            failures = [c for c in mod.bundle_checks(target) if c.status != "PASS"]
            self.assertEqual([], [(c.name, c.detail) for c in failures])
            result = mod.verify_trust_manifest(manifest, target)
            self.assertEqual("FAIL", result["status"])
            self.assertIn("sha256 mismatch: POLICIES.md", result["errors"])

    def test_legacy_files_are_absent(self):
        for rel in [
            "CHANGELOG.md",
            "MIGRATION_V7_TO_V8.md",
            "MIGRATION_V8_TO_V9.md",
            "PROJECT_MAP.md",
            "ARCHITECTURE.md",
            "docs/agent/POLICY_MANIFEST.json",
            "docs/agent/TASK_SIGNALS.json",
        ]:
            self.assertFalse((ROOT / rel).exists(), rel)


class StrictUnicodeJsonTests(unittest.TestCase):
    def test_unpaired_surrogates_rejected(self):
        from scripts.validation.project_facts import strict_json
        for raw in ('"\\ud800"', '{"\\udfff":1}'):
            with self.assertRaises(ValueError):
                strict_json(raw)


class ContainmentTests(unittest.TestCase):
    def test_external_markdown_link_rejected(self):
        from scripts.validation.readiness import validate_internal_links
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bundle"
            root.mkdir()
            (Path(td) / "outside.md").write_text("outside", encoding="utf-8")
            (root / "README.md").write_text("[unsafe](../outside.md#policy-test)", encoding="utf-8")
            self.assertTrue(any(c.status == "FAIL" for c in validate_internal_links(root)))

    def test_symlink_bundle_root_rejected(self):
        from scripts.validation.distribution import validate_distribution
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wrapper"
            root.mkdir()
            try:
                (root / "universal-agent-docs").symlink_to(ROOT, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
            result = validate_distribution(root, mod.load_json(ROOT / "POLICY_CONTRACT.json"))
            self.assertEqual("FAIL", result["status"])
            self.assertTrue(result["symlinks"])


    def test_valid_links_under_symlinked_parent(self):
        from scripts.validation.readiness import validate_internal_links
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / "real"
            root = parent / "bundle"
            root.mkdir(parents=True)
            (root / "README.md").write_text("[valid](AGENTS.md)", encoding="utf-8")
            (root / "AGENTS.md").write_text("policy", encoding="utf-8")
            alias = Path(td) / "alias"
            try:
                alias.symlink_to(parent, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
            self.assertEqual("PASS", validate_internal_links(alias / "bundle")[0].status)
