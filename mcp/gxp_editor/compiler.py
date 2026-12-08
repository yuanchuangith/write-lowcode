from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import shutil
import sys
import threading
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Any

from .config import CompilerSource, DEFAULT_COMPILER_BRIDGE, EditorConfig, LEGACY_COMPILER_BRIDGE, managed_compiler_path
from .hashing import compiler_binding_payload, sha256_json, sha256_text
from .planning_limits import MAX_OPERATION_BYTES
from .portable_compiler import PortableCompilerError, PortableCompilerPackage, load_portable_compiler
from .reference_repair import scan_references
from .telemetry import stage
from .runtime_package import MANIFEST_NAME, RuntimeResourceError, assert_runtime_resources

_REGISTRY_CACHE = OrderedDict()
_CONTRACT_CACHE = OrderedDict()
_CACHE_LOCK = threading.RLock()
_COMPILER_BUILD_LOCK = threading.Lock()
_CACHE_LIMIT = 8


def _cached(cache, key):
    with _CACHE_LOCK:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return deepcopy(value)


def _remember(cache, key, value):
    with _CACHE_LOCK:
        cache[key] = deepcopy(value)
        cache.move_to_end(key)
        while len(cache) > _CACHE_LIMIT:
            cache.popitem(last=False)


class CompilerError(RuntimeError):
    def __init__(self, message: str, *, details: Any = None):
        super().__init__(message)
        self.details = self._bounded_details(details)

    @staticmethod
    def _bounded_details(details: Any, _depth: int = 0) -> dict[str, Any]:
        if not isinstance(details, dict):
            return {}
        index = details.get("operation_index")
        result = {"operation_index": index if type(index) is int and index >= 0 else None}
        for field in ("group_key", "node_key", "path"):
            value = details.get(field)
            result[field] = value[:256] if isinstance(value, str) else None
        reason = details.get("reason_code")
        result["reason_code"] = reason if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,64}", reason) else "operation_rejected"
        phase = details.get("phase")
        if isinstance(phase, str) and re.fullmatch(r"[a-z_]{1,64}", phase):
            result["phase"] = phase
        for field in ("issues", "pending_checks"):
            if _depth == 0 and isinstance(details.get(field), list):
                rows = []
                for item in details[field][:20]:
                    if not isinstance(item, dict):
                        continue
                    row = CompilerError._bounded_details(item, _depth=1)
                    for name in ("message", "refresh_scope", "next_step", "expected_shape", "context_ref"):
                        value = item.get(name)
                        try:
                            if value is not None and len(json.dumps(value, ensure_ascii=False, allow_nan=False)) <= 2048:
                                row[name] = deepcopy(value)
                        except (TypeError, ValueError, RecursionError):
                            pass
                    rows.append(row)
                result[field] = rows
                result[field + "_truncated"] = len(details[field]) > len(rows) or bool(details.get(field + "_truncated"))
        for name in ("issue_count", "operation_count", "line", "column"):
            if type(details.get(name)) is int:
                result[name] = details[name]
        if "issues" in result:
            result["next_step"] = "Correct the reported operations and resubmit the complete batch against the same baseline and review expectations."
        for name in ("expected_shape", "context_ref", "refresh_scope", "next_step", "diff_paths", "mapping_status", "identifier"):
            value = details.get(name)
            try:
                if value is not None and len(json.dumps(value, ensure_ascii=False, allow_nan=False)) <= 4096:
                    result[name] = deepcopy(value)
            except (TypeError, ValueError, RecursionError):
                pass
        for name in ("issues_truncated", "diff_paths_truncated"):
            if type(details.get(name)) is bool:
                result[name] = result.get(name, False) or details[name]
        return result


