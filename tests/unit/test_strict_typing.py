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


def _annotation_contains_object(expr: ast.expr) -> bool:
    for node in ast.walk(expr):
        if isinstance(node, ast.Name) and node.id == "object":
            return True
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "object"
            and isinstance(node.value, ast.Name)
            and node.value.id == "builtins"
        ):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                parsed = ast.parse(node.value, mode="eval")
            except SyntaxError:
                continue
            if _annotation_contains_object(parsed.body):
                return True
    return False


def _is_dunder_eq_other(func: ast.FunctionDef | ast.AsyncFunctionDef, arg: ast.arg) -> bool:
    if func.name not in ("__eq__", "__ne__") or arg.arg != "other":
        return False
    ann = arg.annotation
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return False
    return isinstance(ann, ast.Name) and ann.id == "object"


def _check_type_params(
    type_params: list[ast.type_param],
    rel: Path,
    violations: list[str],
) -> None:
    for tp in type_params:
        if isinstance(tp, ast.TypeVar) and tp.bound is not None:
            if _annotation_contains_object(tp.bound):
                violations.append(f"{rel}:{tp.lineno}: `object` in type parameter bound is forbidden")
        default_val = getattr(tp, "default_value", None)
        if isinstance(default_val, ast.expr) and _annotation_contains_object(default_val):
            violations.append(f"{rel}:{tp.lineno}: `object` in type parameter default is forbidden")


def _find_object_annotations(path: Path, source: str) -> list[str]:
    tree = ast.parse(source, filename=str(path))
    rel = path.relative_to(REPO_ROOT)
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            all_args = [
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *([node.args.vararg] if node.args.vararg else []),
                *([node.args.kwarg] if node.args.kwarg else []),
            ]
            for arg in all_args:
                if arg.annotation is None or _is_dunder_eq_other(node, arg):
                    continue
                if _annotation_contains_object(arg.annotation):
                    violations.append(
                        f"{rel}:{arg.lineno}: `object` annotation on parameter `{arg.arg}` is forbidden"
                    )
            if node.returns is not None and _annotation_contains_object(node.returns):
                violations.append(
                    f"{rel}:{node.lineno}: `object` return annotation on `{node.name}` is forbidden"
                )
            _check_type_params(node.type_params, rel, violations)
        elif isinstance(node, ast.AnnAssign):
            if _annotation_contains_object(node.annotation):
                violations.append(f"{rel}:{node.lineno}: `object` variable annotation is forbidden")
        elif isinstance(node, ast.TypeAlias):
            if _annotation_contains_object(node.value):
                violations.append(f"{rel}:{node.lineno}: `object` in type alias is forbidden")
            _check_type_params(node.type_params, rel, violations)
        elif isinstance(node, ast.ClassDef):
            _check_type_params(node.type_params, rel, violations)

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


def test_no_object_annotations_in_first_party_code() -> None:
    violations: list[str] = []
    for path in _iter_first_party_files():
        source = path.read_text(encoding="utf-8")
        violations.extend(_find_object_annotations(path, source))
    assert not violations, "Disallowed `object` type annotations found:\n" + "\n".join(violations)
