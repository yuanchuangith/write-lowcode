from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/configure_connection.py"
SPEC = importlib.util.spec_from_file_location("write_configure_connection_entry", SCRIPT)
ENTRY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ENTRY)


class ConfigureConnectionEntryTests(unittest.TestCase):
    def test_existing_shared_profile_redirects_before_legacy_access_even_when_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / "connection.json"
            shared.write_text("invalid", encoding="utf-8")
            ui = ModuleType("gxp_editor.connection_settings_ui")
            ui.main = Mock(return_value=7)
            with patch("gxp_editor.connection_settings.settings_path", return_value=shared), \
                 patch.dict(sys.modules, {ui.__name__: ui}), \
                 patch.object(ENTRY, "load_config", side_effect=AssertionError("legacy load")), \
                 patch.object(ENTRY, "ask", side_effect=AssertionError("legacy prompt")), \
                 patch.object(ENTRY, "save_config", side_effect=AssertionError("legacy save")), \
                 patch.object(ENTRY, "set_secret", side_effect=AssertionError("credential write")):
                self.assertEqual(7, ENTRY.main())
            ui.main.assert_called_once_with()

    def test_absent_shared_profile_preserves_legacy_configuration_entry(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch("gxp_editor.connection_settings.settings_path", return_value=Path(directory) / "absent.json"), \
             patch.object(ENTRY, "load_config", side_effect=ENTRY.ConfigurationError("unconfigured")) as load, \
             patch.object(ENTRY, "ask", side_effect=RuntimeError("legacy branch reached")) as ask:
            with self.assertRaisesRegex(RuntimeError, "legacy branch reached"):
                ENTRY.main()
            load.assert_called_once_with()
            self.assertEqual(ask.call_args_list[0].args,
                             ("Unpacked portable compiler package directory (type SOURCE for source mode)", ""))
            self.assertEqual(ask.call_args_list[1].args, ("Database host", ""))

    def test_portable_package_skips_both_source_repositories_and_uses_packaged_references(self):
        with tempfile.TemporaryDirectory() as directory:
            package_root = Path(directory) / "compiler"
            references = package_root / "references"
            package = SimpleNamespace(
                root=package_root,
                references_path=references,
                manifest={"target_framework": "net8.0"},
            )
            answers = {
                "Unpacked portable compiler package directory (type SOURCE for source mode)": str(package_root),
                "Database host": "db.example",
                "Database port": "3306",
                "Database name": "write",
                "Editor database user": "editor",
                "Account mode (dedicated/shared_restricted/shared_unrestricted)": "dedicated",
                "Windows database credential target": "Codex.GxpLowcodeEditor.Database",
            }
            asked = []

            def answer(label, default=""):
                asked.append(label)
                return answers[label]

            database = SimpleNamespace(status=Mock(return_value={"server_version": "test"}))
            with patch("gxp_editor.connection_settings.settings_path", return_value=Path(directory) / "absent.json"), \
                 patch.object(ENTRY, "load_config", side_effect=ENTRY.ConfigurationError("unconfigured")), \
                 patch("gxp_editor.portable_compiler.load_portable_compiler", return_value=package) as load_package, \
                 patch.object(ENTRY, "ask", side_effect=answer), \
                 patch("getpass.getpass", return_value="password"), \
                 patch.object(ENTRY, "EditorDatabase", return_value=database), \
                 patch.object(ENTRY, "set_secret") as set_secret, \
                 patch.object(ENTRY, "save_config", return_value=Path(directory) / "saved.json") as save_config, \
                 patch.object(ENTRY, "ensure_approval_secret"):
                self.assertEqual(0, ENTRY.main())

            load_package.assert_called_once_with(str(package_root))
            self.assertNotIn("ActionDesign frontend repository", asked)
            self.assertNotIn("Read-only backend source repository (same as gxp-lowcode-debug)", asked)
            self.assertNotIn("Compiler (auto, managed, or a bridge path inside the frontend repository)", asked)
            self.assertNotIn("Read-only backend runtime reference directory (required to compile nonblank candidate C#)", asked)
            saved = save_config.call_args.args[0]
            self.assertEqual(saved.compiler_package, str(package_root))
            self.assertEqual(saved.frontend_repo, "")
            self.assertEqual(saved.backend_repo, "")
            self.assertEqual(saved.runtime_references.directory, str(references))
            self.assertEqual(saved.runtime_references.source_mode, "deployment_snapshot")
            self.assertEqual(saved.runtime_references.target_framework, "net8.0")
            set_secret.assert_called_once()

    def test_blank_portable_package_keeps_source_mode_prompts_and_values(self):
        with tempfile.TemporaryDirectory() as directory:
            answers = {
                "Unpacked portable compiler package directory (type SOURCE for source mode)": "",
                "Database host": "db.example",
                "Database port": "3306",
                "Database name": "write",
                "Editor database user": "editor",
                "Account mode (dedicated/shared_restricted/shared_unrestricted)": "dedicated",
                "Windows database credential target": "Codex.GxpLowcodeEditor.Database",
                "ActionDesign frontend repository": "C:/frontend",
                "Read-only backend source repository (same as gxp-lowcode-debug)": "C:/backend",
                "Compiler (auto, managed, or a bridge path inside the frontend repository)": "managed",
                "Read-only backend runtime reference directory (required to compile nonblank candidate C#)": "C:/references",
                "Runtime reference source mode (development_build/deployment_snapshot)": "development_build",
                "Backend target framework": "net6.0",
            }
            asked = []

            def answer(label, default=""):
                asked.append(label)
                return answers[label]

            database = SimpleNamespace(status=Mock(return_value={"server_version": "test"}))
            with patch("gxp_editor.connection_settings.settings_path", return_value=Path(directory) / "absent.json"), \
                 patch.object(ENTRY, "load_config", side_effect=ENTRY.ConfigurationError("unconfigured")), \
                 patch.object(ENTRY, "ask", side_effect=answer), \
                 patch("getpass.getpass", return_value="password"), \
                 patch.object(ENTRY, "EditorDatabase", return_value=database), \
                 patch.object(ENTRY, "set_secret"), \
                 patch.object(ENTRY, "save_config", return_value=Path(directory) / "saved.json") as save_config, \
                 patch.object(ENTRY, "ensure_approval_secret"):
                self.assertEqual(0, ENTRY.main())

            self.assertIn("ActionDesign frontend repository", asked)
            self.assertIn("Read-only backend source repository (same as gxp-lowcode-debug)", asked)
            self.assertIn("Compiler (auto, managed, or a bridge path inside the frontend repository)", asked)
            saved = save_config.call_args.args[0]
            self.assertEqual(saved.compiler_package, "")
            self.assertEqual(saved.frontend_repo, "C:/frontend")
            self.assertEqual(saved.backend_repo, "C:/backend")
            self.assertEqual(saved.compiler_bridge, "managed")
            self.assertEqual(saved.runtime_references.directory, "C:/references")
            self.assertEqual(saved.runtime_references.source_mode, "development_build")
            self.assertEqual(saved.runtime_references.target_framework, "net6.0")


if __name__ == "__main__":
    unittest.main()
