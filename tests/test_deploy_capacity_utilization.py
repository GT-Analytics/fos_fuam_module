import base64
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from cicd.release.deploy_capacity_utilization import deploy, read_payload


ROOT = Path(__file__).resolve().parents[1]


class CapacityUtilizationImportTests(unittest.TestCase):
    def test_import_uses_target_bindings_without_importing_schedules(self):
        ids = {key: str(UUID(int=index)) for index, key in enumerate(
            ("workspace", "capacity", "Eventhouse", "KQLDatabase", "Eventstream", "Notebook", "DataPipeline", "KQLDashboard"), 1
        )}
        workspace = f"workspaces/{ids['workspace']}"
        db_uri = "https://target.kusto.fabric.microsoft.com"
        folder_id = str(UUID(int=20))
        creates = []
        requests = {}

        def api(endpoint, method="get", *, body=None):
            if method == "get":
                self.assertEqual(endpoint, f"{workspace}/kqlDatabases/{ids['KQLDatabase']}")
                return {"status_code": 200, "text": {
                    "displayName": "Capacity_Utilization", "properties": {"queryServiceUri": db_uri},
                }}
            if endpoint == f"{workspace}/folders":
                self.assertEqual(body, {"displayName": "Capacity Utilization"})
                return {"status_code": 201, "text": {"id": folder_id}}
            payload = body["definition"]
            parts = {part["path"]: base64.b64decode(part["payload"]) for part in payload["parts"]}
            self.assertNotIn(".schedules", parts)
            if endpoint.endswith("/updateDefinition"):
                requests["update-db"] = parts
                return {"status_code": 200, "text": "(Empty)"}
            kind = body.get("type") or "KQLDatabase"
            creates.append(kind)
            requests[kind] = parts
            if kind == "KQLDatabase":
                self.assertNotIn("folderId", body)
            else:
                self.assertEqual(body["folderId"], folder_id)
            if kind == "Notebook":
                self.assertEqual(payload["format"], "fabricGitSource")
            return {"status_code": 201, "text": {"id": ids[kind]}}

        lists = {
            "workspaces": [{"id": ids["workspace"], "capacityId": ids["capacity"], "displayName": "Target"}],
            f"{workspace}/folders": [],
            f"{workspace}/items": [],
            f"{workspace}/kqlDatabases": [],
        }
        with patch("cicd.release.deploy_capacity_utilization.fabric_api", side_effect=api), patch(
            "cicd.release.deploy_capacity_utilization.list_records", side_effect=lambda endpoint, params=None: lists[endpoint]
        ):
            deploy(ROOT, "Target")

        self.assertEqual(creates, ["Eventhouse", "KQLDatabase", "Eventstream", "Notebook", "DataPipeline", "KQLDashboard"])
        self.assertEqual(json.loads(requests["KQLDatabase"]["DatabaseProperties.json"])["parentEventhouseItemId"], ids["Eventhouse"])
        stream = json.loads(requests["Eventstream"]["eventstream.json"])
        self.assertEqual(len(stream["sources"]), 2)
        self.assertEqual({source["properties"]["capacityId"] for source in stream["sources"]}, {ids["capacity"]})
        self.assertEqual({node["name"] for node in stream["streams"][0]["inputNodes"]}, {source["name"] for source in stream["sources"]})
        eventhouse = next(d["properties"] for d in stream["destinations"] if d["type"] == "Eventhouse")
        self.assertEqual((eventhouse["workspaceId"], eventhouse["itemId"]), (ids["workspace"], ids["KQLDatabase"]))
        pipeline = json.loads(requests["DataPipeline"]["pipeline-content.json"])
        activity = pipeline["properties"]["activities"][0]["typeProperties"]
        self.assertEqual((activity["workspaceId"], activity["notebookId"]), (ids["workspace"], ids["Notebook"]))
        dashboard = json.loads(requests["KQLDashboard"]["RealTimeDashboard.json"])["dataSources"][0]
        self.assertEqual((dashboard["clusterUri"], dashboard["database"]), (db_uri, "Capacity_Utilization"))
        queryset = json.loads(requests["update-db"]["EmbeddedRealTimeQueryset.json"])["queryset"]
        self.assertEqual({source["databaseItemId"] for source in queryset["dataSources"]}, {ids["KQLDatabase"]})

    def test_redeploy_moves_existing_items_and_leaves_the_database_under_its_eventhouse(self):
        source = read_payload(ROOT)
        workspace_id, capacity_id, folder_id = (str(UUID(int=i)) for i in range(1, 4))
        workspace = f"workspaces/{workspace_id}"
        records = {
            kind: {"id": str(UUID(int=i)), "type": kind, "displayName": item["displayName"]}
            for i, (kind, (item, _)) in enumerate(source.items(), 4)
        }
        records["Notebook"]["folderId"] = folder_id
        database = records["KQLDatabase"]
        database["properties"] = {
            "parentEventhouseItemId": records["Eventhouse"]["id"],
            "queryServiceUri": "https://target.kusto.fabric.microsoft.com",
        }
        lists = {
            "workspaces": [{"id": workspace_id, "capacityId": capacity_id, "displayName": "Target"}],
            f"{workspace}/folders": [
                {"displayName": "Capacity Utilization", "id": folder_id},
                {"displayName": "Capacity Utilization", "id": str(UUID(int=30)), "parentFolderId": folder_id},
            ],
            f"{workspace}/items": [
                *records.values(), {"type": "Notebook", "displayName": "Unrelated", "id": str(UUID(int=31))},
            ],
            f"{workspace}/kqlDatabases": [database],
        }
        moves = []
        updates = []

        def list_api(endpoint, params=None):
            if endpoint == f"{workspace}/items":
                self.assertEqual(params, {"recursive": "true"})
            return lists[endpoint]

        def api(endpoint, method="get", *, body=None):
            if endpoint.endswith("/move") and method == "post":
                self.assertEqual(body, {"targetFolderId": folder_id})
                moves.append(endpoint.split("/")[-2])
            elif endpoint.endswith("/updateDefinition") and method == "post":
                updates.append(endpoint.split("/")[-2])
            else:
                self.assertEqual((method, endpoint), ("get", f"{workspace}/kqlDatabases/{database['id']}"))
            return {"status_code": 200, "text": database}

        with patch("cicd.release.deploy_capacity_utilization.fabric_api", side_effect=api), patch(
            "cicd.release.deploy_capacity_utilization.list_records", side_effect=list_api
        ):
            deploy(ROOT, "Target")

        self.assertCountEqual(
            moves, [records[kind]["id"] for kind in ("Eventhouse", "Eventstream", "DataPipeline", "KQLDashboard")]
        )
        self.assertCountEqual(updates, [item["id"] for item in records.values()])

    def test_database_under_another_eventhouse_is_not_overwritten(self):
        workspace_id, capacity_id, house_id, database_id = (str(UUID(int=i)) for i in range(1, 5))
        workspace = f"workspaces/{workspace_id}"
        lists = {
            "workspaces": [{"id": workspace_id, "capacityId": capacity_id, "displayName": "Target"}],
            f"{workspace}/items": [{"id": house_id, "type": "Eventhouse", "displayName": "FOS_Eventhouse"}],
            f"{workspace}/kqlDatabases": [{"id": database_id, "type": "KQLDatabase",
                "displayName": "Capacity_Utilization", "properties": {"parentEventhouseItemId": str(UUID(int=5))}}],
        }
        with patch("cicd.release.deploy_capacity_utilization.fabric_api") as api, patch(
            "cicd.release.deploy_capacity_utilization.list_records", side_effect=lambda endpoint, params=None: lists[endpoint]
        ):
            with self.assertRaisesRegex(ValueError, "different Eventhouse"):
                deploy(ROOT, "Target")
        api.assert_not_called()
