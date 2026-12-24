#!/usr/bin/env python3
"""Install the Monorepo's shared DOCX Parser, Code Intel engine, and Engineer Wiki Web together."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


APP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
PARSER_ROOT = REPO_ROOT / "packages" / "wiki-document"
CODE_INTEL_ROOT = REPO_ROOT / "packages" / "wiki-code-intel"
SKILLS_INSTALLER = REPO_ROOT / "packages" / "wiki-skills" / "scripts" / "install.py"


def run_pip(*arguments: str) -> None:
    subprocess.run([sys.executable, "-m", "pip", *arguments], check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Install the shared local DOCX Parser, Code Intel engine, and Engineer Wiki Web "
            "into the current Python environment."
        )
    )
    parser.add_argument(
        "--dev",
        action="store_true",
        help="Also install Web development and test dependencies.",
    )
    parser.add_argument(
        "--parser-wheelhouse",
        type=Path,
        help=(
            "Install engineer-wiki-document from a prebuilt local wheelhouse "
            "using pip --no-index instead of installing the local source tree."
        ),
    )
    parser.add_argument(
        "--wheelhouse",
        type=Path,
        help=(
            "Install all Python dependencies offline from a local wheelhouse "
            "using pip --no-index --find-links (for air-gapped intranet deployments)."
        ),
    )
    parser.add_argument(
        "--skills-target",
        type=Path,
        help=(
            "Optionally install the five Monorepo Wiki Skills into this host Skills directory "
            "(for example ~/.trae/skills)."
        ),
    )
    parser.add_argument(
        "--force-skills",
        action="store_true",
        help="Overwrite existing managed Wiki Skills when --skills-target is specified.",
    )
    args = parser.parse_args(argv)

    if not (PARSER_ROOT / "pyproject.toml").is_file():
        parser.error(f"找不到 Monorepo DOCX Parser：{PARSER_ROOT}")

    offline_find_links: list[str] = []
    if args.wheelhouse is not None:
        wheelhouse = args.wheelhouse.expanduser().resolve()
        if not wheelhouse.is_dir() or not any(wheelhouse.glob("*.whl")):
            parser.error(f"离线 Wheelhouse 不存在或没有 Wheel：{wheelhouse}")
        offline_find_links = ["--no-index", "--find-links", str(wheelhouse), "--no-build-isolation"]

    if args.parser_wheelhouse is not None:
        parser_wh = args.parser_wheelhouse.expanduser().resolve()
        if not parser_wh.is_dir() or not any(parser_wh.glob("*.whl")):
            parser.error(f"Parser Wheelhouse 不存在或没有 Wheel：{parser_wh}")
        run_pip(
            "install",
            "--no-index",
            "--find-links",
            str(parser_wh),
            "engineer-wiki-document",
        )
    else:
        run_pip("install", *offline_find_links, "--editable", str(PARSER_ROOT))

    if (CODE_INTEL_ROOT / "pyproject.toml").is_file():
        run_pip("install", "--no-deps", *offline_find_links, "--editable", str(CODE_INTEL_ROOT))

    web_requirement = str(APP_ROOT) + ("[dev]" if args.dev else "")
    run_pip("install", *offline_find_links, "--editable", web_requirement)

    if args.skills_target is not None:
        if not SKILLS_INSTALLER.is_file():
            parser.error(f"找不到 Skills 安装器：{SKILLS_INSTALLER}")
        skills_cmd = [
            sys.executable,
            str(SKILLS_INSTALLER),
            "--target",
            str(args.skills_target),
            "--skip-parser",
        ]
        if args.force_skills:
            skills_cmd.append("--force")
        subprocess.run(skills_cmd, check=True)

    print("Engineer Wiki Web, DOCX Parser, and Code Intel engine installed.")
    print("Python environment:", sys.executable)
    print("Web project:", APP_ROOT)
    print("DOCX Parser source:", PARSER_ROOT)
    if (CODE_INTEL_ROOT / "pyproject.toml").is_file():
        print("Code Intel source:", CODE_INTEL_ROOT)
    if args.skills_target is not None:
        print("Wiki Skills installed to:", args.skills_target.expanduser().resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
