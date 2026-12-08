"""Create an installable Write MCP plus compiler package without skill files."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))

from gxp_editor.portable_compiler import load_portable_compiler
from gxp_editor.runtime_package import assert_runtime_resources, runtime_files, write_manifest


INSTALL_GUIDE = """# GXP Low-Code Portable Compiler

This bundle contains the installable Write MCP runtime and a verified ActionDesign compiler package. It contains no `SKILL.md` files, frontend/backend source repositories, or source checkouts. The two Look skills are installed separately from the Look repository.

## Install the two Look skills and Look tools

On the target computer, install Look from its repository:

```powershell
git clone https://github.com/yuanchuangith/look_lowcode.git
cd look_lowcode
python scripts/install_codex_plugin.py
```

That installs Look's `gxp-lowcode-debug` skill and MCP tools. The second skill, `cpm-platform`, is at `vendor/cpm-cli/skills/cpm-platform`; install it from the cloned repository with the Codex skill-installer:

```powershell
python "$env:USERPROFILE/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py" --repo yuanchuangith/look_lowcode --path vendor/cpm-cli/skills/cpm-platform
```

The skill files are fetched directly from Look during installation and are not embedded in this bundle. Start a new Codex thread after both installs.

## Install the Write MCP and compiler package

1. Extract this archive to a stable folder.
2. In a terminal, enter `marketplace/plugins/gxp-lowcode-editor` and run `scripts/setup.ps1` to prepare the Python environment.
3. Install Node.js 18 or later and the .NET 6 SDK with the ASP.NET Core 6 targeting pack.
4. From the plugin folder, run `scripts/configure_connection.ps1`. Enter `../../../compiler-package` when prompted, then enter the target database settings and credentials on that computer.
5. From the extracted archive root, install the local Codex plugin from the bundled marketplace directory:

```powershell
codex plugin marketplace add ./marketplace
codex plugin add gxp-lowcode-editor@portable-gxp
```

Start a new Codex thread after installation.

The compiler registry and canvas validation run without frontend or backend repositories. A C# smoke compilation succeeded against the packaged references; .NET reported assembly-version conflicts, so production compatibility remains unverified until a conflict-free deployment reference snapshot is built.
"""


def build(compiler_package: Path, output: Path) -> Path:
    compiler_package = compiler_package.expanduser().resolve()
    output = output.expanduser().resolve()
    if output.exists():
        raise ValueError(f"Output already exists; choose a new archive path: {output}")
    portable = load_portable_compiler(compiler_package)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".portable-distribution-", dir=output.parent) as temporary:
        root = Path(temporary) / "distribution"
        marketplace = root / "marketplace"
        plugin = marketplace / "plugins" / "gxp-lowcode-editor"
        plugin.mkdir(parents=True)
        (marketplace / ".agents" / "plugins").mkdir(parents=True)

        for relative in runtime_files(ROOT):
            source = ROOT / Path(relative)
            target = plugin / Path(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

        plugin_manifest_path = plugin / ".codex-plugin" / "plugin.json"
        plugin_manifest = json.loads(plugin_manifest_path.read_text(encoding="utf-8-sig"))
        plugin_manifest.pop("skills", None)
        interface = plugin_manifest.get("interface")
        if isinstance(interface, dict):
            interface["capabilities"] = [item for item in interface.get("capabilities", []) if item != "Skills"]
            interface["defaultPrompt"] = "Use the GXP Low-Code Editor MCP tools to prepare a guarded edit of an existing unpublished ActionDesign draft."
        plugin_manifest_path.write_text(json.dumps(plugin_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        write_manifest(plugin)
        assert_runtime_resources(plugin)

        shutil.copytree(compiler_package, root / "compiler-package")
        marketplace_document = {
            "name": "portable-gxp",
            "interface": {"displayName": "GXP Portable Tools"},
            "plugins": [{
                "name": "gxp-lowcode-editor",
                "source": {"source": "local", "path": "./plugins/gxp-lowcode-editor"},
                "policy": {"installation": "INSTALLED_BY_DEFAULT", "authentication": "ON_INSTALL"},
                "category": "Developer Tools",
            }],
        }
        (marketplace / ".agents" / "plugins" / "marketplace.json").write_text(
            json.dumps(marketplace_document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (root / "INSTALL.md").write_text(INSTALL_GUIDE, encoding="utf-8")

        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(root).as_posix())

    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        if any(Path(name).name == "SKILL.md" or "/skills/" in name.replace("\\", "/") for name in names):
            output.unlink(missing_ok=True)
            raise ValueError("Portable distribution unexpectedly includes skill sources")
        if "compiler-package/compiler-package.json" not in names:
            output.unlink(missing_ok=True)
            raise ValueError("Portable distribution is missing the compiler package")
    print(json.dumps({"archive": str(output), "package_id": portable.package_id,
        "plugin_version": plugin_manifest["version"], "skill_sources_included": False,
        "compiler_package_path": "compiler-package"}, ensure_ascii=False))
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler_package", type=Path, help="verified portable compiler package directory")
    parser.add_argument("--output", type=Path, required=True, help="new distribution ZIP path")
    args = parser.parse_args()
    try:
        build(args.compiler_package, args.output)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Portable distribution build failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
