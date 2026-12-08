"""Build a source-free ActionDesign compiler package for external workstations."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))

from gxp_editor.config import RuntimeReferenceConfig
from gxp_editor.constant_query_evidence import _enum_contract, _read_source as read_csharp_source, _FORMATTER, _BASE
from gxp_editor.hashing import sha256_json
from gxp_editor.portable_compiler import MANIFEST_NAME, load_portable_compiler
from gxp_editor.query_operand_evidence import _FILTER_GENERATOR, _MODEL_ROOT, _ELEMENTS, _read_source, _verified_formatter
from gxp_editor.runtime_validation import RuntimeCsharpValidator


def run(arguments: list[str], *, cwd: Path | None = None, timeout: float = 30) -> str:
    process = subprocess.run(arguments, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", timeout=timeout, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if process.returncode:
        raise ValueError((process.stderr or process.stdout or f"Command failed: {arguments[0]}").strip())
    return process.stdout.strip()


def git_commit(root: Path) -> str:
    top = Path(run(["git", "-C", str(root), "rev-parse", "--show-toplevel"])).resolve()
    if top != root.resolve():
        raise ValueError(f"Pass a Git repository root: {root}")
    commit = run(["git", "-C", str(root), "rev-parse", "HEAD"])
    if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
        raise ValueError(f"Invalid Git commit identity for {root}")
    return commit


def compiler_contracts(frontend: Path, backend: Path, references: Path, package_root: Path) -> tuple[dict, dict]:
    source_config = SimpleNamespace(frontend_repo=str(frontend), backend_repo=str(backend),
        compiler_package="", runtime_references=RuntimeReferenceConfig(
            directory=str(references), source_mode="development_build", target_framework="net6.0"))
    query_formatter = _verified_formatter(source_config)
    filter_source = _read_source(frontend, _FILTER_GENERATOR)
    filter_verified = bool(query_formatter and "params.push(data.ParamInput?.code ?? data.value)" in filter_source
                           and '_service.WhereFormat("${str}",${params.join(' in filter_source)
    elements = {}
    for element in sorted(_ELEMENTS):
        relative = _MODEL_ROOT + element + ".tsx"
        source = _read_source(frontend, relative)
        verified = bool(filter_verified and "${generateCsharpCode(" in source and "from './DbModelWhere'" in source)
        elements[element] = {"verified": verified, "evidence": {
            "file": relative, "text_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest()
        } if verified else {}}
    query_operand = {
        "formatter_verified": bool(query_formatter),
        "filter_generator_verified": filter_verified,
        "formatter_evidence": query_formatter or {},
        "filter_generator_evidence": ({"file": _FILTER_GENERATOR,
            "text_sha256": hashlib.sha256(filter_source.encode("utf-8")).hexdigest()} if filter_verified else {}),
        "elements": elements,
    }

    constant_contract = _enum_contract(source_config)
    formatter = read_csharp_source(backend, _FORMATTER)
    service_base = read_csharp_source(backend, _BASE)
    special_operators = sorted(set(re.findall(r'\bop\s*==\s*"([a-z]+)"', formatter)))
    source_verified = constant_contract is not None
    constant_query = {
        "formatter_verified": source_verified,
        "service_base_verified": source_verified,
        "special_operators": special_operators if source_verified else [],
        "formatter_text_sha256": hashlib.sha256(formatter.encode("utf-8")).hexdigest() if source_verified else "",
        "service_base_text_sha256": hashlib.sha256(service_base.encode("utf-8")).hexdigest() if source_verified else "",
    }
    if query_formatter is None or not filter_verified or not source_verified:
        raise ValueError("Frontend/backend source contracts did not verify; portable build refused")
    return {"query_operand": query_operand, "constant_query": constant_query}, constant_contract[1]


def framework_reference_names(dotnet_command: str, target_framework: str) -> set[str]:
    executable = shutil.which(dotnet_command)
    if not executable:
        raise ValueError(f"The .NET SDK command is unavailable on the build computer: {dotnet_command}")
    dotnet_root = Path(executable).resolve().parent
    framework = target_framework.lower()
    names = set()
    for pack_name in ("Microsoft.NETCore.App.Ref", "Microsoft.AspNetCore.App.Ref"):
        versions = dotnet_root / "packs" / pack_name
        if not versions.is_dir():
            raise ValueError(f"The .NET targeting pack is missing: {versions}")
        candidates = []
        for version in versions.iterdir():
            reference_directory = version / "ref" / framework
            if reference_directory.is_dir():
                parts = tuple(int(part) if part.isdigit() else 0 for part in version.name.split("."))
                candidates.append((parts, reference_directory))
        if not candidates:
            raise ValueError(f"The .NET targeting pack does not provide {target_framework}: {versions}")
        _, reference_directory = max(candidates, key=lambda row: row[0])
        names.update(path.name.casefold() for path in reference_directory.glob("*.dll"))
    return names


def copy_references(source: Path, target: Path, backend: Path, target_framework: str) -> list[Path]:
    framework_names = framework_reference_names("dotnet", target_framework)
    reference_assemblies: dict[str, Path] = {}
    for file in backend.rglob(f"obj/Release/{target_framework}/ref/*.dll"):
        reference_assemblies[file.name.casefold()] = file
    references = sorted((file for file in source.glob("*.dll") if file.is_file()), key=lambda file: file.name.casefold())
    validator = RuntimeCsharpValidator(RuntimeReferenceConfig(
        directory=str(source), source_mode="development_build", target_framework=target_framework))
    validator._references()
    target.mkdir(parents=True, exist_ok=False)
    copied = []
    for file in references:
        if (file.name.casefold() in framework_names or file.name.casefold().startswith("system.private.")
                or file.name.casefold() == "gxp2.web.dll"):
            continue
        reference = reference_assemblies.get(file.name.casefold(), file)
        shutil.copy2(reference, target / file.name)
        copied.append(reference)
    RuntimeCsharpValidator(RuntimeReferenceConfig(
        directory=str(target), source_mode="deployment_snapshot", target_framework=target_framework))._references()
    return copied


def build(args) -> Path:
    frontend, backend, references = (path.expanduser().resolve() for path in
        (args.frontend, args.backend, args.references))
    output = args.output.expanduser().resolve()
    if output.exists():
        raise ValueError(f"Output already exists; choose a new package path: {output}")
    if not frontend.is_dir() or not backend.is_dir() or not references.is_dir():
        raise ValueError("Frontend, backend, and reference DLL directories must exist on the build computer")
    frontend_commit, backend_commit = git_commit(frontend), git_commit(backend)
    try:
        frontend_package = json.loads((frontend / "package.json").read_text(encoding="utf-8"))
        frontend_version = str(frontend_package["version"])
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError(f"Cannot identify frontend package version: {exc}") from exc

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".portable-compiler-", dir=output.parent) as temporary:
        package_root = Path(temporary) / "package"
        package_root.mkdir()
        references_copy = package_root / "references"
        copy_references(references, references_copy, backend, args.target_framework)

        package_runtime = json.dumps({"name": "gxp-actiondesign-compiler-runtime", "version": frontend_version,
            "private": True, "type": "commonjs"}, separators=(",", ":")) + "\n"
        (package_root / "package.json").write_text(package_runtime, encoding="utf-8")
        node_dependency_report = json.loads(run(["node", str(ROOT / "scripts/package_portable_node_modules.cjs"),
            str(frontend), str(package_root)], timeout=90))
        package_runtime = json.dumps({"name": "gxp-actiondesign-compiler-runtime", "version": frontend_version,
            "private": True, "type": "commonjs", "dependencies": node_dependency_report["versions"]},
            separators=(",", ":")) + "\n"
        (package_root / "package.json").write_text(package_runtime, encoding="utf-8")

        bridge_path = package_root / "bridge.js"
        subprocess.run(["node", str(ROOT / "scripts/build_compiler_bridge.cjs"), str(frontend),
            str(package_root), "--single-bundle"], stdin=subprocess.DEVNULL, check=True,
            timeout=150, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        bridge_prefix = "// GXP_COMPILER_SOURCES_V1="
        with bridge_path.open(encoding="utf-8") as stream:
            bridge_header = stream.readline()
        if not bridge_header.startswith(bridge_prefix):
            raise ValueError("Built bridge is missing its frontend source identity")
        embedded_text = bridge_header[len(bridge_prefix):].strip()
        embedded = json.loads(embedded_text)
        (package_root / "source-manifest.json").unlink(missing_ok=True)

        contracts, csharp_evidence = compiler_contracts(frontend, backend, references, package_root)
        contract_output = run(["node", str(ROOT / "scripts/build_portable_contracts.cjs"),
            str(frontend), str(package_root), str(bridge_path)], timeout=60)
        js_contracts = json.loads(contract_output)
        contracts.update(js_contracts)

        target_framework = args.target_framework
        backend_identity = {"commit": backend_commit, "source_mode": args.reference_source_mode,
            "evidence_sha256": sha256_json({"query_operand": contracts["query_operand"],
                                            "constant_query": contracts["constant_query"],
                                            "constant_runtime_reference": csharp_evidence})}
        manifest = {
            "schema_version": 1,
            "package_id": "0" * 64,
            "frontend": {"commit": frontend_commit, "version": frontend_version,
                "rule_source_sha256": embedded["rule_source_sha256"],
                "source_manifest_sha256": hashlib.sha256(embedded_text.encode("utf-8")).hexdigest()},
            "backend": backend_identity,
            "target_framework": target_framework,
            "contracts": contracts,
            "artifacts": {},
        }
        for file in sorted(path for path in package_root.rglob("*") if path.is_file()):
            relative = file.relative_to(package_root).as_posix()
            content = file.read_bytes()
            manifest["artifacts"][relative] = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        unsigned = {key: item for key, item in manifest.items() if key != "package_id"}
        manifest["package_id"] = sha256_json(unsigned)
        (package_root / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        load_portable_compiler(package_root)
        os.replace(package_root, output)
        print(json.dumps({"package_path": str(output), "package_id": manifest["package_id"],
            "frontend_version": frontend_version, "target_framework": target_framework,
            "reference_count": len(list((output / "references").glob("*.dll"))),
            "node_runtime_packages": node_dependency_report["packages"]}, ensure_ascii=False))
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("frontend", type=Path, help="GXP frontend Git root with installed npm dependencies")
    parser.add_argument("backend", type=Path, help="GXP backend Git root (used only to build source evidence)")
    parser.add_argument("--references", type=Path, required=True, help="folder of GXP runtime DLL references")
    parser.add_argument("--reference-source-mode", choices=("development_build", "deployment_snapshot"),
                        default="development_build", help="whether the DLL references come from deployment output")
    parser.add_argument("--target-framework", default="net6.0", help="target framework compiled on external computers")
    parser.add_argument("--output", type=Path, required=True, help="new output package directory")
    args = parser.parse_args()
    try:
        build(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Portable compiler package build failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
