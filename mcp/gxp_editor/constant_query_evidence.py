"""Check statically known C# WhereFormat operators against the local runtime reference."""
from __future__ import annotations

import hashlib
import json
import re
import struct
from collections import Counter
from pathlib import Path

from gxp_project_context._collectors.source_lex import LexedSource

from .clr_enum_metadata import enum_names
from .hashing import sha256_text
from .portable_compiler import load_portable_compiler
from .query_operand_evidence import _FORMATTER, _read_source


MAX_CSHARP_CHARS = 1_000_000
MAX_LITERAL_CHARS = 16_384
_BASE = "GxP2.Services/Business/BizflowsDesign/BizflowsCsharpServiceBase.cs"
_OPERATOR = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")


def _ordinary_dict(rows):
    result = {}
    for key, value in rows:
        key = key.casefold()
        if key in result or "{{" in key or key.startswith("$"):
            raise ValueError("JSON property is ambiguous")
        result[key] = value
    return result


def _calls(code):
    if not isinstance(code, str) or "WhereFormat" not in code:
        return [], False
    if len(code) > MAX_CSHARP_CHARS:
        return [], True
    parsed = LexedSource(code, language="csharp")
    tokens, pairs = parsed.tokens, parsed.pairs
    if parsed.errors:
        return [], True
    found = []
    for index, token in enumerate(tokens[:-4]):
        if (token.value != "_service" or tokens[index + 1].value != "."
                or tokens[index + 2].value != "WhereFormat" or tokens[index + 3].value != "("):
            continue
        if index and tokens[index - 1].value in {".", "?."}:
            continue
        stop = pairs.get(index + 3)
        if stop is None:
            continue
        first = tokens[index + 4]
        argument = first.value if first.kind == "string" and tokens[index + 5].value in {",", ")"} else None
        # Keep the comparison identity local. Do not return source or JSON to MCP.
        found.append((code[token.start:tokens[stop].end], argument, parsed.line(token.start)))
    # A local declaration/standalone `_service` leaves receiver identity unresolved.
    ambiguous_receiver = any(token.value == "_service" and (i + 1 == len(tokens) or tokens[i + 1].value != ".")
                             for i, token in enumerate(tokens))
    return found, ambiguous_receiver


def _operators(argument):
    if not argument or len(argument) > MAX_LITERAL_CHARS:
        return None
    try:
        decoded = argument[2:-1].replace('""', '"') if argument.startswith('@"') else json.loads(argument)
        tree = json.loads(decoded, object_pairs_hook=_ordinary_dict)
    except (ValueError, TypeError, RecursionError):
        return None
    stack, result = [(tree, "")], []
    while stack:
        node, pos = stack.pop()
        if not isinstance(node, dict):
            return None
        filters = node.get("filters")
        if isinstance(filters, list) and filters:
            stack.extend((item, pos + f"/Filters/{index}") for index, item in reversed(list(enumerate(filters))))
            continue
        if filters is not None and not isinstance(filters, list):
            return None
        field, operator = node.get("field"), node.get("operator")
        if field is not None and (not isinstance(field, str) or "{{" in field):
            return None
        if field:
            if not isinstance(operator, str) or not _OPERATOR.fullmatch(operator):
                return None
            result.append((pos + "/Operator", operator))
    return result


