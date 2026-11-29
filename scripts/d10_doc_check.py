"""Check D10 documentation links and accidental secret patterns."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    ROOT / "README.md",
    ROOT / "AGENTS.md",
    *sorted((ROOT / "docs").glob("d10-*.md")),
]
SECRET = re.compile(
    r"sk-[A-Za-z0-9]|api[_-]?key\s*[:=]\s*[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{20,}"
)


def main() -> int:
    errors: list[str] = []
    for path in FILES:
        text = path.read_text(encoding="utf-8-sig")
        if SECRET.search(text):
            errors.append(f"secret-like pattern: {path.relative_to(ROOT)}")
        for match in re.finditer(r"\[[^]]+\]\(([^)]+)\)", text):
            raw = match.group(1).split("#", 1)[0]
            if not raw or "://" in raw or raw.startswith("mailto:"):
                continue
            target = (path.parent / raw).resolve()
            if not target.exists():
                errors.append(f"broken link: {path.relative_to(ROOT)} -> {raw}")
    print(f"checked_files={len(FILES)}")
    print(f"errors={len(errors)}")
    for error in errors:
        print(error)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
