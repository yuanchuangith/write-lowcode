"""SDK-bound, syntax-only Roslyn review. Candidate expressions are never run."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from xml.sax.saxutils import escape

from .config import runtime_root
from .execution_lock import _os_lock


def _run(command, *, cwd=None, payload=None, timeout=10):
    return subprocess.run(command, cwd=cwd, input=payload, capture_output=True, check=True,
                          timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def analyzer_binding(*, csharp=False):
    """Bind both language checkers' actual source; C# SDK is pinned in its cache."""
    root = Path(__file__).parent
    names = ("readability.py", "readability_review.py", "readability_ast.cjs", "readability_csharp.py", "readability_csharp.cs")
    binding = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in names}
    if csharp:
        try:
            dotnet, version, sdk, assemblies = _sdk()
            binding["csharp_sdk"] = hashlib.sha256(Path(dotnet).read_bytes() + version.encode() +
                str(sdk.resolve()).encode() + b"".join(hashlib.sha256(p.read_bytes()).digest() for p in assemblies)).hexdigest()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            binding["csharp_sdk"] = "unavailable"
    return binding


def _sdk():
    dotnet = shutil.which("dotnet")
    if not dotnet:
        raise RuntimeError("dotnet SDK unavailable")
    version = _run([dotnet, "--version"]).stdout.decode().strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", version):
        raise RuntimeError("Invalid SDK version")
    listing = _run([dotnet, "--list-sdks"]).stdout.decode()
    paths = [Path(match.group(2)) / version for line in listing.splitlines()
             if (match := re.fullmatch(r"([^\s]+)\s+\[(.+)\]\s*", line)) and match.group(1) == version]
    if len(paths) != 1:
        raise RuntimeError("SDK path ambiguous")
    sdk = paths[0]
    assemblies = [sdk / "Roslyn" / "bincore" / name for name in
                  ("Microsoft.CodeAnalysis.dll", "Microsoft.CodeAnalysis.CSharp.dll")]
    return dotnet, version, sdk, assemblies


def _helper():
    dotnet, version, sdk, assemblies = _sdk()
    source = Path(__file__).with_suffix(".cs").read_bytes()
    identity = hashlib.sha256(source + Path(dotnet).read_bytes() +
                              version.encode() + str(sdk.resolve()).encode() +
                              b"".join(hashlib.sha256(p.read_bytes()).digest() for p in assemblies)).hexdigest()
    # Windows temp roots can use a valid DOS short-path alias. Resolve the
    # configured boundary before comparing descendants, rather than treating
    # that spelling difference as a symlink.
    boundary = runtime_root().resolve()
    root = boundary / "readability" / identity
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or root.resolve() != root or not root.resolve().is_relative_to(boundary):
        raise RuntimeError("Linked analyzer cache is not allowed")
    dll = root / "out" / "Readability.dll"
    receipt_path = root / "build.json"
    def current():
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            return receipt == {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                               for p in (root / "out").iterdir() if p.is_file()} and dll.is_file()
        except (OSError, ValueError):
            return False
    with _os_lock(root / "build", ".lock", RuntimeError, "Readability analyzer is being built"):
        if not current():
            (root / "Program.cs").write_bytes(source)
            refs = "".join(f'<Reference Include="{p.stem}"><HintPath>{escape(str(p))}</HintPath></Reference>' for p in assemblies)
            project = ('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
                       f'<TargetFramework>net{version.split(".")[0]}.0</TargetFramework>'
                       '<OutputType>Exe</OutputType><AssemblyName>Readability</AssemblyName>'
                       '<EnableDefaultCompileItems>false</EnableDefaultCompileItems>'
                       '<GenerateAssemblyInfo>false</GenerateAssemblyInfo>'
                       '<ImportDirectoryBuildProps>false</ImportDirectoryBuildProps>'
                       '<ImportDirectoryBuildTargets>false</ImportDirectoryBuildTargets>'
                       '</PropertyGroup><ItemGroup><Compile Include="Program.cs" />' + refs + '</ItemGroup></Project>')
            (root / "Readability.csproj").write_text(project, encoding="utf-8")
            (root / "NuGet.Config").write_text('<configuration><packageSources><clear /></packageSources></configuration>', encoding="utf-8")
            (root / "global.json").write_text(json.dumps({"sdk": {"version": version, "rollForward": "disable", "allowPrerelease": True}}), encoding="utf-8")
            _run([dotnet, "build", str(root / "Readability.csproj"), "--nologo", "-v:q", "-o", str(root / "out"),
                  "--configfile", str(root / "NuGet.Config"), "-p:ImportDirectoryBuildProps=false",
                  "-p:ImportDirectoryBuildTargets=false", "-p:NuGetAudit=false"], cwd=root, timeout=30)
            receipt_path.write_text(json.dumps({p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                              for p in (root / "out").iterdir() if p.is_file()}), encoding="utf-8")
    return dotnet, dll


def analyze_csharp(jobs):
    payload = json.dumps(jobs, ensure_ascii=False).encode("utf-8")
    if len(payload) > 1024 * 1024:
        raise ValueError("Expression analysis budget exceeded")
    dotnet, dll = _helper()
    result = json.loads(_run([dotnet, str(dll)], payload=payload, timeout=5).stdout)
    if not isinstance(result, list):
        raise ValueError("Invalid Roslyn response")
    return result