def _enum_contract(config):
    compiler_package = getattr(config, "compiler_package", "")
    if compiler_package:
        package = load_portable_compiler(compiler_package, include_references=False)
        contract = package.contracts.get("constant_query")
        if type(contract) is not dict:
            return None
        formatter_hash = contract.get("formatter_text_sha256")
        service_base_hash = contract.get("service_base_text_sha256")
        special_values = contract.get("special_operators")
        if (contract.get("formatter_verified") is not True
                or contract.get("service_base_verified") is not True
                or not isinstance(formatter_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", formatter_hash)
                or not isinstance(service_base_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", service_base_hash)
                or type(special_values) is not list
                or any(not isinstance(value, str) or not re.fullmatch(r"[a-z]+", value) for value in special_values)):
            return None
        special = set(special_values)
        source_evidence = {
            "formatter_text_sha256": formatter_hash,
            "service_base_text_sha256": service_base_hash,
            "compiler_package_id": package.package_id,
        }
    else:
        root = getattr(config, "backend_repo", None)
        source, base = _read_source(root, _FORMATTER), _read_source(root, _BASE)
        parsed = LexedSource(source, language="csharp")
        before = re.search(r"public\s+DynamicFilterInfo\s+WhereFormat\(string\s+where,\s*params\s+object\[\]\s+paranames\)(.*?)public\s+Dictionary<string,\s*string>\s+SortFormat", parsed.code, re.S)
        converter = re.search(r"private\s+DynamicFilterInfo\s+ConvertToDynamicFilterInfo\(CustomDynamicFilterInfo\s+custom\)(.*?)(?:private\s+const\s+string|private\s+CustomDynamicFilterInfo)", parsed.code, re.S)
        if (not before or not converter or not re.search(r"public\s+BizflowsCsharpService\s+_service\s*;", LexedSource(base, language="csharp").code)
                or "JsonConvert.DeserializeObject<CustomDynamicFilterInfo>(where)" not in before[1]
                or not re.search(r"return\s+ConvertToDynamicFilterInfo\(\w+\)\s*;", before[1])
                or not re.search(r"Enum.Parse\(\s*typeof\(DynamicFilterOperator\)\s*,\s*custom.Operator\s*\)", converter[1])):
            return None
        converter_text = parsed.clean[converter.start(1):converter.end(1)]
        special = set(re.findall(r'\bop\s*==\s*"([a-z]+)"', converter_text))
        if special and not re.search(r'\bvar\s+op\s*=\s*custom\.Operator\s*\?\?\s*""(?:\.ToLower\(\))?\s*;', converter_text):
            return None
        source_evidence = {
            "formatter_text_sha256": sha256_text(source),
            "service_base_text_sha256": sha256_text(base),
        }

    try:
        reference = Path(config.runtime_references.path) / "FreeSql.dll"
        with reference.open("rb") as file:
            raw = file.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            return None
        names = enum_names(raw, "FreeSql.Internal.Model", "DynamicFilterOperator")
        if not {"Equal", "Any", "NotAny"} <= names:
            return None
    except (OSError, AttributeError, ValueError, KeyError, IndexError, struct.error):
        return None
    return names | special, {**source_evidence, "reference": "FreeSql.dll",
                             "reference_sha256": hashlib.sha256(raw).hexdigest()}


def check_constant_queries(config, baseline_csharp, candidate_csharp):
    if not candidate_csharp or baseline_csharp == candidate_csharp or "WhereFormat" not in candidate_csharp:
        return {}
    old, baseline_unknown = _calls(baseline_csharp)
    new, candidate_unknown = _calls(candidate_csharp)
    if baseline_unknown or candidate_unknown:
        return {"failed": 0, "unverified": 1, "reason": "generated_query_receivers_or_literals_unresolved", "runtime_verified": False}
    unchanged = Counter(identity for identity, _, _ in old)
    changed = []
    for identity, argument, line in new:
        if unchanged[identity]:
            unchanged[identity] -= 1
        else:
            changed.append((argument, line))
    if not changed:
        return {}
    contract = _enum_contract(config)
    if contract is None:
        return {"failed": 0, "unverified": len(changed), "reason": "query_formatter_or_reference_unverified", "runtime_verified": False}
    names, evidence = contract
    failed = unverified = supported = 0
    issues = []
    for argument, line in changed:
        operators = _operators(argument)
        if operators is None:
            unverified += 1
            continue
        for pointer, operator in operators:
            if operator in names:
                supported += 1
                continue
            failed += 1
            if len(issues) < 8:
                issues.append({"line": line, "json_path": pointer, "reason_code": "unsupported_constant_query_operator"})
    return {"failed": failed, "unverified": unverified, "supported": supported, "issues": issues,
            "source_evidence": evidence, "runtime_verified": False}
