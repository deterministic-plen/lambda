#!/usr/bin/env python3
"""Verify relative Markdown links across the repository.

The checker walks every ``*.md`` file under the repository root (skipping
vendored/cache directories), strips fenced code blocks, and resolves every
relative link/image target against the filesystem.  External URLs (``http:``,
``https:``, ``mailto:``, ...), pure in-page anchors and repository-escaping
targets are reported separately rather than treated as broken.

Exit status is 0 when every relative target exists, 1 otherwise.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent

# Inline links and images; also accepts an optional title and angle brackets.
LINK_RE = re.compile(
    r"!?\[[^\]]*\]\(\s*<?([^)>\s]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)"
)
SKIP_DIRS = {
    ".git",
    ".venv",
    ".pytest_cache",
    "__pycache__",
    "node_modules",
}
EXTERNAL_PREFIXES = (
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "file://",
    "ftp://",
    "data:",
    "javascript:",
    "www.",
)


def iter_markdown_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for md in sorted(root.rglob("*.md")):
        rel = md.relative_to(root)
        if md.is_file() and not any(part in SKIP_DIRS for part in rel.parts):
            files.append(md)
    return files


def strip_fenced_code(text: str) -> list[str]:
    """Blank out fenced code blocks so their contents are not parsed as links."""
    cleaned: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            cleaned.append("")
        elif in_fence:
            cleaned.append("")
        else:
            cleaned.append(line)
    return cleaned


def check_repo(root: Path = ROOT) -> tuple[list[str], dict[str, int]]:
    """Return (errors, stats) for every Markdown file under *root*."""
    errors: list[str] = []
    stats = {
        "files": 0,
        "relative_links": 0,
        "external_links": 0,
        "anchor_links": 0,
        "escaped_links": 0,
    }
    root_resolved = root.resolve()
    for md in iter_markdown_files(root):
        stats["files"] += 1
        rel_md = md.relative_to(root)
        text = md.read_text(encoding="utf-8", errors="replace")
        lines = strip_fenced_code(text)
        for lineno, line in enumerate(lines, 1):
            for match in LINK_RE.finditer(line):
                raw_target = match.group(1).strip()
                if not raw_target:
                    continue
                target_path = raw_target.split("#", 1)[0].strip()
                if not target_path:
                    # Pure in-page anchor (#section) or empty target.
                    stats["anchor_links"] += 1
                    continue
                if target_path.startswith(EXTERNAL_PREFIXES):
                    stats["external_links"] += 1
                    continue
                target_path = unquote(target_path)
                resolved = (md.parent / target_path).resolve()
                try:
                    resolved.relative_to(root_resolved)
                except ValueError:
                    stats["escaped_links"] += 1
                    errors.append(
                        f"{rel_md}:{lineno}: escapes repo root -> {raw_target}"
                    )
                    continue
                stats["relative_links"] += 1
                if not resolved.exists():
                    errors.append(f"{rel_md}:{lineno}: broken link -> {raw_target}")
    return errors, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "root",
        nargs="?",
        default=str(ROOT),
        help="repository root to scan (default: this script's checkout)",
    )
    args = parser.parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 2

    errors, stats = check_repo(root)
    summary = (
        f"{stats['files']} Markdown file(s), "
        f"{stats['relative_links']} relative link(s) checked, "
        f"{stats['external_links']} external link(s) not checked, "
        f"{stats['anchor_links']} in-page anchor(s) not checked"
    )
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        print(f"Found {len(errors)} broken Markdown link(s).", file=sys.stderr)
        print(summary, file=sys.stderr)
        return 1
    print(f"Markdown link check passed (0 broken links): {summary}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
