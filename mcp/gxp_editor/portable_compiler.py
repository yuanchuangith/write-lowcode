"""Load a source-free, integrity-checked ActionDesign compiler distribution."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .hashing import canonical_json, sha256_json


MANIFEST_NAME = "compiler-package.json"
SCHEMA_VERSION = 1
_HEX = re.compile(r"[0-9a-f]{64}\Z")


class PortableCompilerError(RuntimeError):
    pass


@dataclass(frozen=True)
class PortableCompilerPackage:
    root: Path
    manifest: dict[str, Any]
    manifest_sha256: str

    @property
    def package_id(self) -> str:
        return self.manifest["package_id"]

    @property
    def bridge_path(self) -> Path:
        return self.root / "bridge.js"

    @property
    def references_path(self) -> Path:
        return self.root / "references"

    @property
    def contracts(self) -> dict[str, Any]:
        return self.manifest["contracts"]

    @property
    def source_provenance(self) -> dict[str, Any]:
        frontend = self.manifest["frontend"]
        return {
            "ready": True,
            "binding_scope": "portable_compiler_pack_v1",
            "package_id": self.package_id,
            "package_path": str(self.root),
            "compiler_runtime_root": str(self.root),
            "frontend_commit": frontend["commit"],
            "frontend_version": frontend["version"],
            "source_manifest_sha256": frontend["source_manifest_sha256"],
        }


def _safe_path(root: Path, relative: str) -> Path:
    root = Path(root).resolve()
    parts = PurePosixPath(relative)
    if (not relative or "\\" in relative or parts.is_absolute() or ":" in relative
            or any(part in {"", ".", ".."} for part in relative.split("/"))):
        raise PortableCompilerError("Compiler package contains an unsafe artifact path")
    candidate = root.joinpath(*parts.parts)
    if candidate.is_symlink():
        raise PortableCompilerError("Compiler package artifacts cannot be symbolic links")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise PortableCompilerError("Compiler package artifact escapes its package directory")
    return resolved


def _validate_manifest(value: Any) -> dict[str, Any]:
    expected = {"schema_version", "package_id", "frontend", "backend", "target_framework", "contracts", "artifacts"}
    if type(value) is not dict or set(value) != expected:
        raise PortableCompilerError("Compiler package manifest has an unsupported shape")
    if value.get("schema_version") != SCHEMA_VERSION:
        raise PortableCompilerError("Compiler package schema version is unsupported")
    if not _HEX.fullmatch(str(value.get("package_id") or "")):
        raise PortableCompilerError("Compiler package identity is invalid")
    if type(value.get("frontend")) is not dict or type(value.get("backend")) is not dict:
        raise PortableCompilerError("Compiler package source identities are missing")
    frontend = value["frontend"]
    if (not isinstance(frontend.get("commit"), str) or not re.fullmatch(r"[0-9a-f]{40,64}", frontend["commit"])
            or not isinstance(frontend.get("version"), str) or not frontend["version"]
            or not _HEX.fullmatch(str(frontend.get("rule_source_sha256") or ""))
            or not _HEX.fullmatch(str(frontend.get("source_manifest_sha256") or ""))):
        raise PortableCompilerError("Compiler package frontend identity is invalid")
    backend = value["backend"]
    if (not isinstance(backend.get("commit"), str) or not re.fullmatch(r"[0-9a-f]{40,64}", backend["commit"])
            or backend.get("source_mode") not in {"development_build", "deployment_snapshot"}
            or not _HEX.fullmatch(str(backend.get("evidence_sha256") or ""))):
        raise PortableCompilerError("Compiler package backend evidence identity is invalid")
    if not isinstance(value.get("target_framework"), str) or not value["target_framework"]:
        raise PortableCompilerError("Compiler package target framework is missing")
    if type(value.get("contracts")) is not dict or type(value.get("artifacts")) is not dict:
        raise PortableCompilerError("Compiler package contracts or artifacts are missing")
    artifacts = value["artifacts"]
    if not {"bridge.js", "package.json"} <= set(artifacts):
        raise PortableCompilerError("Compiler package is missing its bridge or Node package manifest")
    for relative, metadata in artifacts.items():
        if not isinstance(relative, str) or type(metadata) is not dict or set(metadata) != {"size", "sha256"}:
            raise PortableCompilerError("Compiler package artifact record is invalid")
        if type(metadata["size"]) is not int or metadata["size"] < 0 or not _HEX.fullmatch(str(metadata["sha256"])):
            raise PortableCompilerError("Compiler package artifact record is invalid")
        _safe_path(Path("."), relative)
    unsigned = {key: item for key, item in value.items() if key != "package_id"}
    if sha256_json(unsigned) != value["package_id"]:
        raise PortableCompilerError("Compiler package identity does not match its manifest")
    return value


def load_portable_compiler(path: str | Path, *, verify_artifacts: bool = True,
                           include_references: bool = True) -> PortableCompilerPackage:
    root = Path(path).expanduser().resolve()
    manifest_path = root / MANIFEST_NAME
    try:
        raw = manifest_path.read_bytes()
        value = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PortableCompilerError(f"Cannot read portable compiler package at {root}: {exc}") from exc
    manifest = _validate_manifest(value)
    if verify_artifacts:
        expected_paths = set(manifest["artifacts"])
        actual_paths = {
            item.relative_to(root).as_posix()
            for item in root.rglob("*") if item.is_file() and item != manifest_path
        }
        if not include_references:
            expected_paths = {item for item in expected_paths if not item.startswith("references/")}
            actual_paths = {item for item in actual_paths if not item.startswith("references/")}
        if actual_paths != expected_paths:
            raise PortableCompilerError("Compiler package files differ from its artifact inventory")
        for relative, metadata in manifest["artifacts"].items():
            artifact = _safe_path(root, relative)
            if not include_references and relative.startswith("references/"):
                continue
            try:
                stat = artifact.stat()
                if not artifact.is_file() or stat.st_size != metadata["size"]:
                    raise PortableCompilerError(f"Compiler package artifact size changed: {relative}")
                digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
            except OSError as exc:
                raise PortableCompilerError(f"Cannot read compiler package artifact {relative}: {exc}") from exc
            if digest != metadata["sha256"]:
                raise PortableCompilerError(f"Compiler package artifact changed: {relative}")
    manifest_sha256 = hashlib.sha256(canonical_json(manifest).encode("utf-8")).hexdigest()
    return PortableCompilerPackage(root, manifest, manifest_sha256)
