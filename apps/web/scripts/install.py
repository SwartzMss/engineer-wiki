#!/usr/bin/env python3
"""Install the Monorepo's shared DOCX Parser and Engineer Wiki Web together."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


APP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
PARSER_ROOT = REPO_ROOT / "packages" / "wiki-document"
CODE_INTEL_ROOT = REPO_ROOT / "packages" / "wiki-code-intel"


def run_pip(*arguments: str) -> None:
    subprocess.run([sys.executable, "-m", "pip", *arguments], check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Install the shared local DOCX Parser and Engineer Wiki Web into "
            "the current Python environment."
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
    args = parser.parse_args(argv)

    if not (PARSER_ROOT / "pyproject.toml").is_file():
        parser.error(f"找不到 Monorepo DOCX Parser：{PARSER_ROOT}")

    if args.parser_wheelhouse is not None:
        wheelhouse = args.parser_wheelhouse.expanduser().resolve()
        if not wheelhouse.is_dir() or not any(wheelhouse.glob("*.whl")):
            parser.error(f"Parser Wheelhouse 不存在或没有 Wheel：{wheelhouse}")
        run_pip(
            "install",
            "--no-index",
            "--find-links",
            str(wheelhouse),
            "engineer-wiki-document",
        )
    else:
        run_pip("install", "--editable", str(PARSER_ROOT))

    if (CODE_INTEL_ROOT / "pyproject.toml").is_file():
        run_pip("install", "--no-deps", "--editable", str(CODE_INTEL_ROOT))

    web_requirement = str(APP_ROOT) + ("[dev]" if args.dev else "")
    run_pip("install", "--editable", web_requirement)

    print("Engineer Wiki Web and shared DOCX Parser installed.")
    print("Python environment:", sys.executable)
    print("Web project:", APP_ROOT)
    print("DOCX Parser source:", PARSER_ROOT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
