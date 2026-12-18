import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from cicd.export_folder import FolderExportError, export_folder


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
        self.invalid_path = None
        self.duplicate_item = False

    def api(self, endpoint, method="get", params=None):
        self.calls.append((endpoint, method))
        workspace = f"workspaces/{self.workspace_id}"
        operation = f"operations/{self.stream_id}"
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
        if endpoint == f"{workspace}/items/{self.stream_id}/getDefinition":
            return {"status_code": 202, "headers": {"X-MS-Operation-Id": self.stream_id, "Retry-After": "1"}}
        if endpoint == operation:
            return {"status_code": 200, "text": {"status": "Succeeded"}}
        if method == "get" and endpoint != f"{operation}/result":
            return {"status_code": 200, "text": {"value": records[endpoint]}}
        self.assertIn(endpoint, {
            f"{workspace}/items/{item_id}/getDefinition" for item_id in (self.house_id, self.db_id)
        } | {f"{workspace}/reflexes/{self.reflex_id}/getDefinition", f"{operation}/result"})
        path = self.invalid_path if self.invalid_path and self.stream_id in endpoint else "nested/definition.bin"
        return {"status_code": 200, "text": {"definition": {"parts": [{
            "path": path,
            "payloadType": "InlineBase64",
            "payload": base64.b64encode(b"\x00\xff").decode(),
        }]}}}

    def test_exports_nested_items_and_child_database_without_name_collisions(self):
        with patch("cicd.release.fabric_api.fabric_api", self.api), patch("cicd.release.fabric_api.time.sleep"):
            export_folder(self.root, self.module_id, "Example", "export")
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

    def test_bad_definition_does_not_replace_existing_export(self):
        self.source.mkdir(parents=True)
        (self.source / "old.txt").write_text("keep", encoding="utf-8")
        self.catalog.write_text("{}", encoding="utf-8")
        self.invalid_path = "../escape"
        with patch("cicd.release.fabric_api.fabric_api", self.api), patch("cicd.release.fabric_api.time.sleep"):
            with self.assertRaisesRegex(FolderExportError, r"Same name.*Unsafe"):
                export_folder(self.root, self.module_id, "Example", "export")
        self.assertEqual((self.source / "old.txt").read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.catalog.read_text(encoding="utf-8"), "{}")

    def test_refuses_case_insensitive_source_name_collision(self):
        self.duplicate_item = True
        with patch("cicd.release.fabric_api.fabric_api", self.api), patch("cicd.release.fabric_api.time.sleep"):
            with self.assertRaisesRegex(FolderExportError, "Duplicate source folder"):
                export_folder(self.root, self.module_id, "Example", "export")
        self.assertFalse(self.source.exists())
        self.assertFalse(self.catalog.exists())
