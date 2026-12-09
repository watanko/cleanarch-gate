import json
import shutil
import subprocess
import sys
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from cleanarch_gate.adapters.test_policy import TestSource
from cleanarch_gate.infrastructure.project import ConfigError
from cleanarch_gate.infrastructure.test_runner import prepare_tests

RUFF_VERSION = "0.17.6"
TY_VERSION = "1.3.0"
SEMGREP_VERSION = "1.188.0"
RUFF_RULES = "E4,E7,E9,F,B,I,SIM,UP"


def verify_source(
    sources: dict[Path, bytes], source_root: Path, tests: list[TestSource] | None = None
) -> int:
    ruff = _locked_tool("ruff", RUFF_VERSION)
    ty = _locked_tool("ty", TY_VERSION)
    uv = shutil.which("uv")
    if uv is None:
        raise ConfigError("Install uv to run the Semgrep check.")

    with TemporaryDirectory(prefix="cleanarch-verify-") as directory:
        root = Path(directory)
        prepare_tests(root, sources, tests or [])
        targets = ["src", "tests"] if tests else ["src"]
        roots = '["src", "."]' if tests else '["src"]'

        (root / "ty.toml").write_text(
            f'[environment]\nroot = {roots}\npython-version = "3.11"\n',
            encoding="utf-8",
        )
        bundled = files("cleanarch_gate.infrastructure").joinpath("semgrep.yml")
        (root / "semgrep.yml").write_bytes(bundled.read_bytes())
        if source_root != Path("src"):
            print(
                f"Verification paths use src/ for {source_root.as_posix()}/.",
                flush=True,
            )

        ruff_flags = [
            "--isolated",
            "--no-respect-gitignore",
            "--exclude",
            "",
            "--target-version",
            "py311",
            "--no-cache",
        ]
        commands = [
            [ruff, "format", "--check", *ruff_flags, *targets],
            [ruff, "check", *ruff_flags, "--select", RUFF_RULES, *targets],
            [
                ty,
                "check",
                "--config-file",
                "ty.toml",
                "--python",
                sys.executable,
                "--no-respect-ignore-files",
                "--include-scripts",
                "--error-on-warning",
                *targets,
            ],
        ]
        statuses = [_run_tool(command, root) for command in commands]
        statuses.append(
            _semgrep(uv, root, {str(Path("src") / path) for path in sources})
        )
        return max(statuses)


def _locked_tool(name: str, version: str) -> str:
    tool = shutil.which(name, path=str(Path(sys.executable).parent))
    if tool is None:
        raise ConfigError(
            f"Install {name}=={version} in the project environment with uv."
        )
    actual = subprocess.run(
        [tool, "--version"], text=True, capture_output=True, check=False
    )
    if actual.returncode or actual.stdout.strip().split()[:2] != [name, version]:
        raise ConfigError(
            f"Verification requires {name}=={version}. Run it in the uv project environment."
        )
    return tool


def _run_tool(command: list[str], root: Path) -> int:
    name = Path(command[0]).stem
    print(f"Checking {name} {command[1]} on the verified source snapshot.", flush=True)
    result = subprocess.run(command, cwd=root, check=False)
    if result.returncode not in {0, 1}:
        raise ConfigError(f"{name} failed to run (exit code {result.returncode}).")
    return result.returncode


def _semgrep(uv: str, root: Path, expected: set[str]) -> int:
    result = subprocess.run(
        [
            uv,
            "tool",
            "run",
            "--no-config",
            "--python",
            "3.12",
            "--from",
            f"semgrep=={SEMGREP_VERSION}",
            "semgrep",
            "scan",
            "--config",
            "semgrep.yml",
            "--strict",
            "--error",
            "--disable-nosem",
            "--no-git-ignore",
            # Even a fresh directory uses Semgrep's built-in default ignore file.
            "--x-ignore-semgrepignore-files",
            "--max-target-bytes",
            "0",
            "--metrics",
            "off",
            "--disable-version-check",
            "--json",
            "src",
        ],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode not in {0, 1}:
        raise ConfigError(
            f"Semgrep failed to run (exit code {result.returncode}): {result.stderr.strip()}"
        )
    try:
        report = json.loads(result.stdout)
        scanned = {str(Path(name)) for name in report["paths"]["scanned"]}
        findings = report["results"]
        errors = report["errors"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ConfigError("Semgrep returned an unreadable scan report.") from exc
    missing = expected - scanned
    if missing or errors:
        detail = ", ".join(sorted(missing)) if missing else repr(errors)
        raise ConfigError(f"Semgrep did not fully scan the verified source: {detail}")
    for item in findings:
        print(
            f"{item['path']}:{item['start']['line']}:{item['start']['col']}: "
            f"{item['check_id']} {item['extra']['message']}"
        )
    print(f"Semgrep checked {len(scanned)} Python files ({len(findings)} findings).")
    return result.returncode
