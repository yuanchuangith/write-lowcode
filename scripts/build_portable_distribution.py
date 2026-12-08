"""Package the Write and Look repositories with a source-bound compiler runtime."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))

from gxp_editor.portable_compiler import load_portable_compiler
from gxp_editor.runtime_package import assert_runtime_resources, runtime_files, write_manifest


_OMIT_PARTS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", ".idea", ".vscode", "output",
}

INSTALL_GUIDE = """# GXP Low-Code Portable Package

This archive contains the current `write` and `look` repositories, the Write and Look Codex plugins, both Look skills, and a prebuilt compiler package. It does not contain the external GXP frontend or backend source repositories. The compiler bridge and DLL reference snapshot are built artifacts.

## Install everything on Windows

1. Extract this archive to a stable folder.
2. Install Python 3.10+, Node.js 18+, the .NET 6 SDK and ASP.NET Core 6 targeting pack, and the Codex CLI.
3. From the extracted folder, run:

```powershell
./install_all_codex.ps1
```

The installer prepares the Look and Write runtimes and installs both local plugins. Look's `gxp-lowcode-debug` and `cpm-platform` skills and Write's `gxp-lowcode-edit` skill are included with the plugins. Start a new Codex thread after installation.

## Configure the compiler and database

From `repos/write`, run `scripts/configure_connection.ps1`. Choose `../../compiler-package` when asked for the portable compiler package. Enter the target database settings and credential on that computer; credentials are not stored in this archive.

The target computer does not need the GXP frontend or backend repositories. The package includes their verified compiler/runtime outputs and read-only DLL reference assemblies. A local C# smoke compilation succeeded, but .NET reported assembly-version conflicts, so production compatibility remains unverified until a conflict-free deployment reference snapshot is built.
"""

INSTALL_ALL = r"""[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$bundleRoot = $PSScriptRoot
$lookRoot = Join-Path $bundleRoot 'repos\look'
$writeRoot = Join-Path $bundleRoot 'repos\write'
$marketplaceRoot = Join-Path $bundleRoot 'marketplace'

if (-not (Get-Command python -ErrorAction SilentlyContinue)) { throw 'Python 3.10 or later is required.' }
if (-not (Get-Command node -ErrorAction SilentlyContinue)) { throw 'Node.js 18 or later is required.' }
if (-not (Get-Command dotnet -ErrorAction SilentlyContinue)) { throw '.NET 6 SDK and ASP.NET Core 6 targeting pack are required.' }
$pythonVersion = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ($LASTEXITCODE -ne 0 -or [version]$pythonVersion -lt [version]'3.10') { throw 'Python 3.10 or later is required.' }
$nodeVersion = & node --version
if ($LASTEXITCODE -ne 0 -or $nodeVersion -notmatch '^v(?<major>\d+)') { throw 'Cannot determine the Node.js version.' }
if ([int]$Matches.major -lt 18) { throw 'Node.js 18 or later is required.' }
$dotnetSdks = & dotnet --list-sdks
$dotnet6Sdk = $dotnetSdks | Where-Object { $_ -match '^6\.' } | Select-Object -First 1
if ($LASTEXITCODE -ne 0 -or -not $dotnet6Sdk) { throw '.NET 6 SDK and ASP.NET Core 6 targeting pack are required.' }
$codexCommand = Get-Command codex -ErrorAction SilentlyContinue
if (-not $codexCommand) { throw 'Codex CLI is required and must be on PATH.' }

& python (Join-Path $lookRoot 'scripts\setup.py')
if ($LASTEXITCODE -ne 0) { throw 'Look runtime setup failed.' }
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $writeRoot 'scripts\setup.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Write runtime setup failed.' }
& $codexCommand.Source plugin marketplace add $marketplaceRoot --json
if ($LASTEXITCODE -ne 0) { throw 'Portable GXP marketplace registration failed.' }
& $codexCommand.Source plugin add 'gxp-lowcode-readonly@portable-gxp' --json
if ($LASTEXITCODE -ne 0) { throw 'Look plugin installation failed.' }
& $codexCommand.Source plugin add 'gxp-lowcode-editor@portable-gxp' --json
if ($LASTEXITCODE -ne 0) { throw 'Write plugin installation failed.' }

