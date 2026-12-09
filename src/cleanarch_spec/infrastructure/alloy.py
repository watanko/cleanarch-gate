import hashlib
import json
import os
import shutil
import subprocess
from importlib.resources import as_file, files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from xml.etree import ElementTree

from cleanarch_spec.infrastructure.project import ConfigError

ALLOY_SHA256 = "6037cbeee0e8423c1c468447ed10f5fcf2f2743a2ffc39cb1c81f2905c0fdb9d"


class RelationSource(NamedTuple):
    name: str
    text: str


def relation_sources(project: Path) -> list[RelationSource]:
    directory = project / "formal"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ConfigError("Use a regular formal/ directory for Alloy specifications.")
    if not directory.exists():
        return []
    sources = []
    for file in sorted(directory.glob("*.als")):
        if (
            file.is_symlink()
            or not file.is_file()
            or not file.stem.isascii()
            or not file.stem.isidentifier()
        ):
            raise ConfigError(
                "Use regular formal/<identifier>.als files for relational proofs."
            )
        try:
            source = file.read_bytes().decode("utf-8")
        except UnicodeError as exc:
            raise ConfigError(f"Use UTF-8 for formal/{file.name}.") from exc
        if len(source) > 100_000:
            raise ConfigError(
                f"Reduce the size of formal/{file.name} to at most 100,000 characters."
            )
        sources.append(RelationSource(file.name, source))
    return sources


def verify_relations(
    sources: list[RelationSource],
    emit: Path | None,
    witnesses: dict[str, dict[str, object]] | None = None,
) -> int:
    if not sources:
        return 0
    java_home = os.environ.get("JAVA_HOME")
    default = str(Path(java_home) / "bin" / "java") if java_home else "java"
    java = shutil.which(os.environ.get("CLEANARCH_JAVA", default))
    if java is None:
        raise ConfigError(
            "Install Java 11+ or set CLEANARCH_JAVA to verify Alloy models."
        )
    bundle = files("cleanarch_spec.infrastructure").joinpath("alloy.jar")
    failed = False
    if emit is not None:
        emit.mkdir()
    with (
        as_file(bundle) as jar,
        TemporaryDirectory(prefix="cleanarch-alloy-") as directory,
    ):
        if hashlib.sha256(jar.read_bytes()).hexdigest() != ALLOY_SHA256:
            raise ConfigError("Bundled Alloy archive failed its checksum.")
        root = Path(directory)
        for name, source in sources:
            (root / name).write_text(source, encoding="utf-8")
        for index, source in enumerate(sources, 1):
            result_dir = root / f"receipt-{index}"
            selected = witnesses.get(source.name) if witnesses is not None else None
            failed |= _verify_relation(
                java, jar, root, source, result_dir, emit, selected
            )
    return int(failed)


def _verify_relation(
    java: str,
    jar: Path,
    root: Path,
    source: RelationSource,
    result_dir: Path,
    emit: Path | None,
    witnesses: dict[str, object] | None,
) -> bool:
    try:
        result = subprocess.run(
            [
                java,
                "-Xmx512m",
                "-jar",
                str(jar),
                "exec",
                "-q",
                "-c",
                "*",
                "-s",
                "sat4j",
                "-t",
                "xml" if witnesses is not None else "json",
                "-o",
                result_dir.name,
                source.name,
            ],
            cwd=root,
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConfigError(f"Alloy timed out in formal/{source.name}.") from exc
    receipt = result_dir / "receipt.json"
    if result.returncode or not receipt.is_file():
        raise ConfigError(
            f"Alloy failed in formal/{source.name} (exit {result.returncode}).\n"
            f"{result.stdout.strip()}\n{result.stderr.strip()}"
        )
    try:
        commands = json.loads(receipt.read_text(encoding="utf-8"))["commands"]
        if not isinstance(commands, dict):
            raise TypeError("Expected command receipts.")
        failed = _inspect_commands(source.name, commands)
        if witnesses is not None and not failed:
            for name, command in commands.items():
                if command["type"] == "run" and name in witnesses:
                    witnesses[name] = _xml_instance(
                        result_dir / f"{name}-solution-0.xml"
                    )
    except ConfigError:
        raise
    except (KeyError, ValueError, TypeError, OSError, ElementTree.ParseError) as exc:
        raise ConfigError(
            f"Alloy returned an invalid command receipt for {source.name}."
        ) from exc
    if emit is not None:
        copy = emit / Path(source.name).stem
        shutil.copytree(result_dir, copy)
        (copy / source.name).write_bytes(source.text.encode("utf-8"))
        (copy / "source.sha256").write_text(
            hashlib.sha256(source.text.encode("utf-8")).hexdigest() + "\n",
            encoding="ascii",
        )
    if not failed:
        print(
            f"Alloy verified formal/{source.name} ({len(commands)} bounded commands)."
        )
    return failed


def _xml_instance(file: Path) -> dict[str, object]:
    instance = ElementTree.fromstring(file.read_bytes()).find("instance")
    if instance is None:
        raise ValueError("Expected an Alloy instance.")
    signatures = {
        element.attrib["ID"]: element.attrib["label"].removeprefix("this/")
        for element in instance.findall("sig")
    }

    def tuples(element: ElementTree.Element) -> list[list[str]]:
        return [
            [atom.attrib["label"] for atom in row.findall("atom")]
            for row in element.findall("tuple")
        ]

    return {
        "signatures": {
            signatures[element.attrib["ID"]]: [
                atom.attrib["label"] for atom in element.findall("atom")
            ]
            for element in instance.findall("sig")
            if element.get("builtin") != "yes"
        },
        "fields": {
            f"{signatures[element.attrib['parentID']]}.{element.attrib['label']}": tuples(
                element
            )
            for element in instance.findall("field")
        },
        "skolems": {
            element.attrib["label"]: {
                "arity": len(element.findall("types/type")),
                "data": tuples(element),
            }
            for element in instance.findall("skolem")
        },
    }


def _inspect_commands(file: str, commands: dict) -> bool:
    kinds = {command["type"] for command in commands.values()}
    if kinds != {"run", "check"}:
        raise ConfigError(
            f"Declare at least one witness run and one assertion check in formal/{file}."
        )
    witness_scopes = {
        _scope(command)
        for command in commands.values()
        if command["type"] == "run" and command.get("solution")
    }
    failed = False
    for name, command in commands.items():
        key = _scope(command)
        solved = command.get("solution", [])
        if command["type"] == "run" and not solved:
            print(
                f"formal/{file}: CA162 witness {name} has no instance in the declared scope."
            )
            failed = True
        if command["type"] == "check":
            if key not in witness_scopes:
                print(
                    f"formal/{file}: CA162 check {name} needs a satisfiable run in the same scope."
                )
                failed = True
            if solved:
                model = solved[0]["instances"][0]
                print(
                    f"formal/{file}: CA162 counterexample for {name}: {json.dumps(model, ensure_ascii=False)}"
                )
                failed = True
    return failed


def _scope(command: dict) -> tuple[object, ...]:
    overall = command["overall"]
    if type(overall) is not int or not 1 <= overall <= 12:
        raise ConfigError(
            "Give every Alloy command an explicit overall scope from 1 to 12."
        )
    return (
        overall,
        command["bitwidth"],
        command["maxseq"],
        command["minprefix"],
        command["maxprefix"],
        tuple(sorted(command.get("scopes", []))),
    )
