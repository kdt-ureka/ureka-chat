import ast
from pathlib import Path


def test_app_functions_have_explicit_types():
    missing = []
    for path in Path("app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            for arg in args:
                if arg.arg not in {"self", "cls"} and arg.annotation is None:
                    missing.append(f"{path}:{node.name}:{arg.arg}")
            if node.returns is None:
                missing.append(f"{path}:{node.name}:return")
    assert not missing, "DOC-TYPES " + str(missing)