Write-Host 'Look and Write plugins installed. Run repos\write\scripts\configure_connection.ps1 next, then start a new Codex thread.'
"""


def _tracked_and_unignored_files(repository: Path) -> list[str]:
    root = repository.resolve()
    process = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        stdin=subprocess.DEVNULL, capture_output=True, check=True)
    files = []
    for row in process.stdout.split(b"\0"):
        if not row:
            continue
        relative = row.decode("utf-8")
        if any(part in _OMIT_PARTS for part in Path(relative).parts) or relative.endswith(".pyc"):
            continue
        source = root / Path(relative)
        if not source.is_file():
            continue
        resolved = source.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Repository file resolves outside its root: {relative}")
        files.append(relative)
    return sorted(set(files))


def _copy_repository(source: Path, target: Path) -> int:
    source = source.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=False)
    files = _tracked_and_unignored_files(source)
    for relative in files:
        destination = target / Path(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / Path(relative), destination)
    return len(files)


def _look_plugin_payload(look_root: Path, target: Path) -> None:
    installer_path = look_root / "scripts" / "install_codex_plugin.py"
    scripts_root = str(installer_path.parent.resolve())
    sys.path.insert(0, scripts_root)
    target.mkdir(parents=True, exist_ok=False)
    try:
        spec = importlib.util.spec_from_file_location("portable_look_codex_installer", installer_path)
        if spec is None or spec.loader is None:
            raise ValueError("Cannot load Look's Codex plugin packager")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        installer._plugin_payload(target)
    finally:
        if scripts_root in sys.path:
            sys.path.remove(scripts_root)

    cpm_skill = look_root / "vendor" / "cpm-cli" / "skills" / "cpm-platform"
    bundled_cpm_skill = target / "skills" / "cpm-platform"
    if not (cpm_skill / "SKILL.md").is_file():
        raise ValueError(f"Look CPM skill was not found: {cpm_skill}")
    if bundled_cpm_skill.exists():
        raise ValueError(f"Look CPM skill destination already exists: {bundled_cpm_skill}")
    shutil.copytree(cpm_skill, bundled_cpm_skill,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))


def _write_plugin_payload(write_root: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=False)
    for relative in runtime_files(write_root):
        source = write_root / Path(relative)
        destination = target / Path(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    shutil.copy2(write_root / "runtime-manifest.json", target / "runtime-manifest.json")
    source_skill = write_root / "skills" / "gxp-lowcode-edit"
    if not (source_skill / "SKILL.md").is_file():
        raise ValueError(f"Write skill was not found: {source_skill}")
    shutil.copytree(source_skill, target / "skills" / "gxp-lowcode-edit",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    assert_runtime_resources(target)


def _marketplace(target: Path) -> None:
    (target / ".agents" / "plugins").mkdir(parents=True, exist_ok=False)
    (target / "plugins").mkdir(parents=True, exist_ok=False)
    document = {
        "name": "portable-gxp",
        "interface": {"displayName": "GXP Portable Tools"},
        "plugins": [
            {"name": "gxp-lowcode-readonly",
             "source": {"source": "local", "path": "./plugins/gxp-lowcode-readonly"},
             "policy": {"installation": "INSTALLED_BY_DEFAULT", "authentication": "ON_INSTALL"},
             "category": "Productivity"},
            {"name": "gxp-lowcode-editor",
             "source": {"source": "local", "path": "./plugins/gxp-lowcode-editor"},
             "policy": {"installation": "INSTALLED_BY_DEFAULT", "authentication": "ON_INSTALL"},
             "category": "Developer Tools"},
        ],
    }
    (target / ".agents" / "plugins" / "marketplace.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build(compiler_package: Path, look_repo: Path, output: Path) -> Path:
    compiler_package = compiler_package.expanduser().resolve()
    look_repo = look_repo.expanduser().resolve()
    output = output.expanduser().resolve()
    if output.exists():
        raise ValueError(f"Output already exists; choose a new archive path: {output}")
    compiler = load_portable_compiler(compiler_package)
    if not (ROOT / ".git").exists() or not (look_repo / ".git").exists():
        raise ValueError("Write and Look source repository roots must be Git checkouts")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".portable-distribution-", dir=output.parent) as temporary:
        root = Path(temporary) / "distribution"
        repos = root / "repos"
        repos.mkdir(parents=True)
        packaged_write = repos / "write"
        packaged_look = repos / "look"
        write_files = _copy_repository(ROOT, packaged_write)
        look_files = _copy_repository(look_repo, packaged_look)

        marketplace = root / "marketplace"
        _marketplace(marketplace)
        _look_plugin_payload(packaged_look, marketplace / "plugins" / "gxp-lowcode-readonly")
        _write_plugin_payload(packaged_write, marketplace / "plugins" / "gxp-lowcode-editor")

        shutil.copytree(compiler_package, root / "compiler-package")
        with (root / "INSTALL.md").open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(INSTALL_GUIDE.replace("\r\n", "\n"))
        (root / "install_all_codex.ps1").write_text(INSTALL_ALL, encoding="utf-8", newline="\n")

        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(root).as_posix())

    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        corrupt = archive.testzip()
        required = {
            "repos/look/skills/gxp-lowcode-debug/SKILL.md",
            "repos/look/vendor/cpm-cli/skills/cpm-platform/SKILL.md",
            "repos/write/skills/gxp-lowcode-edit/SKILL.md",
            "marketplace/plugins/gxp-lowcode-readonly/skills/cpm-platform/SKILL.md",
            "marketplace/plugins/gxp-lowcode-editor/skills/gxp-lowcode-edit/SKILL.md",
            "compiler-package/compiler-package.json",
            "marketplace/.agents/plugins/marketplace.json",
        }
        if corrupt:
            output.unlink(missing_ok=True)
            raise ValueError(f"Distribution ZIP failed CRC verification at {corrupt}")
        if missing := sorted(required - set(names)):
            output.unlink(missing_ok=True)
            raise ValueError("Portable distribution is missing required files: " + ", ".join(missing))
        if any(name.startswith(("repos/frontend/", "repos/backend/", "src/core/", "GxP2.Web/")) for name in names):
            output.unlink(missing_ok=True)
            raise ValueError("A GXP frontend/backend source checkout was included unexpectedly")
    print(json.dumps({"archive": str(output), "look_source_files": look_files,
        "write_source_files": write_files, "compiler_package_id": compiler.package_id,
        "skills": ["gxp-lowcode-debug", "cpm-platform", "gxp-lowcode-edit"],
        "marketplace_plugins": ["gxp-lowcode-readonly", "gxp-lowcode-editor"]}, ensure_ascii=False))
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler_package", type=Path, help="verified portable compiler package directory")
    parser.add_argument("look_repo", type=Path, help="Look repository checkout containing gxp-lowcode-debug and cpm-platform")
    parser.add_argument("--output", type=Path, required=True, help="new combined distribution ZIP path")
    args = parser.parse_args()
    try:
        build(args.compiler_package, args.look_repo, args.output)
    except (OSError, ValueError, KeyError, TypeError, ImportError, subprocess.SubprocessError,
            zipfile.BadZipFile) as exc:
        parser.exit(1, f"Portable distribution build failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
