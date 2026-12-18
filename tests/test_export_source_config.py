import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

from cicd.source_config import load_source_workspace


ROOT = Path(__file__).resolve().parents[1]


class ExportSourceConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        release = self.root / "cicd" / "release"
        release.mkdir(parents=True)
        self.config = release / "repo_config.yaml"
        self.config.write_text("workspace: 'Central#workspace'\n", encoding="utf-8")
        self.module = self.root / "cicd" / "modules" / "example"
        self.module.mkdir(parents=True)
        self.script = self.root / "cicd" / "export_module.py"
        shutil.copyfile(ROOT / "cicd" / "export_module.py", self.script)
        self.export = Mock()
        self.export_items = Mock()
        self.modules = {
            "export_folder": SimpleNamespace(
                FabricAPIError=ValueError, FolderExportError=ValueError,
                export_folder=self.export, export_item=Mock(), export_items=self.export_items,
            ),
            "source_config": sys.modules["cicd.source_config"],
        }

    def run_export(self):
        with patch.dict(sys.modules, self.modules), patch(
            "sys.argv", [str(self.script), "--module", "example"]
        ):
            runpy.run_path(str(self.script), run_name="__main__")

    def test_folder_export_uses_central_workspace_despite_stale_module_setting(self):
        (self.module / "item_src_config.yaml").write_text(
            "workspace: OldWorkspace\nsource_folder: export\n", encoding="utf-8"
        )
        with self.assertRaises(SystemExit) as exited:
            self.run_export()
        self.assertEqual(exited.exception.code, 0)
        self.export.assert_called_once_with(self.root, "example", "Central#workspace", "export")

    def test_item_export_uses_central_workspace_without_module_workspace(self):
        (self.module / "item_src_config.yaml").write_text("items: []\n", encoding="utf-8")
        with patch("subprocess.run", side_effect=RuntimeError("stop before export")) as command:
            with self.assertRaisesRegex(RuntimeError, "stop before export"):
                self.run_export()
        self.assertEqual(
            command.call_args.args[0],
            ["fab", "-c", "get Central#workspace.Workspace -q id"],
        )

    def test_raw_item_list_uses_central_workspace_without_folder_discovery(self):
        (self.module / "item_src_config.yaml").write_text(
            "export_format: raw\nitems:\n  - Selected.Eventstream\n", encoding="utf-8"
        )
        with self.assertRaises(SystemExit) as exited:
            self.run_export()
        self.assertEqual(exited.exception.code, 0)
        self.export_items.assert_called_once_with(
            self.root, "example", "Central#workspace", ["Selected.Eventstream"]
        )
        self.export.assert_not_called()

    def test_invalid_or_missing_central_workspace_fails_before_export(self):
        (self.module / "item_src_config.yaml").write_text("source_folder: export\n", encoding="utf-8")
        for content in ("", "[]", "workspace: ''", "workspace: 123"):
            with self.subTest(content=content):
                self.config.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "workspace must be a nonempty string"):
                    self.run_export()
        self.config.unlink()
        with self.assertRaises(FileNotFoundError):
            load_source_workspace(self.root)
        self.export.assert_not_called()

    def test_feature_workflow_updates_only_central_workspace(self):
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        if not powershell:
            self.skipTest("PowerShell is required to exercise the workflow step")
        workflow = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "create-feature-branch.yml").read_text(encoding="utf-8")
        )
        steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
        script = next(step["run"] for step in steps if step.get("name") == "Update workspace configuration")
        module_config = self.module / "item_src_config.yaml"
        module_config.write_text("source_folder: export\n", encoding="utf-8")
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=self.root, env={**os.environ, "FOS_FEATURE_WORKSPACE": "Central#new-feature"},
            capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(load_source_workspace(self.root), "Central#new-feature")
        self.assertEqual(module_config.read_text(encoding="utf-8"), "source_folder: export\n")
