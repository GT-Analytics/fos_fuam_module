import ast
import base64
import json
import os
import shlex
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID
from zipfile import ZipFile

import yaml

from cicd.release.compose_release import compose_release
from cicd.release.deploy_capacity_utilization import bind_notebook, definition, deploy, prepare_payload, read_payload


ROOT = Path(__file__).resolve().parents[1]


def notebook_sources():
    notebook = json.loads((ROOT / "scripts" / "Deploy_FOS.ipynb").read_text(encoding="utf-8"))
    return ["".join(cell["source"]) for cell in notebook["cells"] if cell["cell_type"] == "code"]


class CapacityEventstreamUpdateTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "src" / "modules" / "capacity-utilization"
        notebook = json.loads(
            (path / "Capacity Events Update Eventstream.Notebook" / "notebook-content.ipynb")
            .read_text(encoding="utf-8")
        )
        cell = next(
            "".join(cell["source"]) for cell in notebook["cells"]
            if "def update_capcity_events_eventstream(" in "".join(cell["source"])
        )
        self.content = json.loads(
            (path / "CapacityEvents_Eventstream.Eventstream" / "eventstream.json")
            .read_text(encoding="utf-8")
        )
        self.rows = [
            {"Id": str(UUID(int=100)), "Display Name": "New Capacity", "Sku": "F4"},
            {"Id": str(UUID(int=101)), "Display Name": "Other_Capacity", "Sku": "F8"},
        ]
        capacities = Mock()
        capacities.query.return_value = capacities
        capacities.iterrows.side_effect = lambda: iter(enumerate(self.rows))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.property_file = Path(temp.name) / "eventstream.json"
        self.api = Mock()
        self.target = {
            "json": json, "uuid": uuid,
            "os": SimpleNamespace(path=os.path, makedirs=Mock()),
            "shutil": SimpleNamespace(rmtree=Mock()),
            "fabric": SimpleNamespace(list_capacities=lambda: capacities),
            "open": lambda _, *args, **kwargs: open(self.property_file, *args, **kwargs),
        }
        exec(compile(cell, "<eventstream updater>", "exec"), self.target)
        self.target["run_fab_command"] = self.api

    def update(self, content):
        self.property_file.write_text(json.dumps(content), encoding="utf-8")
        self.target["update_capcity_events_eventstream"]("Target")
        return json.loads(self.property_file.read_text(encoding="utf-8"))

    def assert_connections(self, content):
        expected = [source["name"] for source in content["sources"]]
        self.assertEqual(len(expected), 2 * len(self.rows))
        self.assertEqual(len(set(expected)), len(expected))
        stream = next(s for s in content["streams"] if s["type"] == "DefaultStream")
        self.assertEqual(stream["inputNodes"], [{"name": name} for name in expected])
        self.assertEqual(content["destinations"], self.content["destinations"])

    def test_new_sources_connect_both_event_types_and_rerun_preserves_sources(self):
        updated = self.update(self.content)
        self.assert_connections(updated)
        self.assertEqual(
            [source["name"] for source in updated["sources"]],
            ["NewCapacity-F4", "NewCapacity-F4-operation",
             "OtherCapacity-F8", "OtherCapacity-F8-operation"],
        )
        self.assertEqual(self.update(updated), updated)

    def test_mixed_existing_and_new_sources_refresh_names_but_keep_ids(self):
        existing = self.content["sources"][0]
        self.rows[0]["Id"] = existing["properties"]["capacityId"]
        updated = self.update(self.content)
        self.assert_connections(updated)
        self.assertEqual(updated["sources"][0], {**existing, "name": "NewCapacity-F4"})

    def test_unchanged_remote_definition_is_reported_as_failure(self):
        def command(command):
            if command.startswith("export") and self.api.call_count == 3:
                self.property_file.write_text(json.dumps(self.content), encoding="utf-8")

        self.api.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "not persisted"):
            self.update(self.content)

    def test_export_and_import_failures_are_not_suppressed(self):
        for failing_call in (0, 1):
            with self.subTest(failing_call=failing_call):
                def command(*args, silently_continue=False, **kwargs):
                    if self.api.call_count - 1 == failing_call and not silently_continue:
                        raise RuntimeError("CLI failed")

                self.api.reset_mock()
                self.api.side_effect = command
                with self.assertRaisesRegex(RuntimeError, "CLI failed"):
                    self.update(self.content)
                self.assertEqual(self.api.call_count, failing_call + 1)


