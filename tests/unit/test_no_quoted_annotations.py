import ast
from collections.abc import Iterator
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECKED_TREES = ("src/sonoplay", "tests")
RULE = 'CLAUDE.md "## Rules" > "Write annotations as code"'
UNEVALUATED_FORMS = frozenset({"Literal"})


def _quoted(node: ast.expr) -> Iterator[ast.Constant]:
    match node:
        case ast.Constant(value=str()):
            yield node
        case ast.Subscript(value=ast.Name(id=name) | ast.Attribute(attr=name)) if name in UNEVALUATED_FORMS:
            return
        case ast.Subscript(
            value=ast.Name(id="Annotated") | ast.Attribute(attr="Annotated"), slice=ast.Tuple(elts=[first, *_])
        ):
            yield from _quoted(first)
        case ast.Subscript(slice=inner):
            yield from _quoted(inner)
        case ast.Tuple(elts=elements) | ast.List(elts=elements):
            for element in elements:
                yield from _quoted(element)
        case ast.BinOp(left=left, right=right):
            yield from _quoted(left)
            yield from _quoted(right)


def _annotations(tree: ast.AST) -> Iterator[ast.expr]:
    for node in ast.walk(tree):
        match node:
            case (
                ast.FunctionDef(args=arguments, returns=returns) | ast.AsyncFunctionDef(args=arguments, returns=returns)
            ):
                parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
                parameters += [p for p in (arguments.vararg, arguments.kwarg) if p is not None]
                yield from (p.annotation for p in parameters if p.annotation is not None)
                if returns is not None:
                    yield returns
            case ast.AnnAssign(annotation=annotation):
                yield annotation
            case ast.TypeAlias(value=value):
                yield value


def find_quoted_annotations() -> list[str]:
    found: list[str] = []
    for tree_root in CHECKED_TREES:
        for path in sorted((REPOSITORY_ROOT / tree_root).rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            relative = path.relative_to(REPOSITORY_ROOT)
            found += [f"{relative}:{q.lineno} {q.value!r}" for a in _annotations(tree) for q in _quoted(a)]
    return found


def test_annotations_are_written_as_code() -> None:
    quoted = find_quoted_annotations()

    assert not quoted, (
        f"Quoted annotations, see {RULE}: use Self for the enclosing class, "
        f"or `from __future__ import annotations` for a forward or cyclic reference:\n" + "\n".join(quoted)
    )


def test_the_detector_sees_every_annotation_position() -> None:
    tree = ast.parse(
        'def f(a: "A", *b: "B", c: list["C"] | None, **d: "D") -> "E": ...\n'
        'x: Annotated["F", "metadata"] = 1\n'
        'type G = dict[str, "H"]\n'
        'y: Literal["not a type"] = "not a type"\n'
    )

    assert sorted(q.value for a in _annotations(tree) for q in _quoted(a)) == ["A", "B", "C", "D", "E", "F", "H"]