class CompilerBridge:
    _VOLATILE_DEFAULT_ROW_ID_ELEMENTS = {
        "SetComponentStatus",
        "SetUploadButtonStatus",
    }

    def __init__(self, config: EditorConfig | CompilerSource):
        self.config = config
        self._path = config.compiler_path.absolute()
        self._registry: dict[str, Any] | None = None
        self._node_identity_value = None
        self._node_binary_sha256 = None
        self._provenance = None
        self._registry_key_value = None
        self._verified_call = None
        self._binding_call_active = False
        self._compiled_result = None
        self._compiled_result_sha256 = None
        self._portable_package: PortableCompilerPackage | None = None

    @property
    def frontend_repo(self) -> Path:
        return Path(self.config.frontend_repo).expanduser().resolve()

    @property
    def runtime_root(self) -> Path:
        return self.config.compiler_runtime_root

    @property
    def portable(self) -> bool:
        return bool(getattr(self.config, "compiler_package", ""))

    def _load_portable_package(self) -> PortableCompilerPackage:
        if not self.portable:
            raise CompilerError("A portable compiler package is not configured")
        try:
            package = load_portable_compiler(self.config.compiler_package, include_references=False)
        except PortableCompilerError as exc:
            raise CompilerError(str(exc)) from exc
        self._portable_package = package
        return package

    @property
    def path(self) -> Path:
        return self._path

    def _bridge_identity(self) -> str:
        if self.portable:
            return "portable/" + self._load_portable_package().package_id + "/bridge.js"
        resolved = self.path.resolve()
        try:
            return resolved.relative_to(self.frontend_repo).as_posix()
        except ValueError as exc:
            if resolved == managed_compiler_path(self.frontend_repo) == self.path:
                return resolved.as_posix()
            raise CompilerError("ActionDesign compiler bridge must be inside the configured frontend repository or the Write compiler cache") from exc

    def _rebuild_instruction(self) -> str:
        if self.portable:
            return "Install a valid portable compiler package and reconfigure compiler_package"
        source = str(self.frontend_repo)
        if (self.path == managed_compiler_path(source) or
                Path(self.config.compiler_bridge).as_posix() in {DEFAULT_COMPILER_BRIDGE, LEGACY_COMPILER_BRIDGE}):
            return f'Run python scripts/gxp_compiler.py --frontend "{source}" build before starting a new session'
        return f'Run node scripts/build_compiler_bridge.cjs "{source}" "{self.path.parent}" before starting a new session'

    def _git(self, *arguments: str, binary: bool = False) -> str | bytes:
        process = subprocess.run(
            ["git", "-C", str(self.frontend_repo), *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=not binary,
            encoding=None if binary else "utf-8",
            timeout=20,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if process.returncode != 0:
            error = process.stderr if isinstance(process.stderr, str) else process.stderr.decode("utf-8", "replace")
            raise CompilerError(f"Cannot inspect configured frontend Git repository: {error.strip()}")
        return process.stdout

    def source_provenance(self) -> dict[str, Any]:
        if self.portable:
            package = self._load_portable_package()
            return package.source_provenance
        if not self.frontend_repo.is_dir():
            raise CompilerError(f"Configured frontend repository was not found: {self.frontend_repo}")
        # These three identities come from one Git invocation. Keep porcelain
        # status and binary diff unchanged: their exact bytes bind the workspace.
        identity = str(self._git("rev-parse", "--show-toplevel", "HEAD", "--abbrev-ref", "HEAD")).splitlines()
        if len(identity) != 3 or any(not value.strip() for value in identity):
            raise CompilerError("Configured frontend repository returned an invalid Git identity")
        root_text, commit, branch = (value.strip() for value in identity)
        root = Path(root_text).resolve()
        if root != self.frontend_repo:
            raise CompilerError(
                f"Configured frontend repository must be its Git root: configured={self.frontend_repo}, root={root}"
            )
        bridge_identity = self._bridge_identity()
        if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise CompilerError("Configured frontend repository returned an invalid commit id")
        branch = "DETACHED" if branch == "HEAD" else branch
        return {
            "ready": True,
            "frontend_repo": str(root),
            "commit": commit,
            "branch": branch,
            "bridge_path": bridge_identity,
            "binding_scope": "compiler_inputs_v1",
        }

    def _call(self, payload: dict[str, Any], *, timeout_seconds: int = 60) -> dict[str, Any]:
        self._verified_call = None
        with stage("compiler.source_verification"):
            source_key = self._source_key()
            source_hash = source_key[4]
        with stage("compiler." + str(payload.get("command", "unknown"))):
            node = self._node_identity()[0]
            self._verify_node_binary(node)
            process = subprocess.run(
            [node, str(Path(__file__).with_name("compiler_runner.cjs")), str(self.path)],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            encoding="utf-8",
            capture_output=True,
            cwd=self.runtime_root,
            timeout=timeout_seconds,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._verify_node_binary(node)
        # Reject changes during the isolated command as well as before launch.
        with stage("compiler.source_verification_final"):
            if self._source_key() != source_key:
                raise CompilerError("Compiler source or adapter binding changed during generation")
        if process.returncode != 0:
            try:
                failure = json.loads(process.stdout)
            except json.JSONDecodeError:
                failure = None
            if isinstance(failure, dict) and failure.get("error"):
                from .operation_preflight import enrich_diagnostics
                raise CompilerError(str(failure["error"]), details=enrich_diagnostics(payload.get("design"), failure.get("details")))
            raise CompilerError((process.stderr or process.stdout or "compiler failed").strip())
        try:
            result = json.loads(process.stdout)
        except json.JSONDecodeError as exc:
            raise CompilerError(f"Compiler returned invalid JSON: {exc}") from exc
        if not result.get("ok"):
            from .operation_preflight import enrich_diagnostics
            raise CompilerError(str(result.get("error") or "compiler rejected request"), details=enrich_diagnostics(payload.get("design"), result.get("details")))
        evidence = result.get("validation", result)
        if source_hash and "rule_source_sha256" in evidence and evidence["rule_source_sha256"] != source_hash:
            raise CompilerError("Compiler rule hash does not match its embedded source manifest; rebuild the bridge")
        # This receipt is private, belongs to this exact subprocess response and
        # is consumed once by the immediately following binding step. It is not
        # candidate validation evidence or a reusable successful-result cache.
        if self._binding_call_active:
            self._verified_call = (result, source_key)
        return result

    def _consume_call_source_key(self, result):
        receipt, self._verified_call = self._verified_call, None
        return receipt[1] if receipt is not None and receipt[0] is result else None

    def _call_and_bind(self, payload, **kwargs):
        # The receipt never crosses this synchronous call/bind boundary. Direct
        # _call consumers and delayed/mock binding paths do their normal checks.
        self._verified_call = None
        self._binding_call_active = True
        try:
            result = self._call(payload, **kwargs)
            return self._bind_registry_hash(result)
        finally:
            self._binding_call_active = False
            self._verified_call = None

    def _auto_rebuild_allowed(self) -> bool:
        selected = getattr(self.config, "compiler_bridge", DEFAULT_COMPILER_BRIDGE)
        return selected in {"managed", DEFAULT_COMPILER_BRIDGE, LEGACY_COMPILER_BRIDGE}

    def _rebuild_managed_bridge(self) -> None:
        script = Path(__file__).resolve().parents[2] / "scripts" / "gxp_compiler.py"
        if not script.is_file():
            raise CompilerError(f"Compiler rebuild script is missing: {script}")
        try:
            process = subprocess.run(
                [sys.executable, str(script), "--frontend", str(self.frontend_repo), "build"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=150,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise CompilerError(f"Automatic compiler rebuild failed: {exc}") from exc
        if process.returncode:
            detail = (process.stderr or process.stdout or "").strip()
            if len(detail) > 1200:
                detail = detail[-1200:]
            raise CompilerError("Automatic compiler rebuild failed" + (f": {detail}" if detail else ""))
        self._path = managed_compiler_path(self.frontend_repo).absolute()

    def _verify_native_sources(self) -> str:
        """Verify exact compiler inputs, rebuilding the managed bridge once on drift."""
        if self.portable:
            package = self._load_portable_package()
            prefix = "// GXP_COMPILER_SOURCES_V1="
            try:
                with package.bridge_path.open(encoding="utf-8") as stream:
                    header = stream.readline()
                if not header.startswith(prefix):
                    raise ValueError("compiler source manifest is missing")
                manifest_text = header[len(prefix):].strip()
                embedded = json.loads(manifest_text)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                raise CompilerError(f"Portable compiler source manifest is invalid: {exc}") from exc
            frontend = package.manifest["frontend"]
            if (embedded.get("schema_version") != 1
                    or embedded.get("rule_source_sha256") != frontend["rule_source_sha256"]
                    or hashlib.sha256(manifest_text.encode("utf-8")).hexdigest() != frontend["source_manifest_sha256"]
                    or embedded.get("write_bridge_sha256") != self._native_bridge_implementation_sha256()):
                raise CompilerError("Portable compiler package does not match its source and adapter contracts")
            return frontend["rule_source_sha256"]
        initial_error = None
        try:
            return self._verify_native_sources_once()
        except CompilerError as exc:
            if not self._auto_rebuild_allowed():
                raise
            initial_error = exc
        with _COMPILER_BUILD_LOCK:
            # Another request may have rebuilt while this one waited. Default and
            # managed configurations always resolve to the managed cache.
            self._path = managed_compiler_path(self.frontend_repo).absolute()
            try:
                return self._verify_native_sources_once()
            except CompilerError as drift_error:
                try:
                    self._rebuild_managed_bridge()
                except CompilerError as build_error:
                    raise CompilerError(
                        f"Compiler sources changed and the managed bridge could not be refreshed: {build_error}"
                    ) from initial_error
                try:
                    return self._verify_native_sources_once()
                except CompilerError as verify_error:
                    raise CompilerError(
                        f"Managed bridge was rebuilt but source verification still failed: {verify_error}"
                    ) from drift_error

    def _verify_native_sources_once(self) -> str:
        """Check the bridge manifest against the current frontend compiler inputs."""
        frontend_repo = self.frontend_repo
        rules_root = frontend_repo / "src/core/common/ActionDesign"
        rebuild = self._rebuild_instruction()
        prefix = "// GXP_COMPILER_SOURCES_V1="
        try:
            with self.path.open(encoding="utf-8") as stream:
                header = stream.readline()
            if not header.startswith(prefix):
                raise CompilerError("Legacy compiler bridge has no verified native source manifest. " + rebuild)
            if not rules_root.is_dir():
                raise ValueError("native rule directory is missing")
            manifest = json.loads(header[len(prefix):])
            if manifest.get("write_bridge_sha256") != self._native_bridge_implementation_sha256():
                raise CompilerError("Write compiler implementation changed. " + rebuild)
            entries = manifest["files"]
            if manifest.get("schema_version") != 1 or not isinstance(entries, list) or not entries:
                raise ValueError("invalid manifest schema")
            seen = set()
            rule_entries = []
            for item in entries:
                relative = item["path"]
                file = (frontend_repo / relative).resolve()
                if file == frontend_repo or not file.is_relative_to(frontend_repo) or relative in seen:
                    raise ValueError("invalid or duplicate source path")
                seen.add(relative)
                if hashlib.sha256(file.read_bytes()).hexdigest() != item["sha256"]:
                    raise CompilerError(f"Compiler native source changed: {relative}. {rebuild}")
                if file.is_relative_to(rules_root) and not file.is_relative_to(rules_root / "compiler"):
                    rule_entries.append(item)
            current_rules = {file.relative_to(frontend_repo).as_posix()
                             for file in rules_root.rglob("*") if file.is_file()
                             and re.search(r"\.[cm]?[jt]sx?$", file.name)
                             and not file.is_relative_to(rules_root / "compiler")}
            if current_rules != {item["path"] for item in rule_entries}:
                raise CompilerError("Compiler native rule file set changed. " + rebuild)
            actual = hashlib.sha256(json.dumps(rule_entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
            if actual != manifest["rule_source_sha256"]:
                raise ValueError("rule source hash mismatch")
            return actual
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise CompilerError(f"Invalid compiler native source manifest: {exc}. {rebuild}") from exc

    @classmethod
    def _stable_registry_hash(cls, registry: dict[str, Any]) -> str:
        elements = deepcopy(registry.get("elements") or [])
        for element in elements:
            if (
                not isinstance(element, dict)
                or element.get("key") not in cls._VOLATILE_DEFAULT_ROW_ID_ELEMENTS
            ):
                continue
            for parameter in element.get("input_params") or []:
                if not isinstance(parameter, dict):
                    continue
                for row in parameter.get("defaultValue") or []:
                    if isinstance(row, dict):
                        row.pop("id", None)
        return sha256_json(
            {
                "rule_source_sha256": registry.get("rule_source_sha256"),
                "elements": elements,
                "query_filter_contract": registry.get("query_filter_contract"),
                "native_parameter_contract": registry.get("native_parameter_contract"),
                "save_hook_contract": registry.get("save_hook_contract"),
            }
        )

    @staticmethod
    def _native_bridge_implementation_sha256():
        root = Path(__file__).resolve().parents[2]
        native = Path(__file__).with_name("native_compiler")
        paths = [path for path in native.rglob("*") if path.is_file()
                 and re.search(r"\.[cm]?[jt]sx?$", path.name)]
        paths.append(root / "scripts" / "build_compiler_bridge.cjs")
        entries = [{"path": path.relative_to(root).as_posix(),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                   for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix())]
        return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest()

    def _node_identity(self):
        if self._node_identity_value is None:
            executable = shutil.which("node")
            if not executable:
                raise CompilerError("Node executable was not found")
            executable_hash = hashlib.sha256(Path(executable).read_bytes()).hexdigest()
            result = subprocess.run([executable, "--version"], stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", timeout=10, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode != 0 or not re.fullmatch(r"v\d+\.\d+\.\d+\s*", result.stdout):
                raise CompilerError("Cannot determine Node compiler version")
            if hashlib.sha256(Path(executable).read_bytes()).hexdigest() != executable_hash:
                raise RuntimeResourceError("plugin_runtime_interpreter_changed", "Node changed during identity probing.")
            self._node_identity_value = (str(Path(executable).resolve()), result.stdout.strip())
            self._node_binary_sha256 = executable_hash
        return self._node_identity_value

    def _verify_node_binary(self, executable):
        # Test doubles and custom bridges may provide only a logical Node
        # identity. Actual probes always freeze the executable's exact bytes.
        if self._node_binary_sha256 is None:
            return
        try:
            actual = hashlib.sha256(Path(executable).read_bytes()).hexdigest()
        except OSError as exc:
            raise RuntimeResourceError("plugin_runtime_interpreter_changed",
                "The bound Node executable is no longer available.") from exc
        if actual != self._node_binary_sha256:
            raise RuntimeResourceError("plugin_runtime_interpreter_changed",
                "The bound Node executable changed after compiler initialization.")

    @staticmethod
    def _runtime_preflight():
        root = Path(__file__).resolve().parents[2]
        bound = os.environ.get("GXP_EDITOR_RUNTIME_ROOT")
        if bound and Path(bound).resolve() != root:
            raise RuntimeResourceError("plugin_runtime_resource_changed",
                "Compiler module does not belong to the bound runtime package.")
        names = ["mcp/gxp_editor/" + name for name in
                 ("compiler_runner.cjs", "canvas_operations.cjs", "event_contracts.cjs",
                  "event_contracts.json", "event_contract_evidence.cjs", "event_binding_checks.cjs", "interface_metadata.cjs",
                  "incremental_codegen.cjs", "generation_modes.cjs", "execution_coverage.cjs", "query_filter_checks.cjs", "native_parameter_checks.cjs", "operation_contracts.json",
                  "operation_preflight.py", "edit_context.py", "native_catalog.py", "submit_hook_contract.cjs")]
        names.append("mcp/gxp_editor/native_compiler/")
        names.append("scripts/build_compiler_bridge.cjs")
        if bound or (root / MANIFEST_NAME).is_file():
            assert_runtime_resources(root, names)
        else:
            missing = [name for name in names if not (root / name).exists()]
            if missing:
                raise RuntimeResourceError("plugin_runtime_path_missing", "Compiler runtime files are missing.",
                                           details={"missing_files": missing})

    def _source_key(self):
        self._runtime_preflight()
        package = self._load_portable_package() if self.portable else None
        self._bridge_identity()
        # Refresh the managed bundle before capturing its identity. Verification
        # may replace the bundle and switch a legacy path to the managed cache.
        rule_source_hash = self._verify_native_sources()
        if not self.path.is_file():
            raise CompilerError(f"ActionDesign compiler bridge was not found: {self.path}. {self._rebuild_instruction()}")
        identity = package.package_id if package else str(self.frontend_repo)
        return (identity, str(self.path.resolve()),
                sha256_text(self.path.read_text(encoding="utf-8")), self._adapter_sha256(),
                rule_source_hash)

    def _registry_key(self):
        with stage("compiler.rule_binding"):
            # Node identity may launch a process. Verify source bytes afterwards
            # so a warm registry never spans that external operation unchecked.
            node_identity = self._node_identity()
            return (*self._source_key(), node_identity, "compiler_protocol_v1")

    def describe_registry(self) -> dict[str, Any]:
        if self._registry is not None:
            current_key = self._registry_key()
            if current_key[2] != self._registry_key_value[2] or current_key[4] != self._registry_key_value[4]:
                raise CompilerError("Compiler bridge changed; start a new validated compiler session")
            if current_key[3] != self._registry_key_value[3]:
                raise CompilerError("Compiler adapter changed; start a new validated compiler session")
            if current_key != self._registry_key_value:
                raise CompilerError("Compiler runtime binding changed; start a new validated compiler session")
        if self._registry is None:
            # Refresh provenance for each new request instance, before the final
            # source scan. Commit it only after the registry has been accepted;
            # a failed attempt must not leave evidence for a later retry.
            with stage("compiler.git_provenance"):
                provenance = self.source_provenance()
            key = self._registry_key()
            if provenance.get("binding_scope") == "compiler_inputs_v1":
                provenance["bridge_path"] = self._bridge_identity()
            elif provenance.get("binding_scope") == "portable_compiler_pack_v1":
                provenance["bridge_path"] = self._bridge_identity()
            result = _cached(_REGISTRY_CACHE, key)
            with stage("compiler.registry", cache_hit=result is not None) as tags:
                try:
                    cache_valid = (isinstance(result, dict) and result.get("command") == "describe_registry"
                        and isinstance(result.get("elements"), list) and bool(result["elements"])
                        and all(isinstance(element, dict) and isinstance(element.get("key"), str) and element["key"]
                                for element in result["elements"])
                        and result.get("registry_hash") == self._stable_registry_hash(result)
                        and result.get("bridge_sha256") == key[2] and result.get("adapter_sha256") == key[3])
                except (TypeError, ValueError, AttributeError, KeyError):
                    cache_valid = False
                if result is not None and not cache_valid:
                    result = None
                    tags["cache_hit"] = False
                loaded = result is None
                if result is None:
                    result = self._call({"command": "describe_registry"})
            if not isinstance(result, dict) or result.get("command") != "describe_registry":
                raise CompilerError("Compiler registry response has an invalid command identity")
            if not isinstance(result.get("elements"), list) or not result["elements"]:
                raise CompilerError("Compiler registry did not return any ActionDesign elements")
            for field in ("rule_source_sha256",):
                if not re.fullmatch(r"[0-9a-f]{64}", str(result.get(field) or "").lower()):
                    raise CompilerError(f"Compiler registry field {field} is missing or invalid")
            result["registry_hash"] = self._stable_registry_hash(result)
            result["bridge_sha256"] = key[2]
            result["adapter_sha256"] = key[3]
            result["supported_operations"] = [
                "insert_before", "insert_after", "replace_params", "replace_block",
                "delete_block", "move_block", "create_action_group", "set_event_callback_contract", "rename_group_input_parameter",
                "append_node", "insert_in_block", "bind_component_event", "set_parameter", "set_array_item",
            ]
            # A valid cache hit has done only in-memory work since key's full
            # byte scan. A cold/rebuilt registry crossed a real Node boundary
            # and retains its final key check as well as _call's two scans.
            if (loaded and self._registry_key() != key) or result.get("rule_source_sha256") != key[4]:
                raise CompilerError("Compiler source or runtime binding changed while loading its registry")
            self._verified_call = None
            _remember(_REGISTRY_CACHE, key, result)
            self._registry = result
            self._registry_key_value = key
            self._provenance = provenance
        return self._registry_snapshot()

    def _registry_snapshot(self):
        if self._provenance is None:
            raise CompilerError("Compiler registry has no accepted source provenance")
        self._registry["source_provenance"] = deepcopy(self._provenance)
        self._registry["compiler_binding_sha256"] = sha256_json(self._binding_fields(self._registry))
        return deepcopy(self._registry)

    @staticmethod
    def _adapter_sha256() -> str:
        return sha256_json({name: sha256_text(Path(__file__).with_name(name).read_text(encoding="utf-8"))
                            for name in ("compiler_runner.cjs", "canvas_operations.cjs", "event_contracts.cjs",
                                         "event_contracts.json", "event_contract_evidence.cjs", "event_binding_checks.cjs", "interface_metadata.cjs",
                                         "incremental_codegen.cjs", "generation_modes.cjs", "execution_coverage.cjs", "query_filter_checks.cjs", "native_parameter_checks.cjs",
                                          "operation_contracts.json", "operation_preflight.py", "edit_context.py", "native_catalog.py", "submit_hook_contract.cjs")})

    @staticmethod
    def _binding_fields(registry: dict[str, Any]) -> dict[str, Any]:
        return compiler_binding_payload(registry)

    def compiler_binding(self) -> dict[str, Any]:
        registry = self.describe_registry()
        binding = self._binding_fields(registry)
        binding["compiler_binding_sha256"] = sha256_json(binding)
        return binding

    def verify_binding(self, expected: dict[str, Any]) -> dict[str, Any]:
        """Check compiled input bytes without starting Git, Node or a generator."""
        provenance = expected.get("source_provenance", {})
        if provenance.get("binding_scope") == "portable_compiler_pack_v1":
            if expected.get("compiler_binding_sha256") != sha256_json(compiler_binding_payload(expected)):
                raise CompilerError("Compiler binding hash is invalid")
            package = self._load_portable_package()
            current = package.source_provenance
            current["bridge_path"] = self._bridge_identity()
            if provenance != current or any(expected.get(field) != value for field, value in zip(
                    ("bridge_sha256", "adapter_sha256", "rule_source_sha256"), self._source_key()[2:5])):
                raise CompilerError("Portable compiler package changed after planning")
            return deepcopy(expected)
        if provenance.get("binding_scope") != "compiler_inputs_v1":
            return self.compiler_binding()  # Legacy fingerprints retain their original contract.
        if expected.get("compiler_binding_sha256") != sha256_json(compiler_binding_payload(expected)):
            raise CompilerError("Compiler binding hash is invalid")
        current = self._source_key()
        paths_match = (provenance.get("frontend_repo") == str(self.frontend_repo)
                       and provenance.get("bridge_path") == self._bridge_identity())
        if not paths_match or any(expected.get(field) != value for field, value in zip(
                ("bridge_sha256", "adapter_sha256", "rule_source_sha256"), current[2:5])):
            raise CompilerError("Compiler input source changed after planning")
        return deepcopy(expected)

    def registry_and_binding(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """One verified snapshot for adjacent registry and binding consumers.

        Callers must not retain this as a drift-check shortcut across external
        work. Ordinary compiler_binding() always verifies current contents.
        """
        registry = self.describe_registry()
        binding = self._binding_fields(registry)
        binding["compiler_binding_sha256"] = sha256_json(binding)
        return registry, binding

    def _bind_registry_hash(self, result: dict[str, Any]) -> dict[str, Any]:
        source_key = self._consume_call_source_key(result) if self._binding_call_active else None
        registry = (self._registry_snapshot() if source_key is not None
                    and self._registry is not None and self._provenance is not None
                    and source_key == self._registry_key_value[:5]
                    else self.describe_registry())
        validation = result.get("validation")
        if not isinstance(validation, dict) or validation.get("valid") is not True:
            raise CompilerError("ActionDesign compiler did not confirm a valid canvas")
        for field in ("rule_source_sha256", "frontend_version"):
            if validation.get(field) != registry.get(field):
                raise CompilerError(f"Compiler validation {field} does not match the active registry")
        validation["registry_hash"] = registry["registry_hash"]
        binding = self._binding_fields(registry)
        binding["compiler_binding_sha256"] = sha256_json(binding)
        result["compiler_binding"] = binding
        return result

    @staticmethod
    def _validate_generated_artifacts(
        design: dict[str, Any],
        *,
        js_code: Any,
        csharp_code: Any,
        relation_data: Any,
    ) -> None:
        actions = design.get("actionData")
        variables = design.get("globalVariables")
        if not isinstance(actions, list) or not isinstance(variables, list):
            raise CompilerError("Compiler design must contain actionData and globalVariables arrays")
        if not isinstance(js_code, str) or not isinstance(csharp_code, str):
            raise CompilerError("Compiler must return both js_code and csharp_code string fields")
        if not isinstance(relation_data, dict):
            raise CompilerError("Compiler relation_data must be an object")
        action_types = {str(action.get("actionType") or "") for action in actions if isinstance(action, dict)}
        unknown = sorted(action_type for action_type in action_types if action_type not in {"js", "csharp"})
        if unknown:
            raise CompilerError("Compiler design contains unsupported action types: " + ", ".join(unknown))
        if "js" in action_types and not js_code.strip():
            raise CompilerError("Compiler generated no JavaScript for a canvas containing JS actions")
        if "csharp" in action_types and not csharp_code.strip():
            raise CompilerError("Compiler generated no C# for a canvas containing C# actions")
        if actions and not js_code.strip() and not csharp_code.strip():
            raise CompilerError("Compiler generated no executable code for a non-empty ActionDesign canvas")

    def compile_design(self, design: dict[str, Any]) -> dict[str, Any]:
        result = self._call_and_bind({"command": "compile_design", "design": design})
        if result.get("command") != "compile_design":
            raise CompilerError("Native code regeneration returned an invalid command identity")
        self._validate_generated_artifacts(
            design, js_code=result.get("js_code"), csharp_code=result.get("csharp_code"),
            relation_data=result.get("relation_data"),
        )
        return result

    def _verify_codegen_consistency(self, design: dict[str, Any], artifacts: dict[str, Any]) -> dict[str, Any]:
        """Regenerate with the same native compiler instead of trusting code hashes alone."""
        self._validate_editable_variable_values(design)
        regenerated = self.compile_design(design)
        return self._compare_codegen_artifacts(design, artifacts, regenerated)

    def _compare_codegen_artifacts(self, design, artifacts, regenerated):
        self._validate_generated_artifacts(
            design, js_code=regenerated.get("js_code"), csharp_code=regenerated.get("csharp_code"),
            relation_data=regenerated.get("relation_data"),
        )
        for field in ("js_code", "csharp_code", "relation_data"):
            if regenerated[field] != artifacts.get(field):
                raise CompilerError(
                    f"Generated {field} does not match the candidate canvas; regenerate the plan"
                )
        if "interface_metadata" in artifacts and regenerated.get("interface_metadata") != artifacts["interface_metadata"]:
            raise CompilerError("Saved interface metadata changed during independent code generation")
        if "generation" in artifacts and regenerated.get("generation") != artifacts["generation"]:
            raise CompilerError("Incremental generation evidence changed during independent code generation")
        if "generation_selection" in artifacts and regenerated.get("generation_selection") != artifacts["generation_selection"]:
            raise CompilerError("Generation mode selection changed during independent code generation")
        return regenerated

    def _verify_candidate(self, design, artifacts, *, baseline_design=None, binding_node_keys=None, baseline_artifacts=None,
                          generation_mode="full"):
        """Independently reconstruct complete artifacts from the trusted baseline."""
        self._validate_editable_variable_values(design, baseline_design)
        payload = {"command": "verify_candidate", "design": design, "js_code": artifacts["js_code"]}
        self._require_generation_mode(generation_mode)
        payload["generation_mode"] = generation_mode
        if baseline_design is not None:
            payload["baseline"] = baseline_design
        else:
            payload["binding_node_keys"] = binding_node_keys
        if baseline_artifacts is not None:
            if baseline_design is None:
                raise CompilerError("Incremental verification requires the saved baseline canvas")
            payload["baseline_artifacts"] = baseline_artifacts
        regenerated = self._call_and_bind(payload)
        if regenerated.get("command") != "verify_candidate":
            raise CompilerError("Native code regeneration returned an invalid command identity")
        if not isinstance(regenerated.get("event_binding_validation"), dict):
            raise CompilerError("Event binding validation evidence is missing; regenerate the plan")
        return self._compare_codegen_artifacts(design, artifacts, regenerated)

    def verify_compiled_result(self, result: dict[str, Any], *, baseline_design=None, baseline_artifacts=None,
                               generation_mode=None) -> dict[str, Any]:
        context = result.get("_generation_context") or {}
        if baseline_design is None:
            baseline_design = context.get("baseline_design")
        if baseline_artifacts is None:
            baseline_artifacts = context.get("baseline_artifacts")
        if generation_mode is None:
            generation_mode = context.get("generation_mode", "full")
        design = result.get("design")
        if not isinstance(design, dict):
            raise CompilerError("Compiler did not return a design object")
        for field in ("js_code", "csharp_code", "relation_data"):
            if field not in result:
                raise CompilerError(f"Compiler response is missing {field}")
        self._validate_generated_artifacts(
            design,
            js_code=result["js_code"],
            csharp_code=result["csharp_code"],
            relation_data=result["relation_data"],
        )
        event_validation = result.get("event_binding_validation")
        if not isinstance(event_validation, dict) or not isinstance(event_validation.get("binding_node_keys"), list):
            raise CompilerError("Event binding validation evidence is missing; regenerate the plan")
        if self._compiled_result is result:
            if self._compiled_fingerprint(result) != self._compiled_result_sha256:
                raise CompilerError("Compiler result or generation evidence changed after native generation")
            same_context = (baseline_design == context.get("baseline_design")
                            and baseline_artifacts == context.get("baseline_artifacts")
                            and generation_mode == context.get("generation_mode"))
        else:
            same_context = False
        if same_context:
            # This exact object came from the source-checked native process,
            # including canvas, JS syntax and binding checks. Do not run it twice.
            revalidation = result
        else:
            revalidation = self._verify_candidate(design, result, binding_node_keys=event_validation["binding_node_keys"],
                baseline_design=baseline_design, baseline_artifacts=baseline_artifacts, generation_mode=generation_mode)
        if revalidation["event_binding_validation"] != event_validation:
            raise CompilerError("Event binding validation evidence changed")
        if revalidation.get("validation") != result.get("validation"):
            raise CompilerError("Compiler result validation changed when the candidate canvas was revalidated")
        if revalidation.get("compiler_binding") != result.get("compiler_binding"):
            raise CompilerError("Compiler binding changed while verifying the candidate canvas")
        return {
            "event_binding_validation": event_validation,
            "validation": deepcopy(revalidation["validation"]),
            "compiler_binding": deepcopy(revalidation["compiler_binding"]),
            "code_generation_complete": True,
            "generated_code_consistency_verified": True,
            **({"generation": deepcopy(revalidation["generation"])} if revalidation.get("generation") else {}),
            **({"generation_selection": deepcopy(revalidation["generation_selection"])} if revalidation.get("generation_selection") else {}),
            **({"interface_metadata": deepcopy(revalidation["interface_metadata"])}
               if revalidation.get("interface_metadata", {}).get("interface_count") else {}),
        }

    def verify_candidate_artifact(
        self,
        design: dict[str, Any],
        desired: dict[str, Any],
        *, baseline_design: dict[str, Any] | None = None,
        baseline_artifacts: dict[str, Any] | None = None,
        generation_mode: str = "full",
    ) -> dict[str, Any]:
        for field in ("js_code", "csharp_code", "relation_data"):
            if field not in desired:
                raise CompilerError(f"Candidate artifact is missing {field}")
        self._validate_generated_artifacts(
            design,
            js_code=desired["js_code"],
            csharp_code=desired["csharp_code"],
            relation_data=desired["relation_data"],
        )
        validation = self._verify_candidate(design, desired, baseline_design=baseline_design or design,
                                          baseline_artifacts=baseline_artifacts, generation_mode=generation_mode)
        event_validation = validation["event_binding_validation"]
        return {
            "event_binding_validation": event_validation,
            "validation": deepcopy(validation["validation"]),
            "compiler_binding": deepcopy(validation["compiler_binding"]),
            "code_generation_complete": True,
            "generated_code_consistency_verified": True,
            **({"generation": deepcopy(validation["generation"])} if validation.get("generation") else {}),
            **({"generation_selection": deepcopy(validation["generation_selection"])} if validation.get("generation_selection") else {}),
            **({"interface_metadata": deepcopy(validation["interface_metadata"])}
               if validation.get("interface_metadata", {}).get("interface_count") else {}),
        }

    def verify_event_binding_validation(self, design, js_code, evidence, *, baseline_design=None,
                                        baseline_artifacts=None, generation_mode="full"):
        if not isinstance(evidence, dict) or not isinstance(evidence.get("binding_node_keys"), list):
            raise CompilerError("Event binding validation evidence is missing; regenerate the plan")
        payload = {"command": "validate_event_bindings", "design": design,
                   "js_code": js_code, "binding_node_keys": evidence["binding_node_keys"]}
        if baseline_design is not None:
            payload["baseline"] = baseline_design
            if baseline_artifacts is not None:
                payload["baseline_artifacts"] = baseline_artifacts
        if "generation_selection" in evidence:
            if baseline_design is None:
                raise CompilerError("Generation mode verification requires the trusted baseline design")
            self._require_generation_mode(generation_mode)
            payload.update(command="verify_candidate", baseline=baseline_design,
                           generation_mode=generation_mode)
            if baseline_artifacts is not None:
                payload["baseline_artifacts"] = baseline_artifacts
        result = self._call(payload)
        if payload["command"] == "verify_candidate" and result.get("js_code") != js_code:
            raise CompilerError("Generated JavaScript changed during independent event validation")
        checked = result["event_binding_validation"]
        if checked != evidence:
            raise CompilerError("Event binding validation evidence changed")
        return checked

    def validate_design(self, design: dict[str, Any]) -> dict[str, Any]:
        # This read-only entry inspects the existing draft; it is not a proposed
        # edit. Preserve old field inconsistencies for review instead of asking
        # the caller to silently repair them before a session can begin.
        diagnostics = self._validate_editable_variable_values(design, design)
        result = self._call_and_bind({"command": "validate_design", "design": design})
        result["canvas_diagnostics"] = diagnostics
        return result

    @staticmethod
    def _validate_editable_variable_values(design: dict[str, Any], baseline_design=None) -> list[dict[str, Any]]:
        """ParamInput displays value and recommits it as code on blur.

        Scope this contract to known ParamInput fields, rather than assuming all
        custom objects in arbitrary elements have the same editor behavior.
        """
        fields = {
            "SetVariable": (("inputParams", "variableValue", "变量值"),
                            ("outputParams", "variableName", "保存至变量")),
            "SetVariableValue": (("inputParams", "attributeValue", "属性值"),),
        }
        old_nodes = {(group.get("key"), node.get("key")): node
                     for group in (baseline_design or {}).get("actionData", []) for node in group.get("data", [])}
        diagnostics = []
        for group in design.get("actionData") or []:
            for line, node in enumerate(group.get("data") or [], 1):
                for section, field, title in fields.get(node.get("elementKey"), ()):
                    value = (node.get("paramsValue") or {}).get(section, {}).get(field)
                    if not isinstance(value, dict) or value.get("paramTypes") != "custom":
                        continue
                    if not isinstance(value.get("value"), str) or value.get("value") != value.get("code"):
                        old = old_nodes.get((group.get("key"), node.get("key")))
                        if (group.get("key") and node.get("key") and old is not None
                                and old.get("elementKey") == node.get("elementKey")
                                and (old.get("paramsValue") or {}).get(section, {}).get(field) == value):
                            snapshot = {"group_key": group["key"], "node_key": node["key"],
                                        "element_key": node.get("elementKey"), "path": f"/{section}/{field}", "value": value}
                            diagnostics.append({**snapshot, "reason_code": "preexisting_paraminput_unsynchronized",
                                                "status": "unverified", "blocks_changed_candidate": False,
                                                "baseline_snapshot_sha256": sha256_json(snapshot),
                                                "candidate_snapshot_sha256": sha256_json(snapshot)})
                            continue
                        location = f"{group.get('title') or group.get('key')} → 第 {line} 行 → {node.get('title') or node.get('elementKey')}"
                        raise CompilerError(
                            f"{location}：{title}的显示值 value 与生成表达式 code 不一致，"
                            "打开元件重新保存可能覆盖修改。请通过元件参数同步修改两者；已阻止生成审批。"
                        )
        return diagnostics

    def describe_component_contract(self, component_type: str) -> dict[str, Any]:
        binding = self.compiler_binding()
        # compiler_binding() just measured this exact key. Keep the independent
        # final content scan below, including on cache hits.
        key = (self._registry_key_value, component_type)
        cached = _cached(_CONTRACT_CACHE, key)
        result = None
        try:
            if isinstance(cached, dict) and isinstance(cached.get("payload"), dict):
                if cached.get("sha256") == sha256_json(cached["payload"]):
                    result = cached["payload"]
        except (TypeError, ValueError, RecursionError):
            pass  # A malformed preparation cache must take the cold path.
        with stage("compiler.component_contract", cache_hit=result is not None):
            if result is None:
                result = self._call({"command": "describe_component_contract", "component_type": component_type})
        if result.get("command") != "describe_component_contract" or not isinstance(result.get("component"), dict):
            raise CompilerError("Compiler returned an invalid component contract")
        if self._registry_key() != key[0]:
            raise CompilerError("Compiler binding changed while reading the component contract")
        _remember(_CONTRACT_CACHE, key, {"payload": result, "sha256": sha256_json(result)})
        return {"component": result["component"], "compiler_binding": binding,
                "component_instance_verified": False}

    @staticmethod
    def _require_generation_mode(generation_mode):
        if generation_mode not in ("full", "incremental", "auto"):
            raise CompilerError("generation_mode must be full, incremental, or auto")

    def compile_patch(self, design: dict[str, Any], operations: list[dict[str, Any]], *, baseline_artifacts=None,
                      baseline_design=None, generation_mode="full") -> dict[str, Any]:
        self._require_generation_mode(generation_mode)
        self.preflight_operations(design, operations)
        if not operations:
            raise CompilerError("At least one canvas operation is required")
        if any(not isinstance(operation, dict) for operation in operations):
            raise CompilerError("Every canvas operation must be an object")
        operation_bytes = len(json.dumps(operations, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if operation_bytes > MAX_OPERATION_BYTES:
            raise CompilerError("Canvas operations exceed the 2 MiB planning limit")
        forbidden = {"js_code", "csharp_code", "sql", "key", "depth", "relation_data"}
        for index, operation in enumerate(operations):
            overlap = forbidden.intersection(operation)
            if overlap:
                raise CompilerError("Canvas operations contain forbidden fields: " + ", ".join(sorted(overlap)),
                    details={"operation_index": index, "group_key": operation.get("action_group_key"),
                             "node_key": operation.get("target_node_key") or operation.get("anchor_node_key"),
                             "path": operation.get("path"), "reason_code": "invalid_operation"})
        payload = {"command": "compile_patch", "design": design, "operations": operations,
                   "generation_mode": generation_mode}
        if baseline_design is not None:
            payload["baseline"] = baseline_design
        if baseline_artifacts is not None:
            payload["baseline_artifacts"] = baseline_artifacts
        result = self._call_and_bind(payload)
        result["_generation_context"] = {"baseline_design": deepcopy(baseline_design if baseline_design is not None else design),
            "baseline_artifacts": deepcopy(baseline_artifacts), "generation_mode": generation_mode}
        self._compiled_result = result
        self._compiled_result_sha256 = self._compiled_fingerprint(result)
        return result

    @staticmethod
    def _compiled_fingerprint(result):
        return sha256_json({field: result.get(field) for field in (
            "design", "js_code", "csharp_code", "relation_data", "compiler_binding", "validation",
            "event_binding_validation", "generation", "generation_selection", "interface_metadata", "_generation_context")})

    @staticmethod
    def preflight_operations(design, operations):
        from .operation_preflight import preflight_batch
        with stage("operations.preflight", operation_count=len(operations) if isinstance(operations, list) else 0):
            report = preflight_batch(design, operations)
        if report["issues"]:
            first = report["issues"][0]
            raise CompilerError(first.get("message", "Canvas batch preflight failed"), details={**report, **first})
        return report

    @staticmethod
    def guarded_no_changes(design: dict[str, Any], operations: list[dict[str, Any]]) -> bool:
        """Recognize only fully checked, existing-value set_parameter batches.

        This never validates a candidate or supplies compiler evidence. All other
        operation shapes fall through to the real compiler.
        """
        if not isinstance(operations, list) or not operations or any(
            not isinstance(op, dict) or op.get("operation") != "set_parameter" for op in operations
        ):
            return False
        try:
            if len(json.dumps(operations, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")) > MAX_OPERATION_BYTES:
                return False
        except (TypeError, ValueError, RecursionError):
            return False
        allowed = {"operation", "action_group_key", "target_node_key", "expected_element_key", "path", "expected_old_value", "value"}
        unsafe = {"__proto__", "constructor", "prototype"}

        def same(left, right):
            if type(left) is not type(right):
                return type(left) in (int, float) and type(right) in (int, float) and left == right
            if isinstance(left, dict):
                return left.keys() == right.keys() and all(same(left[key], right[key]) for key in left)
            if isinstance(left, list):
                return len(left) == len(right) and all(same(a, b) for a, b in zip(left, right))
            return left == right

        def safe(value):
            if isinstance(value, dict):
                return all(isinstance(key, str) and key not in unsafe and safe(item) for key, item in value.items())
            if isinstance(value, list):
                return all(safe(item) for item in value)
            if value is None or type(value) in (str, bool, int):
                return True
            return type(value) is float and value not in (float("inf"), float("-inf")) and value == value

        for index, op in enumerate(operations):
            def reject(reason, message):
                raise CompilerError(message, details={"operation_index": index, "group_key": op.get("action_group_key"),
                    "node_key": op.get("target_node_key"), "path": op.get("path"), "reason_code": reason})

            if set(op) != allowed or any(not isinstance(op.get(field), str) or not op[field].strip()
                                        for field in ("action_group_key", "target_node_key", "expected_element_key", "path")):
                reject("invalid_operation", "set_parameter requires its exact identity, path, old value and value fields")
            if op["action_group_key"].startswith("@"):
                return False
            groups = [group for group in design.get("actionData") or [] if isinstance(group, dict) and group.get("key") == op["action_group_key"]]
            if len(groups) != 1:
                reject("ambiguous_target" if groups else "target_not_found", "set_parameter requires an unambiguous group and target node")
            nodes = [node for node in groups[0].get("data") or [] if isinstance(node, dict) and node.get("key") == op["target_node_key"]]
            if len(nodes) != 1:
                reject("ambiguous_target" if nodes else "target_not_found", "set_parameter requires an unambiguous group and target node")
            node = nodes[0]
            if node.get("elementKey") != op["expected_element_key"]:
                reject("element_type_mismatch", "Target element type changed; inspect the current node")
            path = op["path"]
            if not path.startswith("/") or re.search(r"~(?![01])", path):
                reject("invalid_parameter_path", "path must be a valid JSON pointer")
            parts = [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]
            if len(parts) < 2 or parts[0] not in {"inputParams", "outputParams"} or unsafe.intersection(parts):
                reject("invalid_parameter_path", "path must select an existing safe inputParams/outputParams parameter")
            actual = node.get("paramsValue")
            if not isinstance(actual, dict) or any(section in actual and not isinstance(actual[section], dict)
                                                   for section in ("inputParams", "outputParams")):
                reject("invalid_parameter_value", "Target must contain input/output parameter dictionaries")
            for part in parts:
                if isinstance(actual, list):
                    reject("array_index_forbidden", "Array indexes are unsupported; use a unique native row key or submit the complete array parameter")
                if not isinstance(actual, dict) or part not in actual:
                    reject("parameter_path_missing", "Parameter path does not exist")
                actual = actual[part]
            if not safe(op["expected_old_value"]) or not safe(op["value"]):
                reject("invalid_parameter_value", "Parameter values must contain finite safe JSON data")
            if not same(actual, op["expected_old_value"]):
                reject("old_value_mismatch", "Parameter old value changed; inspect the current node")
            if not same(actual, op["value"]):
                # Later operations may depend on this change: leave the batch to native sequential validation.
                return False
            known = {"SetVariable": {("inputParams", "variableValue"), ("outputParams", "variableName")},
                     "SetVariableValue": {("inputParams", "attributeValue")}}
            if tuple(parts[:2]) in known.get(node.get("elementKey"), set()) and len(parts) != 2:
                reject("paraminput_record_required", "Submit the complete ParamInput record so value/code stay synchronized")
            try:
                if tuple(parts[:2]) in known.get(node.get("elementKey"), set()):
                    current_node = {**node, "paramsValue": {parts[0]: {parts[1]: actual}}}
                    CompilerBridge._validate_editable_variable_values({"actionData": [{**groups[0], "data": [current_node]}]})
            except CompilerError as exc:
                reject("paraminput_unsynchronized", str(exc))
        return True

    def compile_reference_repair(self, repaired: dict[str, Any], *, baseline_design=None, baseline_artifacts=None) -> dict[str, Any]:
        """Compile only a completely resolved structured candidate, never the diagnostic projection."""
        design = repaired["design"]
        if scan_references(design, self.describe_registry())["summary"]["total"]:
            raise CompilerError("Repaired candidate still contains invalid variable bindings")
        self.validate_design(design)
        result = self.compile_patch(design, repaired["operations"], baseline_design=baseline_design,
                                    baseline_artifacts=baseline_artifacts, generation_mode="full")
        if scan_references(result["design"], self.describe_registry())["summary"]["total"]:
            raise CompilerError("Native parameter generation reintroduced invalid variable bindings")
        result["reference_repairs"] = deepcopy(repaired["repairs"])
        return result
