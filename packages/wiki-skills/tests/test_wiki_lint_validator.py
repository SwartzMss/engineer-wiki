from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "skills" / "wiki-lint" / "scripts" / "validate.py"
spec = importlib.util.spec_from_file_location("wiki_lint_validate", SCRIPT)
validate = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(validate)
Validator = validate.Validator

FIXTURES = Path(__file__).parent / "fixtures" / "wiki-lint"


class SnapshotTests(unittest.TestCase):
    def test_filesystem_revision_golden_vector(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a b.txt").write_bytes(b"alpha\n")
            (root / "docs").mkdir()
            (root / "docs" / "设计.md").write_bytes(b"beta\n")
            (root / "}z%name#1.txt").write_bytes(b"gamma\n")
            _, snapshot, _ = Validator.inventory_directory(root)
        self.assertEqual(snapshot, "sha256:a1d4427d4ddfee3996f6dfab6e5107f1eeee3f11d2a298f96fb389754e410ffa")

    def test_hidden_files_participate_but_git_metadata_and_empty_dirs_do_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "page.md").write_text("# Page\n", encoding="utf-8")
            _, first, _ = Validator.inventory_directory(root)
            (root / ".hidden").write_text("hidden\n", encoding="utf-8")
            _, second, _ = Validator.inventory_directory(root)
            self.assertNotEqual(first, second)
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text("git metadata\n", encoding="utf-8")
            (root / "empty").mkdir()
            _, third, _ = Validator.inventory_directory(root)
            self.assertEqual(second, third)

    def test_file_creation_order_does_not_change_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, right = Path(tmp) / "left", Path(tmp) / "right"
            left.mkdir()
            right.mkdir()
            for name in ("z.md", "a.md", "m.md"):
                (left / name).write_text(name, encoding="utf-8")
            for name in ("m.md", "a.md", "z.md"):
                (right / name).write_text(name, encoding="utf-8")
            self.assertEqual(Validator.inventory_directory(left)[1], Validator.inventory_directory(right)[1])

    def test_file_metadata_does_not_change_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "page.md"
            path.write_text("# Page\n", encoding="utf-8")
            before = Validator.inventory_directory(root)[1]
            os.utime(path, (1234567890, 1234567890))
            after = Validator.inventory_directory(root)[1]
            self.assertEqual(before, after)

    def test_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.txt"
            target.write_text("content", encoding="utf-8")
            try:
                (root / "link.txt").symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation is unavailable on this platform")
            with self.assertRaises(validate.InventoryError):
                Validator.inventory_directory(root)


    def test_git_metadata_symlink_is_rejected_not_silently_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "external"
            target.mkdir()
            (target / "secret.txt").write_text("outside", encoding="utf-8")
            try:
                (root / ".git").symlink_to(target, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation is unavailable on this platform")
            with self.assertRaises(validate.InventoryError):
                Validator.inventory_directory(root)


class ValidationTests(unittest.TestCase):
    def test_valid_fixture_passes_and_reports_snapshot(self):
        report = Validator(FIXTURES / "valid").run()
        self.assertEqual(report["deterministic_status"], "PASS")
        self.assertIsNotNone(report["candidate_snapshot"])
        self.assertEqual(report["evidence_checked"], 1)
        self.assertEqual(report["snapshot_stability"], "unchanged_during_check")
        self.assertEqual(report["base_snapshot_stability"], "not_provided")
        self.assertEqual(report["evidence_content_status"], "NOT_CHECKED")

    def test_invalid_fixture_reports_broken_link_footnote_and_evidence(self):
        report = Validator(FIXTURES / "invalid").run()
        codes = {item["code"] for item in report["findings"]}
        self.assertEqual(report["deterministic_status"], "ISSUES")
        self.assertIn("BROKEN_LINK", codes)
        self.assertIn("MISSING_FOOTNOTE", codes)
        self.assertIn("DUPLICATE_FOOTNOTE", codes)
        self.assertIn("INVALID_REVISION", codes)
        self.assertIn("INVALID_LOCATOR_PATH", codes)

    def test_base_and_candidate_snapshots_are_both_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, candidate = Path(tmp) / "base", Path(tmp) / "candidate"
            base.mkdir()
            candidate.mkdir()
            (base / "index.md").write_text("# Base\n", encoding="utf-8")
            (candidate / "index.md").write_text("# Candidate\n", encoding="utf-8")
            report = Validator(candidate, base).run()
        self.assertTrue(report["base_snapshot"].startswith("sha256:"))
        self.assertTrue(report["candidate_snapshot"].startswith("sha256:"))
        self.assertNotEqual(report["base_snapshot"], report["candidate_snapshot"])
        self.assertEqual(report["base_snapshot_stability"], "unchanged_during_check")

    def test_candidate_change_during_check_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.md").write_text("# Original\n", encoding="utf-8")

            class MutatingValidator(Validator):
                mutated = False

                @classmethod
                def inventory_directory(cls, target):
                    result = super().inventory_directory(target)
                    if Path(target) == root and not cls.mutated:
                        cls.mutated = True
                        (root / "index.md").write_text("# Changed\n", encoding="utf-8")
                    return result

            report = MutatingValidator(root).run()
        self.assertEqual(report["deterministic_status"], "BLOCKED")
        self.assertEqual(report["snapshot_stability"], "changed_during_check")

    def test_base_change_during_check_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, candidate = Path(tmp) / "base", Path(tmp) / "candidate"
            base.mkdir()
            candidate.mkdir()
            (base / "index.md").write_text("# Base\n", encoding="utf-8")
            (candidate / "index.md").write_text("# Candidate\n", encoding="utf-8")

            class MutatingBaseValidator(Validator):
                mutated = False

                @classmethod
                def inventory_directory(cls, target):
                    result = super().inventory_directory(target)
                    if Path(target) == base and not cls.mutated:
                        cls.mutated = True
                        (base / "index.md").write_text("# Changed base\n", encoding="utf-8")
                    return result

            report = MutatingBaseValidator(candidate, base).run()
        self.assertEqual(report["deterministic_status"], "BLOCKED")
        self.assertEqual(report["base_snapshot_stability"], "changed_during_check")
        self.assertIn("BASE_CHANGED_DURING_CHECK", {item["code"] for item in report["findings"]})

    def test_missing_base_snapshot_blocks_and_marks_stability_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "candidate"
            candidate.mkdir()
            (candidate / "index.md").write_text("# Candidate\n", encoding="utf-8")
            missing_base = Path(tmp) / "missing-base"
            report = Validator(candidate, missing_base).run()
        self.assertEqual(report["deterministic_status"], "BLOCKED")
        self.assertEqual(report["snapshot_stability"], "not_verified")
        self.assertEqual(report["base_snapshot_stability"], "not_verified")

    def test_same_page_anchor_link_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.md").write_text("# Overview\n\n[Jump](#overview)\n", encoding="utf-8")
            self.assertEqual(Validator(root).run()["deterministic_status"], "PASS")

    def test_broken_anchor_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.md").write_text("# Overview\n\n[Jump](#missing)\n", encoding="utf-8")
            report = Validator(root).run()
        self.assertIn("BROKEN_ANCHOR", {item["code"] for item in report["findings"]})

    def test_reference_link_resolves_local_file_and_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.md").write_text(
                '# Overview\n\n[Details][design]\n\n[design]:\n  <Design Notes.md#setup> "Setup"\n'
                '\n```md\n[example]: missing.md\n```\n',
                encoding="utf-8",
            )
            (root / "Design Notes.md").write_text("# Setup\n", encoding="utf-8")
            report = Validator(root).run()
        self.assertEqual(report["deterministic_status"], "PASS", report["findings"])

    def test_reference_links_report_broken_target_and_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.md").write_text(
                "# Overview\n\n[Details][missing] and [Jump][bad-anchor].\n\n"
                "[missing]: missing.md\n[bad-anchor]: #missing\n",
                encoding="utf-8",
            )
            report = Validator(root).run()
        self.assertEqual(report["deterministic_status"], "ISSUES")
        self.assertEqual({item["code"] for item in report["findings"]}, {"BROKEN_LINK", "BROKEN_ANCHOR"})

    def test_docx_evidence_requires_original_hash_and_parser_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "# Docs\n\nStatement. [^doc]\n\n[^doc]: source=specs; revision=sha256:" + "a" * 64 + "; locator=document.block(specs/power.docx#paragraph:2)\n"
            (root / "index.md").write_text(body, encoding="utf-8")
            report = Validator(root).run()
        self.assertIn("DOCX_EVIDENCE_METADATA_MISSING", {item["code"] for item in report["findings"]})

    def test_docx_evidence_accepts_git_and_filesystem_sources(self):
        for adapter, revision in (("git", "a" * 40), ("filesystem", "sha256:" + "b" * 64)):
            with self.subTest(adapter=adapter), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "sources.yaml").write_text(
                    f"schema_version: 1\nsources:\n  - id: specs\n    adapter: {adapter}\n"
                    f"    location: ../specs\n    revision: {revision}\n",
                    encoding="utf-8",
                )
                evidence = (
                    f"source=specs; revision={revision}; locator=document.block(power.docx#paragraph:2); "
                    f"file_sha256={'c' * 64}; parser_version=1.0"
                )
                page = root / "index.md"
                page.write_text(f"# Docs\n\nStatement. [^doc]\n\n[^doc]: {evidence}\n", encoding="utf-8")
                report = Validator(root).run()
                self.assertEqual(report["deterministic_status"], "PASS", report["findings"])
                self.assertEqual(report["evidence_content_unverified"], 1)

                invalid_evidence = evidence.replace("c" * 64, "invalid-hash")
                page.write_text(f"# Docs\n\nStatement. [^doc]\n\n[^doc]: {invalid_evidence}\n", encoding="utf-8")
                report = Validator(root).run()
                self.assertIn("INVALID_DOCX_FILE_SHA256", {item["code"] for item in report["findings"]})

    def test_duplicate_source_ids_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            content = "schema_version: 1\nsources:\n" + "  - id: duplicate\n    adapter: git\n    location: ../a\n    revision: " + "a" * 40 + "\n" + "  - id: duplicate\n    adapter: git\n    location: ../b\n    revision: " + "b" * 40 + "\n"
            (root / "sources.yaml").write_text(content, encoding="utf-8")
            (root / "index.md").write_text("# Index\n", encoding="utf-8")
            report = Validator(root).run()
        self.assertIn("INVALID_SOURCES_YAML", {item["code"] for item in report["findings"]})

    def test_unclosed_fence_is_reported_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.md").write_text("# Index\n\n```python\nprint('x')\n", encoding="utf-8")
            report = Validator(root).run()
        self.assertIn("INVALID_MARKDOWN_FENCE", {item["code"] for item in report["findings"]})

    def test_single_line_locator_shorthand_is_accepted_and_malformed_rejected(self):
        for adapter, revision, prefix in (
            ("git", "a" * 40, "git.line_range"),
            ("filesystem", "sha256:" + "b" * 64, "filesystem.line_range"),
        ):
            with self.subTest(adapter=adapter), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "sources.yaml").write_text(
                    f"schema_version: 1\nsources:\n  - id: code\n    adapter: {adapter}\n"
                    f"    location: ../code\n    revision: {revision}\n",
                    encoding="utf-8",
                )
                page = root / "index.md"
                page.write_text(
                    "# Code\n\nSingle line fact. [^e1]\n\n"
                    f"[^e1]: source=code; revision={revision}; locator={prefix}(src/startup.cpp#L1); kind=implementation\n",
                    encoding="utf-8",
                )
                report = Validator(root).run()
                self.assertEqual(report["deterministic_status"], "PASS", report["findings"])
                self.assertEqual(report["evidence_checked"], 1)

                for bad_suffix, expected_code in (
                    ("#L0", "INVALID_LOCATOR"),
                    ("#L1-", "INVALID_LOCATOR"),
                    ("#L1-2", "INVALID_LOCATOR"),
                    ("#L5-L3", "INVALID_LOCATOR_RANGE"),
                ):
                    page.write_text(
                        "# Code\n\nBad fact. [^e1]\n\n"
                        f"[^e1]: source=code; revision={revision}; locator={prefix}(src/startup.cpp{bad_suffix})\n",
                        encoding="utf-8",
                    )
                    bad_report = Validator(root).run()
                    self.assertIn(expected_code, {item["code"] for item in bad_report["findings"]}, bad_suffix)

    def test_cli_exit_codes_and_json_output(self):
        valid = subprocess.run([sys.executable, str(SCRIPT), str(FIXTURES / "valid"), "--json"], capture_output=True, text=True, encoding="utf-8")
        invalid = subprocess.run([sys.executable, str(SCRIPT), str(FIXTURES / "invalid"), "--json"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout)["deterministic_status"], "PASS")
        self.assertEqual(invalid.returncode, 1, invalid.stderr)
        self.assertEqual(json.loads(invalid.stdout)["deterministic_status"], "ISSUES")


if __name__ == "__main__":
    unittest.main()