class CapacityUtilizationRoundTripTests(unittest.TestCase):
    def setUp(self):
        config = ROOT / "config" / "modules" / "capacity-utilization"
        self.inventory = json.loads((config / "inventory.json").read_text(encoding="utf-8"))
        self.order = [
            entry for entry in json.loads((config / "deployment_order.json").read_text(encoding="utf-8"))
            if entry["name"] != "FOS.Workspace"
        ]
        self.parts = {}
        for item in self.inventory["items"]:
            folder = ROOT / "src" / "modules" / "capacity-utilization" / item["definition"]
            self.parts[item["definition"]] = {
                path.relative_to(folder).as_posix(): path.read_bytes()
                for path in folder.rglob("*") if path.is_file()
            }

    def prepare(self):
        return prepare_payload(self.inventory, self.order, lambda name: dict(self.parts[name]))

    def test_deploy_then_reexport_accepts_named_dashboard_without_artifact_id(self):
        exported = {}
        ids = {kind: str(UUID(int=index)) for index, kind in enumerate(
            ("Eventhouse", "KQLDatabase", "Eventstream", "Notebook", "DataPipeline", "KQLDashboard"), 10
        )}
        workspace_id = str(UUID(int=100))
        workspace = f"workspaces/{workspace_id}"
        database_name = "Capacity_Utilization"

        def api(endpoint):
            if endpoint == workspace:
                body = {"displayName": "Target", "capacityId": str(UUID(int=101))}
            else:
                self.assertEqual(endpoint, f"{workspace}/kqlDatabases/{ids['KQLDatabase']}")
                body = {"displayName": database_name,
                        "properties": {"queryServiceUri": "https://target.kusto.fabric.microsoft.com"}}
            return {"status_code": 200, "text": body}

        def submit(endpoint, body, *, create=False):
            exported["KQLDatabase"] = {
                part["path"]: base64.b64decode(part["payload"])
                for part in body["definition"]["parts"]
            }
            return ids["KQLDatabase"] if create else None

        def import_item(workspace, item, parts, records):
            exported[item["type"]] = dict(parts)
            return ids[item["type"]]

        with patch("cicd.release.deploy_capacity_utilization.fabric_api", side_effect=api), patch(
            "cicd.release.deploy_capacity_utilization.list_records", side_effect=lambda endpoint: [
                {"id": str(UUID(int=102)), "type": "Lakehouse", "displayName": "FOS_Lakehouse"}
            ] if endpoint.endswith("/items") else []
        ), patch("cicd.release.deploy_capacity_utilization.submit", side_effect=submit), patch(
            "cicd.release.deploy_capacity_utilization.import_item", side_effect=import_item
        ):
            deploy(workspace_id, self.inventory, self.order, lambda name: dict(self.parts[name]))

        self.parts = {}
        for item in self.inventory["items"]:
            old_name = item["definition"]
            item["id"] = ids[item["type"]]
            if item["type"] == "KQLDatabase":
                item["displayName"] = database_name
            item["definition"] = f"{item['displayName']}.{item['type']}"
            self.parts[item["definition"]] = exported[item["type"]]
            for entry in self.order:
                if entry["name"] == old_name:
                    entry["name"] = item["definition"]
        result = self.prepare()
        self.assertEqual(result[2]["database"], database_name)
        self.assertNotIn("databaseArtifactId", result[2])

    def test_original_id_based_dashboard_still_validates(self):
        self.prepare()

    def test_unrelated_named_database_is_rejected(self):
        item = next(item for item in self.inventory["items"] if item["type"] == "KQLDashboard")
        parts = self.parts[item["definition"]]
        dashboard = json.loads(parts["RealTimeDashboard.json"])
        dashboard["dataSources"][0] = {
            "kind": "manual-kusto", "database": "UnrelatedDatabase",
        }
        parts["RealTimeDashboard.json"] = json.dumps(dashboard).encode("utf-8")
        with self.assertRaisesRegex(ValueError, "Dashboard does not reference"):
            self.prepare()

    def test_named_dashboard_does_not_allow_external_saved_query_database(self):
        database = next(item for item in self.inventory["items"] if item["type"] == "KQLDatabase")
        dashboard_item = next(item for item in self.inventory["items"] if item["type"] == "KQLDashboard")
        dashboard_parts = self.parts[dashboard_item["definition"]]
        dashboard = json.loads(dashboard_parts["RealTimeDashboard.json"])
        dashboard["dataSources"][0] = {
            "kind": "manual-kusto", "database": database["displayName"],
        }
        dashboard_parts["RealTimeDashboard.json"] = json.dumps(dashboard).encode("utf-8")
        database_parts = self.parts[database["definition"]]
        queryset = json.loads(database_parts["EmbeddedRealTimeQueryset.json"])
        for source in queryset["queryset"]["dataSources"]:
            source["databaseItemId"] = str(UUID(int=999))
        database_parts["EmbeddedRealTimeQueryset.json"] = json.dumps(queryset).encode("utf-8")
        with self.assertRaisesRegex(ValueError, "embedded KQL query set uses an external database"):
            self.prepare()


