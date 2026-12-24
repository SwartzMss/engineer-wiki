from __future__ import annotations

import re
import unittest
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
SKILL_NAMES = ("wiki-init", "wiki-ingest", "wiki-query", "wiki-deepquery", "wiki-update")


def local_markdown_links(markdown: str) -> list[str]:
    links = []
    for match in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", markdown):
        destination = match.group(1).strip().split()[0].strip("<>")
        parsed = urlsplit(destination)
        if parsed.scheme or parsed.netloc or destination.startswith("#"):
            continue
        path = destination.split("#", 1)[0]
        if path:
            links.append(path)
    return links


class SkillBundleTests(unittest.TestCase):
    def test_all_skill_manifest_links_stay_inside_the_skill_directory(self):
        manifests = [ROOT / "SKILL.md"] + [
            ROOT / "skills" / name / "SKILL.md" for name in SKILL_NAMES
        ]
        for manifest in manifests:
            with self.subTest(manifest=manifest):
                skill_root = manifest.parent.resolve()
                for destination in local_markdown_links(manifest.read_text(encoding="utf-8")):
                    resolved = (manifest.parent / destination).resolve()
                    self.assertTrue(
                        resolved.is_relative_to(skill_root),
                        f"{manifest}: reference escapes its Skill directory: {destination}",
                    )
                    self.assertTrue(resolved.is_file(), f"{manifest}: missing reference: {destination}")

    def test_all_skill_markdown_links_stay_valid_and_inside_the_skill_directory(self):
        for name in (*SKILL_NAMES, "wiki-lint"):
            skill_root = (ROOT / "skills" / name).resolve()
            for md_file in sorted(skill_root.rglob("*.md")):
                with self.subTest(file=md_file):
                    for destination in local_markdown_links(md_file.read_text(encoding="utf-8")):
                        resolved = (md_file.parent / destination).resolve()
                        self.assertTrue(
                            resolved.is_relative_to(skill_root),
                            f"{md_file}: reference escapes its Skill directory: {destination}",
                        )
                        self.assertTrue(resolved.is_file(), f"{md_file}: missing reference: {destination}")

    def test_standalone_ingest_and_update_validators_match_the_canonical_copy(self):
        canonical = (ROOT / "skills" / "wiki-lint" / "scripts" / "validate.py").read_bytes()
        for name in ("wiki-ingest", "wiki-update"):
            with self.subTest(skill=name):
                installed_copy = (ROOT / "skills" / name / "scripts" / "validate.py").read_bytes()
                self.assertEqual(installed_copy, canonical)

    def test_direct_skill_candidate_check_docs_are_self_contained(self):
        for name in ("wiki-ingest", "wiki-update"):
            with self.subTest(skill=name):
                skill_root = ROOT / "skills" / name
                guide = skill_root / "references" / "candidate-checks.md"
                self.assertTrue(guide.is_file())
                text = guide.read_text(encoding="utf-8")
                self.assertIn("python scripts/validate.py", text)
                self.assertIn("lint-rules.md", text)
                self.assertNotIn("../../docs/", text)


if __name__ == "__main__":
    unittest.main()
