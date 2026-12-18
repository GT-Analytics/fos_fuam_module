import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import yaml

from cicd.export_folder import FolderExportError, export_folder, export_item, export_items
from cicd.release.deploy_capacity_utilization import validate_export


class FolderExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.module_id = "capacity-utilization"
        self.catalog = self.root / "config" / "modules" / self.module_id / "inventory.json"
        self.catalog.parent.mkdir(parents=True)
        self.source = self.root / "src" / "modules" / self.module_id
        self.workspace_id, self.folder_id, self.child_folder, self.other_folder, self.house_id, self.db_id, self.stream_id, self.reflex_id = (
            str(UUID(int=value)) for value in range(1, 9)
        )
        self.calls = []
        self.fail_export = False
        self.duplicate_item = False

    def api(self, endpoint, method="get", params=None):
        self.calls.append((endpoint, method))
        workspace = f"workspaces/{self.workspace_id}"
        house = {"id": self.house_id, "displayName": "Eventhouse", "type": "Eventhouse", "folderId": self.child_folder}
        records = {
            "workspaces": [{"id": self.workspace_id, "displayName": "Example"}],
            f"{workspace}/folders": [
                {"id": self.folder_id, "displayName": "export"},
                {"id": self.child_folder, "displayName": "data-stores", "parentFolderId": self.folder_id},
                {"id": self.other_folder, "displayName": "export", "parentFolderId": self.child_folder},
            ],
            f"{workspace}/items": [
                house,
                {"id": self.stream_id, "displayName": "Same name", "type": "Eventstream"},
                {"id": self.reflex_id, "displayName": "Same name", "type": "Reflex", "folderId": self.child_folder},
            ],
            f"{workspace}/kqlDatabases": [
                {"id": self.db_id, "displayName": "Database", "type": "KQLDatabase", "properties": {"parentEventhouseItemId": self.house_id}},
                {"id": str(UUID(int=9)), "displayName": "Outside the scope", "properties": {"parentEventhouseItemId": str(UUID(int=10))}},
            ],
        }
        if endpoint == f"{workspace}/items":
            self.assertEqual(params["rootFolderId"], self.folder_id)
            self.assertEqual(params["recursive"], "true")
            token = "second=="
            if self.duplicate_item:
                records[endpoint].append(
                    {"id": str(UUID(int=11)), "displayName": "same name", "type": "Eventstream"}
                )
            if params.get("continuationToken") == token:
                return {"status_code": 200, "text": {"value": records[endpoint][1:]}}
            return {"status_code": 200, "text": {"value": records[endpoint][:1], "continuationToken": token}}
        self.assertEqual(method, "get")
        return {"status_code": 200, "text": {"value": records[endpoint]}}

    def cli_export(self, command, **kwargs):
        self.assertEqual(command[:2], ["fab", "export"])
        self.assertEqual(command[-1], "-f")
        self.assertTrue(command[2].startswith("Example.Workspace/"))
        self.assertTrue(Path(command[4]).is_dir(), "Fabric CLI requires an existing export directory")
        name = command[2].split("/", 1)[1]
        if self.fail_export and name == "Same name.Eventstream":
            return SimpleNamespace(returncode=1, stdout="Export failed", stderr="Sensitivity label warning")
        target = Path(command[4]) / name / "nested" / "definition.bin"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"\x00\xff")
        return SimpleNamespace(returncode=0, stderr="")

    def selected_records(self, endpoint):
        workspace = f"workspaces/{self.workspace_id}"
        records = {
            "workspaces": [{"id": self.workspace_id, "displayName": "Example"}],
            f"{workspace}/items": [
                {"id": self.house_id, "displayName": "Eventhouse", "type": "Eventhouse"},
                {"id": self.stream_id, "displayName": "Same name", "type": "Eventstream", "folderId": self.child_folder},
                {"id": self.reflex_id, "displayName": "Same name", "type": "Reflex"},
            ],
            f"{workspace}/kqlDatabases": [
                {"id": self.db_id, "displayName": "Database",
                 "properties": {"parentEventhouseItemId": self.house_id}},
            ],
        }
        return records[endpoint]

    def test_explicit_items_ignore_folders_and_do_not_add_unselected_dependencies(self):
        names = ["Same name.Eventstream", "Database.KQLDatabase", "Same name.Reflex"]
        with patch("cicd.export_folder.list_records", side_effect=self.selected_records) as listing, patch(
            "cicd.export_folder.subprocess.run", side_effect=self.cli_export
        ) as export:
            export_items(self.root, self.module_id, "Example", names)
        self.assertEqual(export.call_count, len(names))
        self.assertFalse(any("folders" in call.args[0] for call in listing.call_args_list))
        inventory = json.loads(self.catalog.read_text(encoding="utf-8"))
        items = {item["id"]: item for item in inventory["items"]}
        self.assertEqual(set(items), {self.stream_id, self.db_id, self.reflex_id})
        self.assertEqual(items[self.db_id]["parentEventhouseItemId"], self.house_id)
        self.assertNotIn("folderId", items[self.reflex_id])
        self.assertNotIn("rootFolderId", inventory)
        order = json.loads(self.catalog.with_name("deployment_order.json").read_text(encoding="utf-8"))
        self.assertEqual([item["name"] for item in order], ["FOS.Workspace", *names])
        self.assertCountEqual([item["definition"] for item in items.values()], names)
        for item in order:
            UUID(item["fos_id"])

    def test_bad_item_selection_fails_before_any_export(self):
        for names, message in [
            ([], "nonempty list"),
            (["Same name.Eventstream", "same name.Eventstream"], "Duplicate"),
            (["../Same name.Eventstream"], "Unsafe"),
            (["Missing.Eventstream"], "found 0"),
        ]:
            with self.subTest(names=names), patch(
                "cicd.export_folder.list_records", side_effect=self.selected_records
            ), patch("cicd.export_folder.subprocess.run") as export:
                with self.assertRaisesRegex(FolderExportError, message):
                    export_items(self.root, self.module_id, "Example", names)
                export.assert_not_called()
                self.assertFalse(self.source.exists())

    def test_failed_selected_export_preserves_definitions_inventory_and_order(self):
        self.source.mkdir(parents=True)
        (self.source / "old.txt").write_text("keep", encoding="utf-8")
        self.catalog.write_text("old inventory", encoding="utf-8")
        order = self.catalog.with_name("deployment_order.json")
        order.write_text("old order", encoding="utf-8")
        self.fail_export = True
        with patch("cicd.export_folder.list_records", side_effect=self.selected_records), patch(
            "cicd.export_folder.subprocess.run", side_effect=self.cli_export
        ):
            with self.assertRaisesRegex(FolderExportError, "export exited with 1"):
                export_items(
                    self.root, self.module_id, "Example", ["Database.KQLDatabase", "Same name.Eventstream"]
                )
        self.assertEqual((self.source / "old.txt").read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.catalog.read_text(encoding="utf-8"), "old inventory")
        self.assertEqual(order.read_text(encoding="utf-8"), "old order")

    def test_utilization_item_list_exports_a_deployable_raw_snapshot(self):
        root = Path(__file__).resolve().parents[1]
        config = yaml.safe_load(
            (root / "cicd" / "modules" / self.module_id / "item_src_config.yaml").read_text(encoding="utf-8")
        )
        inventory = json.loads(
            (root / "config" / "modules" / self.module_id / "inventory.json").read_text(encoding="utf-8")
        )
        originals = {item["type"]: item for item in inventory["items"]}
        records = []
        for name in config["items"]:
            display_name, kind = name.rsplit(".", 1)
            item = {**originals[kind], "displayName": display_name}
            if kind == "KQLDatabase":
                item["properties"] = {"parentEventhouseItemId": originals["Eventhouse"]["id"]}
            records.append(item)

        def listing(endpoint):
            if endpoint == "workspaces":
                return [{"id": self.workspace_id, "displayName": "Example"}]
            if endpoint.endswith("/kqlDatabases"):
                return [item for item in records if item["type"] == "KQLDatabase"]
            self.assertEqual(endpoint, f"workspaces/{self.workspace_id}/items")
            return records

        def export(command, **kwargs):
            name = command[2].split("/", 1)[1]
            kind = name.rsplit(".", 1)[1]
            shutil.copytree(
                root / "src" / "modules" / self.module_id / originals[kind]["definition"],
                Path(command[4]) / name,
            )
            return SimpleNamespace(returncode=0, stderr="")

        with patch("cicd.export_folder.list_records", side_effect=listing), patch(
            "cicd.export_folder.subprocess.run", side_effect=export
        ):
            export_items(self.root, self.module_id, "Example", config["items"])
        validate_export(self.root)

    def test_exports_nested_items_and_child_database_without_name_collisions(self):
        with patch("cicd.release.fabric_api.fabric_api", self.api), patch(
            "cicd.export_folder.subprocess.run", side_effect=self.cli_export
        ) as export:
            export_folder(self.root, self.module_id, "Example", "export")
        self.assertEqual(export.call_count, 4)
        inventory = json.loads(self.catalog.read_text(encoding="utf-8"))
        items = {item["id"]: item for item in inventory["items"]}
        self.assertEqual(set(items), {self.house_id, self.db_id, self.stream_id, self.reflex_id})
        self.assertEqual(items[self.db_id]["parentEventhouseItemId"], self.house_id)
        self.assertEqual(items[self.db_id]["folderId"], self.child_folder)
        self.assertEqual({
            self.house_id: "Eventhouse.Eventhouse",
            self.db_id: "Database.KQLDatabase",
            self.stream_id: "Same name.Eventstream",
            self.reflex_id: "Same name.Reflex",
        }, {item_id: item["definition"] for item_id, item in items.items()})
        for item in items.values():
            path = self.source / item["definition"] / "nested" / "definition.bin"
            self.assertEqual(path.read_bytes(), b"\x00\xff")

    def test_failed_cli_export_does_not_replace_existing_export(self):
        self.source.mkdir(parents=True)
        (self.source / "old.txt").write_text("keep", encoding="utf-8")
        self.catalog.write_text("{}", encoding="utf-8")
        self.fail_export = True
        with patch("cicd.release.fabric_api.fabric_api", self.api), patch(
            "cicd.export_folder.subprocess.run", side_effect=self.cli_export
        ):
            with self.assertRaisesRegex(FolderExportError, r"Same name.*export exited with 1"):
                export_folder(self.root, self.module_id, "Example", "export")
        self.assertEqual((self.source / "old.txt").read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.catalog.read_text(encoding="utf-8"), "{}")

    def test_refuses_case_insensitive_source_name_collision(self):
        self.duplicate_item = True
        with patch("cicd.release.fabric_api.fabric_api", self.api), patch(
            "cicd.export_folder.subprocess.run", side_effect=self.cli_export
        ):
            with self.assertRaisesRegex(FolderExportError, "Duplicate source folder"):
                export_folder(self.root, self.module_id, "Example", "export")
        self.assertFalse(self.source.exists())
        self.assertFalse(self.catalog.exists())

    def test_notebook_uses_cli_export_and_preserves_ipynb(self):
        content = '{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}'
        output = self.root / "new output"

        def export(command, **kwargs):
            self.assertEqual(command, [
                "fab", "export", "Example.Workspace/Update.Notebook", "-o", str(output), "-f",
            ])
            self.assertTrue(output.is_dir())
            target = output / "Update.Notebook"
            target.mkdir()
            (target / "notebook-content.ipynb").write_text(content, encoding="utf-8")
            return SimpleNamespace(returncode=0, stderr="")

        with patch("cicd.export_folder.subprocess.run", side_effect=export):
            export_item(output, "Example", "Update.Notebook")
        self.assertEqual(
            (output / "Update.Notebook" / "notebook-content.ipynb").read_text(encoding="utf-8"),
            content,
        )

    def test_cli_failure_includes_stdout_error_and_stderr_warning(self):
        response = SimpleNamespace(
            returncode=1, stdout="[InvalidPath] No such file or directory",
            stderr="Item definition is exported without its sensitivity label and its data",
        )
        with patch("cicd.export_folder.subprocess.run", return_value=response):
            with self.assertRaises(FolderExportError) as error:
                export_item(self.root, "Example", "Update.Notebook")
        self.assertIn(response.stdout, str(error.exception))
        self.assertIn(response.stderr, str(error.exception))

    def test_rejects_empty_or_non_ipynb_notebook_export(self):
        with patch("cicd.export_folder.subprocess.run", return_value=SimpleNamespace(returncode=0)):
            with self.assertRaisesRegex(FolderExportError, "no definition files"):
                export_item(self.root, "Example", "Update.Notebook")
            target = self.root / "Update.Notebook"
            target.mkdir()
            (target / "notebook-content.py").write_text("print('old')", encoding="utf-8")
            with self.assertRaisesRegex(FolderExportError, "did not export notebook-content.ipynb"):
                export_item(self.root, "Example", "Update.Notebook")
