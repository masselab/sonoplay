"""AST and token-based enforcement of strict typing rules across first-party code."""

import ast
import io
from pathlib import Path
import re
import tokenize

REPO_ROOT = Path(__file__).resolve().parents[2]

FIRST_PARTY_DIRS = ("dlna", "plex", "settings", "src", "utils")
FIRST_PARTY_FILES = ("main.py", "logging_config.py", "version.py")
TYPING_MODULES = frozenset({"typing", "typing_extensions"})
IGNORE_COMMENT_RE = re.compile(r"#\s*(?:type|pyrefly):\s*ignore\b")


def _iter_first_party_files() -> list[Path]:
    files: list[Path] = []
    for rel_dir in FIRST_PARTY_DIRS:
        base = REPO_ROOT / rel_dir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts or any(p.endswith(".egg-info") for p in path.parts):
                continue
            files.append(path)
    for rel_file in FIRST_PARTY_FILES:
        path = REPO_ROOT / rel_file
        if path.is_file():
            files.append(path)
    return files


def _find_typing_symbol_usages(path: Path, source: str, symbol: str) -> list[str]:
    tree = ast.parse(source, filename=str(path))
    rel = path.relative_to(REPO_ROOT)
    violations: list[str] = []
    typing_aliases: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in TYPING_MODULES:
            for alias in node.names:
                if alias.name == symbol:
                    violations.append(f"{rel}:{node.lineno}: `from {node.module} import {symbol}` is forbidden")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in TYPING_MODULES:
                    typing_aliases.add(alias.asname or alias.name)

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == symbol
            and isinstance(node.value, ast.Name)
            and node.value.id in (typing_aliases | TYPING_MODULES)
        ):
            violations.append(f"{rel}:{node.lineno}: `{node.value.id}.{symbol}` is forbidden")

    return violations


def _find_ignore_comments(path: Path, source: str) -> list[str]:
    rel = path.relative_to(REPO_ROOT)
    violations: list[str] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT and IGNORE_COMMENT_RE.search(tok.string):
            violations.append(f"{rel}:{tok.start[0]}: `{tok.string.strip()}` is forbidden")
    return violations


def test_first_party_files_found() -> None:
    files = _iter_first_party_files()
    assert len(files) >= 10, f"Expected at least 10 first-party files, found {len(files)}"


def test_no_any_in_first_party_code() -> None:
    violations: list[str] = []
    for path in _iter_first_party_files():
        source = path.read_text(encoding="utf-8")
        violations.extend(_find_typing_symbol_usages(path, source, "Any"))
    assert not violations, "Disallowed `Any` usage found:\n" + "\n".join(violations)


def test_no_cast_in_first_party_code() -> None:
    violations: list[str] = []
    for path in _iter_first_party_files():
        source = path.read_text(encoding="utf-8")
        violations.extend(_find_typing_symbol_usages(path, source, "cast"))
    assert not violations, "Disallowed `cast` usage found:\n" + "\n".join(violations)


def test_no_type_ignore_comments_in_first_party_code() -> None:
    violations: list[str] = []
    for path in _iter_first_party_files():
        source = path.read_text(encoding="utf-8")
        violations.extend(_find_ignore_comments(path, source))
    assert not violations, "Disallowed ignore comments found:\n" + "\n".join(violations)
