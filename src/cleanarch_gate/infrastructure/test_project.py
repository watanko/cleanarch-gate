import ast
import os
from pathlib import Path

from cleanarch_gate.adapters.test_policy import SUITES, TestSource
from cleanarch_gate.domain.model import Diagnostic, Location
from cleanarch_gate.domain.policy import LAYERS


def test_inventory(root: Path) -> tuple[list[TestSource], list[Diagnostic]]:
    directory = root / "tests"
    diagnostics: list[Diagnostic] = []
    result = []

    def report(path: Path, message: str) -> None:
        diagnostics.append(
            Diagnostic(Location(path.relative_to(root).as_posix()), "CA170", message)
        )

    if directory.is_symlink() or not directory.is_dir():
        report(
            directory,
            "Create a regular tests directory for the layered testing profile.",
        )
        return result, diagnostics

    def on_error(error: OSError) -> None:
        report(directory, f"Test inventory failed: {error}")

    test_roles = set()
    for base, folders, files in os.walk(directory, onerror=on_error):
        parent = Path(base)
        parts = parent.relative_to(directory).parts
        if "__init__.py" not in files:
            report(parent, "Create an inert __init__.py in each test package.")
        for folder in sorted(folders[:]):
            path = parent / folder
            if path.is_symlink():
                report(path, "Use regular directories in the test tree.")
            elif folder == "__pycache__":
                folders.remove(folder)
                continue
            elif (not parts and folder not in SUITES) or not (
                folder.isascii()
                and folder.isidentifier()
                and not folder.startswith("_")
            ):
                report(
                    path,
                    "Classify test packages under tests/<layer> or tests/contracts.",
                )
            else:
                continue
            folders.remove(folder)

        for filename in sorted(files):
            path = parent / filename
            if path.is_symlink() or not path.is_file():
                report(path, "Use regular files in the test tree.")
                continue
            if path.suffix != ".py":
                if path.suffix in {".pyi", ".pyc", ".so", ".pyd"}:
                    report(path, "Use Python source for test modules.")
                continue
            if filename == "__init__.py":
                try:
                    tree = ast.parse(path.read_bytes())
                except (OSError, SyntaxError, ValueError) as exc:
                    report(path, str(exc))
                    continue
                if any(
                    not isinstance(node, ast.Pass)
                    and not (
                        isinstance(node, ast.Expr)
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    )
                    for node in tree.body
                ):
                    report(path, "Test package initializers must be inert.")
                continue
            if (
                not parts
                or not (path.stem.isascii() and path.stem.isidentifier())
                or filename
                in {
                    "conftest.py",
                    "sitecustomize.py",
                    "usercustomize.py",
                }
            ):
                report(
                    path,
                    "Place test modules and helpers inside a classified test package.",
                )
                continue
            try:
                content = path.read_bytes()
            except OSError as exc:
                report(path, str(exc))
                continue
            if filename.startswith("test_"):
                if parts[0] in {"contracts", "verification"}:
                    report(
                        path,
                        "Keep runtime fixtures separate from concrete layer test modules.",
                    )
                else:
                    test_roles.add(parts[0])
            relative = path.relative_to(root)
            result.append(
                TestSource(
                    parts[0],
                    ".".join(relative.with_suffix("").parts),
                    relative,
                    content,
                )
            )
    for role in LAYERS:
        if role not in test_roles:
            report(directory / role, f"Add a test_*.py module for {role}.")
    return sorted(result, key=lambda item: item.path), diagnostics
