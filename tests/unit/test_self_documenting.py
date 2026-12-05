import ast
import io
from pathlib import Path
import re
import tokenize
import tomllib

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKED_DIRS = ("dlna", "plex", "settings", "src", "utils", "tests")
CHECKED_ROOT_FILES = ("main.py", "version.py")
LICENSE_MARKER = re.compile(r"SPDX-License-Identifier|Copyright|This file is part of|Original project")
DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _checked_files() -> list[Path]:
    files = [
        path
        for directory in CHECKED_DIRS
        for path in sorted((REPO_ROOT / directory).rglob("*.py"))
        if "__pycache__" not in path.parts and not any(part.endswith(".egg-info") for part in path.parts)
    ]
    return files + [REPO_ROOT / name for name in CHECKED_ROOT_FILES]


def _license_header_lines(tokens: list[tokenize.TokenInfo]) -> set[int]:
    leading_comment_lines: set[int] = set()
    mentions_license = False
    for token in tokens:
        if token.type == tokenize.COMMENT:
            leading_comment_lines.add(token.start[0])
            mentions_license = mentions_license or bool(LICENSE_MARKER.search(token.string))
        elif token.type not in (tokenize.NL, tokenize.ENCODING):
            break
    return leading_comment_lines if mentions_license else set()


def _comments_outside_license_header(path: Path, source: str) -> list[str]:
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    license_lines = _license_header_lines(tokens)
    return [
        f"{path.relative_to(REPO_ROOT)}:{token.start[0]}: {token.string.strip()}"
        for token in tokens
        if token.type == tokenize.COMMENT and token.start[0] not in license_lines
    ]


def _docstrings(path: Path, source: str) -> list[str]:
    return [
        f"{path.relative_to(REPO_ROOT)}:{node.body[0].lineno}: docstring"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, DOCSTRING_OWNERS)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    ]


def test_code_has_no_comments_besides_license_headers() -> None:
    violations = [v for path in _checked_files() for v in _comments_outside_license_header(path, path.read_text())]
    assert not violations, "\n".join(violations)


def test_code_has_no_docstrings() -> None:
    violations = [v for path in _checked_files() for v in _docstrings(path, path.read_text())]
    assert not violations, "\n".join(violations)


def test_ruff_config_has_no_per_file_ignores() -> None:
    lint_config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["tool"]["ruff"]["lint"]
    assert "per-file-ignores" not in lint_config



def _assigned_names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Assign):
        return [target.id for target in node.targets if isinstance(target, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def test_modules_import_from_defining_modules_without_all_reexports() -> None:
    violations = [
        f"{path.relative_to(REPO_ROOT)}:{node.lineno}: __all__"
        for path in _checked_files()
        for node in ast.walk(ast.parse(path.read_text()))
        if "__all__" in _assigned_names(node)
    ]
    assert not violations, "\n".join(violations)


def test_imports_sit_at_module_level() -> None:
    violations = [
        f"{path.relative_to(REPO_ROOT)}:{node.lineno}: import inside {function.name}()"
        for path in _checked_files()
        for function in ast.walk(ast.parse(path.read_text()))
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(function)
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    assert not violations, "\n".join(violations)
