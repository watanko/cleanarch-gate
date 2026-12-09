import ast
from pathlib import Path


def transaction_mutations(
    snapshot: dict[Path, bytes],
    implementation: str,
) -> tuple[Path, dict[str, bytes]]:
    module, _, method = implementation.rpartition(".")
    module, _, owner = module.rpartition(".")
    path = Path(*module.split(".")).with_suffix(".py")
    content = snapshot[path]
    tree = ast.parse(content)
    definition = next(
        function
        for item in tree.body
        if isinstance(item, ast.ClassDef) and item.name == owner
        for function in item.body
        if isinstance(function, ast.FunctionDef) and function.name == method
    )
    lines = content.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    variants: dict[str, bytes] = {}
    for node in ast.walk(definition):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            continue
        if node.func.attr == "commit" and not (node.args or node.keywords):
            _add_split(variants, definition, content, offsets, node.func.value.id)
        if (
            node.func.attr == "execute"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            query = node.args[0]
            if (
                isinstance(query.value, str)
                and query.value.upper().startswith("SELECT ")
                and " WHERE " in query.value.upper()
                and "?" in query.value
            ):
                weakened = query.value + " AND 0"
                start = offsets[query.lineno - 1] + query.col_offset
                end = offsets[(query.end_lineno or query.lineno) - 1] + (
                    query.end_col_offset or query.col_offset
                )
                _register(
                    variants,
                    "disable-idempotency-lookup",
                    content[:start] + repr(weakened).encode() + content[end:],
                )
    if len(variants) != 2:
        raise ValueError(
            "Use an explicit between_writes checkpoint, connection commit and parameterized idempotency SELECT in the atomic implementation."
        )
    return path, variants


def _add_split(
    variants: dict[str, bytes],
    definition: ast.FunctionDef,
    content: bytes,
    offsets: list[int],
    connection: str,
) -> None:
    for statement in ast.walk(definition):
        if not isinstance(statement, ast.Expr) or not isinstance(
            statement.value, ast.Call
        ):
            continue
        if not any(
            isinstance(arg, ast.Constant) and arg.value == "between_writes"
            for arg in statement.value.args
        ):
            continue
        start = offsets[statement.lineno - 1]
        line = content[start : start + statement.col_offset]
        if not line.isspace():
            raise ValueError("Declare the atomic checkpoint on its own line.")
        split = (
            content[:start]
            + line
            + f"{connection}.commit()\n".encode()
            + content[start:]
        )
        _register(variants, "split-transaction", split)


def _register(variants: dict[str, bytes], operator: str, source: bytes) -> None:
    if operator in variants and variants[operator] != source:
        raise ValueError(f"Resolve {operator} to one mutation site.")
    variants[operator] = source
