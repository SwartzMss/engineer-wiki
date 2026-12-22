"""Allow running via `python -m engineer_wiki_code_intel`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
