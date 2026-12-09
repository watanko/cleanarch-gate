import keyword
import os
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cleanarch_spec.domain.model import Diagnostic, Location
from cleanarch_spec.domain.policy import LAYERS, Layer, Policy


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Project:
    root: Path
    source_root: Path
    policy: Policy
    requires_models: bool
    layered_tests: bool
    test_external: dict[str, frozenset[tuple[str, str]]]


@dataclass(frozen=True, slots=True)
class SourceFile:
    path: Path
    module: str
    is_package: bool


def load_project(root: Path) -> Project:
    root = root.resolve()
    config_path = root / "pyproject.toml"
    try:
        with config_path.open("rb") as file:
            config = tomllib.load(file).get("tool", {}).get("cleanarch")
    except (OSError, ValueError, AttributeError) as exc:
        raise ConfigError(f"{config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ConfigError(f"{config_path}: add a [tool.cleanarch] table.")

    if "infrastructure" in config:
        raise ConfigError(
            "Remove [tool.cleanarch.infrastructure] tables. External dependencies are authorized by layer."
        )
    extra = config.keys() - {
        "package",
        "source-root",
        "allow-external",
        "profile",
        "require-models",
        "test-profile",
        "test-allow-external",
    }
    if extra:
        raise ConfigError(f"Unknown [tool.cleanarch] keys: {', '.join(sorted(extra))}")
    package = config.get("package")
    if not isinstance(package, str) or not valid_package_name(package):
        raise ConfigError(
            "Set package to a Python identifier distinct from standard library names."
        )

    source_root = config.get("source-root", "src")
    if not isinstance(source_root, str):
        raise ConfigError("source-root must be a project-relative directory.")
    relative = Path(source_root)
    if relative.anchor or not relative.parts or ".." in relative.parts:
        raise ConfigError(
            "source-root must name a dedicated directory inside the project."
        )
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ConfigError(f"Use a regular directory for source-root: {current}")

    allow = config.get("allow-external", {})
    if not isinstance(allow, dict) or allow.keys() - {Layer.DOMAIN, Layer.APPLICATION}:
        raise ConfigError("allow-external accepts domain and application arrays.")
    profile = config.get("profile", "imports")
    if profile not in ("imports", "strict"):
        raise ConfigError("profile must be 'strict' or 'imports'.")
    if profile == "strict" and package == "cleanarch_spec":
        raise ConfigError(
            "Use an application package name distinct from the CleanArch Spec runtime."
        )
    if profile == "strict" and allow:
        raise ConfigError("The strict profile uses a fixed core import allowlist.")
    requires_models = config.get("require-models", False)
    if not isinstance(requires_models, bool) or (
        requires_models and profile != "strict"
    ):
        raise ConfigError(
            "require-models is a boolean available with profile = 'strict'."
        )
    test_profile = config.get("test-profile")
    if "test-profile" in config and (
        test_profile != "layered" or profile != "strict" or package == "tests"
    ):
        raise ConfigError(
            "Set test-profile = 'layered' with profile = 'strict' and an application package distinct from tests."
        )
    policy = Policy(
        package,
        _external_names(allow, Layer.DOMAIN, package),
        _external_names(allow, Layer.APPLICATION, package),
        strict=profile == "strict",
    )
    test_external = _test_external(config.get("test-allow-external", {}), package)
    if test_external and test_profile != "layered":
        raise ConfigError("test-allow-external requires test-profile = 'layered'.")
    return Project(
        root, current, policy, requires_models, test_profile == "layered", test_external
    )


def _test_external(
    value: object,
    package: str,
) -> dict[str, frozenset[tuple[str, str]]]:
    if not isinstance(value, dict) or value.keys() - {
        Layer.ADAPTERS,
        Layer.INFRASTRUCTURE,
        Layer.BOOTSTRAP,
    }:
        raise ConfigError("test-allow-external accepts only outer test layer arrays.")
    result = {}
    for layer, entries in value.items():
        if not isinstance(entries, list):
            raise ConfigError(
                f"test-allow-external.{layer} needs an array of module:Symbol names."
            )
        names = set()
        for entry in entries:
            module, _, symbol = (
                entry.partition(":") if isinstance(entry, str) else ("", "", "")
            )
            parts = module.split(".")
            if (
                parts[0] in {package, "tests", "cleanarch_spec"}
                or parts[0] in sys.stdlib_module_names
                or not all(
                    _identifier(part) and not part.startswith("_")
                    for part in (*parts, symbol)
                )
            ):
                raise ConfigError(
                    f"Use an exact public third-party module:Symbol: {entry!r}."
                )
            names.add((module, symbol))
        result[layer] = frozenset(names)
    return result


def valid_package_name(value: str) -> bool:
    return _identifier(value) and value not in sys.stdlib_module_names


def _identifier(value: str) -> bool:
    return value.isascii() and value.isidentifier() and not keyword.iskeyword(value)


def _external_names(
    allow: dict[str, object], layer: Layer, package: str
) -> frozenset[str]:
    names = allow.get(layer, [])
    if not isinstance(names, list) or any(
        not isinstance(name, str) or not _identifier(name) or name == package
        for name in names
    ):
        raise ConfigError(
            f"allow-external.{layer} must contain top-level import names."
        )
    return frozenset(names)


def inventory(project: Project) -> tuple[list[SourceFile], list[Diagnostic]]:
    sources = []
    diagnostics = []
    module_paths: dict[str, Path] = {}

    def report(path: Path, message: str) -> None:
        diagnostics.append(
            Diagnostic(
                Location(path.relative_to(project.root).as_posix()), "CA001", message
            )
        )

    if not project.source_root.is_dir():
        report(project.source_root, "Create the configured source directory.")
        return sources, diagnostics

    package_dir = project.source_root / project.policy.package
    for directory in [package_dir, *(package_dir / layer for layer in LAYERS)]:
        if not (directory / "__init__.py").is_file():
            report(directory, "Create an __init__.py for this required package.")

    def on_walk_error(exc: OSError) -> None:
        diagnostics.append(
            Diagnostic(
                Location(project.source_root.relative_to(project.root).as_posix()),
                "CA001",
                f"Source inventory failed: {exc}",
            )
        )

    for directory, folders, files in os.walk(
        project.source_root, onerror=on_walk_error
    ):
        parent = Path(directory)
        folders.sort()
        for folder in folders[:]:
            if folder == "__pycache__" and not project.policy.strict:
                folders.remove(folder)
            elif (parent / folder).is_symlink():
                report(parent / folder, "Use a regular directory in the source tree.")
                folders.remove(folder)

        for filename in sorted(files):
            path = parent / filename
            if path.suffix in {".so", ".pyd", ".pyc"}:
                if path.suffix == ".pyc" and parent.name == "__pycache__":
                    continue
                report(
                    path,
                    "Build artifacts and native modules belong outside the checked source tree.",
                )
                continue
            if path.suffix not in {".py", ".pyi"}:
                continue
            if path.is_symlink() or not path.is_file():
                report(path, "Use a regular Python source file.")
                continue

            file = _source_file(project, path, report)
            if file is None:
                continue
            stem = path.with_suffix("")
            other = module_paths.setdefault(file.module, stem)
            if other != stem:
                report(
                    path,
                    f"Module {file.module!r} has both a module file and a package directory.",
                )
            sources.append(file)

    return sources, diagnostics


def _source_file(
    project: Project, path: Path, report: Callable[[Path, str], None]
) -> SourceFile | None:
    parts = path.relative_to(project.source_root).with_suffix("").parts
    is_package = parts[-1] == "__init__"
    names = parts[:-1] if is_package else parts
    if (
        not names
        or names[0] != project.policy.package
        or (len(names) == 1 and not is_package)
        or (len(names) > 1 and project.policy.layer_of(".".join(names)) is None)
        or (len(names) == 2 and not is_package)
        or (project.policy.strict and "__pycache__" in names)
        or any(not _identifier(name) for name in names)
    ):
        report(
            path,
            "Place this file in one of the five packages declared by Clean Architecture.",
        )
        return None

    for parent in path.parents:
        if parent == project.source_root:
            break
        if not (parent / "__init__.py").is_file():
            report(
                path,
                f"Create an __init__.py in {parent.relative_to(project.root).as_posix()}.",
            )
            return None
    return SourceFile(path, ".".join(names), is_package)