class NotebookLakehouseBindingTests(unittest.TestCase):
    def test_both_formats_replace_source_attachment_and_preserve_other_dependencies(self):
        metadata = {
            "kernel_info": {"name": "jupyter"},
            "dependencies": {
                "environment": {"environmentId": "keep"},
                "lakehouse": {
                    "default_lakehouse": "old-lakehouse",
                    "default_lakehouse_workspace_id": "old-workspace",
                    "known_lakehouses": [{"id": "old-lakehouse"}, {"id": "other-old-lakehouse"}],
                },
            },
        }
        source = "# Fabric notebook source\n# METADATA ********************\n"
        source += "".join(f"# META {line}\n" for line in json.dumps(metadata, indent=2).splitlines())
        cell = "\n# CELL ********************\nprint('unchanged')\n"
        for name, content in (
            ("notebook-content.ipynb", json.dumps({"metadata": metadata, "cells": []}).encode()),
            ("notebook-content.py", (source + cell).encode()),
        ):
            with self.subTest(format=name):
                parts = {name: content}
                bind_notebook(parts, "target-workspace", "target-lakehouse")
                if name.endswith(".ipynb"):
                    result = json.loads(parts[name])["metadata"]
                else:
                    text = parts[name].decode()
                    self.assertTrue(text.endswith(cell))
                    result = json.loads("".join(
                        line.removeprefix("# META ") for line in text.splitlines()
                        if line.startswith("# META ")
                    ))
                self.assertEqual(result["kernel_info"], metadata["kernel_info"])
                self.assertEqual(result["dependencies"]["environment"], {"environmentId": "keep"})
                self.assertEqual(result["dependencies"]["lakehouse"], {
                    "default_lakehouse": "target-lakehouse",
                    "default_lakehouse_name": "FOS_Lakehouse",
                    "default_lakehouse_workspace_id": "target-workspace",
                    "known_lakehouses": [{"id": "target-lakehouse"}],
                })


class CapacityUtilizationImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.payload = Path(temp.name) / "builtin"
        self.summary = compose_release(ROOT, self.payload, "capacity-utilization")
        self.order = json.loads((self.payload / "config" / "deployment_order.json").read_text(encoding="utf-8"))
        self.entries = [entry for entry in self.order if entry.get("deployment_handler") == "capacity-utilization"]

    def read_parts(self, name):
        folder = self.payload / "src" / name
        return {part.relative_to(folder).as_posix(): part.read_bytes() for part in folder.rglob("*") if part.is_file()}

    def test_default_and_explicit_selections_compose_capacity_utilization(self):
        mixed = self.payload.parent / "mixed"
        modules = ["core", "admin-monitoring", "cost-analysis", "capacity-utilization"]
        selections = (None, "all", "admin-monitoring,cost-analysis,capacity-utilization")

        for index, selection in enumerate(selections):
            with self.subTest(selection=selection):
                output = mixed / str(index)
                self.assertEqual(compose_release(ROOT, output, selection)["modules"], modules)
                order = json.loads((output / "config" / "deployment_order.json").read_text(encoding="utf-8"))
                self.assertEqual(sum(it["name"] == "FOS.Workspace" for it in order), 1)
                self.assertEqual(order[-6:], self.entries)
                self.assertTrue((output / "data" / "fos_rti_deployment" / "__init__.py").is_file())

    def test_workflow_utilization_scope_includes_core_before_utilization(self):
        for filename in ("create-feature-branch.yml", "deploy-fos-from-repo.yml"):
            with self.subTest(workflow=filename):
                path = ROOT / ".github" / "workflows" / filename
                workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
                scope = workflow["on"]["workflow_dispatch"]["inputs"]["module_id"]
                self.assertEqual(scope["type"], "choice")
                self.assertIn("capacity-utilization", scope["options"])
        self.assertEqual(self.summary["modules"], ["core", "capacity-utilization"])
        names = [entry["name"] for entry in self.order]
        self.assertLess(
            names.index("Init_FOS_Core_Lakehouse_Tables.Notebook"),
            names.index(self.entries[0]["name"]),
        )
        self.assertTrue((self.payload / "src" / "Load_FOS_Core_E2E.DataPipeline").is_dir())

    def test_moves_utilization_items_into_folder_with_database_attached_to_eventhouse(self):
        config = yaml.safe_load(
            (self.payload / "config" / "deployment_config.yaml").read_text(encoding="utf-8")
        )
        folders = [folder for folder in config["folders"] if folder["name"] == "Capacity Utilization"]
        self.assertEqual(len(folders), 1)

        items = []
        for index, entry in enumerate(self.entries, 1):
            name, kind = entry["name"].rsplit(".", 1)
            items.append({
                "id": str(UUID(int=index)),
                "displayName": "Capacity_Utilization" if kind == "KQLDatabase" else name,
                "type": kind,
            })
        workspace = f"workspaces/{UUID(int=100)}"
        folder_id = str(UUID(int=101))
        existing_folders = []
        moves = []

        def api(command, *, capture_output):
            args = shlex.split(command)
            if args[1:] == [f"/{workspace}/items"]:
                return json.dumps({"text": {"value": items}})
            if args[1:] == ["-X", "get", f"{workspace}/folders?recursive=true"]:
                return json.dumps({"text": {"value": existing_folders}})
            body = json.loads(args[args.index("-i") + 1])
            if args[1:4] == ["-X", "post", f"{workspace}/folders"]:
                self.assertFalse(existing_folders)
                self.assertEqual(body, {"displayName": "Capacity Utilization"})
                folder = {"id": folder_id, **body}
                existing_folders.append(folder)
                return json.dumps({"text": folder})
            self.assertEqual(args[1:4], ["-X", "post", f"{workspace}/items/bulkmove"])
            moves.append(body)
            return json.dumps({"text": {"value": []}})

        cell = next(source for source in notebook_sources() if "def deploy_folders(" in source)
        target = {
            "config": {"folders": folders}, "trg_workspace_id": workspace.split("/")[1],
            "json": json, "os": os, "run_fab_command": api,
            "print_color": lambda message, _: self.fail(message),
            "notebookutils": SimpleNamespace(credentials=SimpleNamespace(getToken=lambda _: "test-token")),
        }
        with patch.dict(os.environ):
            for _ in range(2):
                exec(compile(cell, "<notebook folder deployment>", "exec"), target)
        self.assertEqual(len(existing_folders), 1)
        expected = {item["id"] for item in items if item["type"] != "KQLDatabase"}
        self.assertEqual(len(moves), 2)
        for move in moves:
            self.assertEqual(move["targetFolderId"], folder_id)
            self.assertCountEqual(move["items"], expected)

    def run_notebook(self, workspace_id, api):
        zip_path = self.payload / "src.zip"
        with ZipFile(zip_path, "w") as archive:
            for entry in self.entries:
                name = entry["name"]
                for part, content in self.read_parts(name).items():
                    archive.writestr(f"src/{name}/{part}", content)

        sources = notebook_sources()
        helpers = ast.parse(next(source for source in sources if "def copy_to_tmp(" in source))
        zip_reader = next(node for node in helpers.body if isinstance(node, ast.FunctionDef) and node.name == "copy_to_tmp")
        target = {
            "base_path": self.payload, "trg_workspace_id": workspace_id, "deployment_order": self.entries,
            "src_workspace_name": "FOS", "source_connections": {}, "mapping_table": [],
            "json": json, "Path": Path, "sys": sys, "os": os, "ZipFile": lambda _: ZipFile(zip_path),
            "notebookutils": SimpleNamespace(credentials=SimpleNamespace(getToken=lambda _: "test-token")),
        }
        exec(compile(ast.Module(body=[zip_reader], type_ignores=[]), "<notebook zip reader>", "exec"), target)
        deploy_cell = next(source for source in sources if "def deploy_capacity_utilization(" in source)
        with patch.dict(sys.modules), patch.dict(os.environ), patch("subprocess.run", side_effect=api):
            exec(compile(deploy_cell, "<notebook deployment>", "exec"), target)
        return target["mapping_table"]

    def test_import_uses_target_bindings_without_importing_schedules(self):
        self.assert_target_bindings()

    def test_update_repairs_existing_notebook_lakehouse_binding(self):
        self.assert_target_bindings(existing_notebook=True)

    def assert_target_bindings(self, existing_notebook=False):
        ids = {key: str(UUID(int=index)) for index, key in enumerate(
            ("workspace", "capacity", "Eventhouse", "KQLDatabase", "Eventstream", "Notebook", "DataPipeline", "KQLDashboard", "Lakehouse"), 1
        )}
        workspace = f"workspaces/{ids['workspace']}"
        db_uri = "https://target.kusto.fabric.microsoft.com"
        creates = []
        requests = {}

        def api(command, *, env, **kwargs):
            self.assertEqual(command[:2], ["fab", "api"])
            self.assertEqual(env["FAB_TOKEN"], "test-token")
            endpoint = command[2]
            method = command[command.index("-X") + 1]
            status, reply = respond(endpoint, method, command)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"status_code": status, "text": reply}))

        def respond(endpoint, method, command):
            if method == "get":
                if endpoint == workspace:
                    return 200, {"displayName": "Target", "capacityId": ids["capacity"]}
                if endpoint == f"{workspace}/items":
                    return 200, {"value": [
                        {"id": ids["Lakehouse"], "type": "Lakehouse", "displayName": "FOS_Lakehouse"}
                    ] + ([
                        {"id": ids["Notebook"], "type": "Notebook",
                         "displayName": "Capacity Events Update Eventstream"}
                    ] if existing_notebook else [])}
                if endpoint == f"{workspace}/kqlDatabases":
                    return 200, {"value": []}
                self.assertEqual(endpoint, f"{workspace}/kqlDatabases/{ids['KQLDatabase']}")
                return 200, {
                    "displayName": "Capacity_Utilization", "properties": {"queryServiceUri": db_uri},
                }
            body = json.loads(Path(command[command.index("-i") + 1]).read_text(encoding="utf-8"))
            payload = body["definition"]
            parts = {part["path"]: base64.b64decode(part["payload"]) for part in payload["parts"]}
            self.assertNotIn(".schedules", parts)
            if endpoint.endswith("/updateDefinition"):
                if endpoint == f"{workspace}/items/{ids['Notebook']}/updateDefinition":
                    requests["Notebook"] = parts
                    return 200, "(Empty)"
                requests["update-db"] = parts
                return 200, "(Empty)"
            kind = body.get("type") or "KQLDatabase"
            creates.append(kind)
            requests[kind] = parts
            if kind == "Notebook":
                self.assertEqual(payload["format"], "ipynb")
            return 201, {"id": ids[kind]}

        self.assertEqual(self.summary["modules"], ["core", "capacity-utilization"])
        mapping = self.run_notebook(ids["workspace"], api)
        self.assertEqual(mapping, [
            {"old_id": entry["fos_id"], "new_id": ids[entry["name"].rsplit(".", 1)[-1]]}
            for entry in self.entries
        ])
        self.assertEqual(creates, [
            kind for kind in ("Eventhouse", "KQLDatabase", "Eventstream", "Notebook", "DataPipeline", "KQLDashboard")
            if kind != "Notebook" or not existing_notebook
        ])
        self.assertEqual(json.loads(requests["KQLDatabase"]["DatabaseProperties.json"])["parentEventhouseItemId"], ids["Eventhouse"])
        stream = json.loads(requests["Eventstream"]["eventstream.json"])
        self.assertEqual(len(stream["sources"]), 2)
        self.assertEqual({source["properties"]["capacityId"] for source in stream["sources"]}, {ids["capacity"]})
        self.assertEqual({node["name"] for node in stream["streams"][0]["inputNodes"]}, {source["name"] for source in stream["sources"]})
        eventhouse = next(d["properties"] for d in stream["destinations"] if d["type"] == "Eventhouse")
        self.assertEqual((eventhouse["workspaceId"], eventhouse["itemId"]), (ids["workspace"], ids["KQLDatabase"]))
        notebook = json.loads(requests["Notebook"]["notebook-content.ipynb"])
        self.assertEqual(notebook["metadata"]["dependencies"]["lakehouse"], {
            "default_lakehouse": ids["Lakehouse"],
            "default_lakehouse_name": "FOS_Lakehouse",
            "default_lakehouse_workspace_id": ids["workspace"],
            "known_lakehouses": [{"id": ids["Lakehouse"]}],
        })
        pipeline = json.loads(requests["DataPipeline"]["pipeline-content.json"])
        activity = pipeline["properties"]["activities"][0]["typeProperties"]
        self.assertEqual((activity["workspaceId"], activity["notebookId"]), (ids["workspace"], ids["Notebook"]))
        dashboard = json.loads(requests["KQLDashboard"]["RealTimeDashboard.json"])["dataSources"][0]
        self.assertEqual((dashboard["clusterUri"], dashboard["database"]), (db_uri, "Capacity_Utilization"))
        queryset = json.loads(requests["update-db"]["EmbeddedRealTimeQueryset.json"])["queryset"]
        self.assertEqual({source["databaseItemId"] for source in queryset["dataSources"]}, {ids["KQLDatabase"]})

    def test_missing_or_ambiguous_lakehouse_fails_before_any_write(self):
        inventory = json.loads((self.payload / "config" / "capacity_utilization_inventory.json").read_text(encoding="utf-8"))
        workspace_id = str(UUID(int=100))
        workspace = f"workspaces/{workspace_id}"
        response = {"status_code": 200, "text": {
            "capacityId": str(UUID(int=101)), "displayName": "Target",
        }}
        for records, error in (
            ([], "Target FOS_Lakehouse was not found"),
            ([{"id": str(UUID(int=i)), "type": "Lakehouse", "displayName": "FOS_Lakehouse"}
              for i in (102, 103)], "Ambiguous target Lakehouse"),
        ):
            with self.subTest(records=records), patch(
                "cicd.release.deploy_capacity_utilization.fabric_api", return_value=response
            ) as api, patch(
                "cicd.release.deploy_capacity_utilization.list_records", return_value=records
            ):
                with self.assertRaisesRegex(ValueError, error):
                    deploy(workspace_id, inventory, self.entries, self.read_parts)
                api.assert_called_once_with(workspace)

    def test_database_under_another_eventhouse_is_not_overwritten(self):
        workspace_id, capacity_id, house_id, database_id = (str(UUID(int=i)) for i in range(1, 5))
        workspace = f"workspaces/{workspace_id}"
        lists = {
            f"{workspace}/items": [
                {"id": house_id, "type": "Eventhouse", "displayName": "FOS_Eventhouse"},
                {"id": str(UUID(int=6)), "type": "Lakehouse", "displayName": "FOS_Lakehouse"},
            ],
            f"{workspace}/kqlDatabases": [{"id": database_id, "type": "KQLDatabase",
                "displayName": "Capacity_Utilization", "properties": {"parentEventhouseItemId": str(UUID(int=5))}}],
        }
        inventory = json.loads((self.payload / "config" / "capacity_utilization_inventory.json").read_text(encoding="utf-8"))
        response = {"status_code": 200, "text": {"capacityId": capacity_id, "displayName": "Target"}}
        with patch("cicd.release.deploy_capacity_utilization.fabric_api", return_value=response) as api, patch(
            "cicd.release.deploy_capacity_utilization.list_records", side_effect=lists.__getitem__
        ):
            with self.assertRaisesRegex(ValueError, "different Eventhouse"):
                deploy(workspace_id, inventory, self.entries, self.read_parts)
        api.assert_called_once_with(workspace)
