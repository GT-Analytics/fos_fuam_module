import ast
import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml

from cicd.release.compose_release import CompositionError, compose_release


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_PATH = ROOT / "data" / "modules" / "core" / "fos_core_workspace.py"
runtime = SimpleNamespace(**runpy.run_path(str(RUNTIME_PATH)))


def code_cells(path):
    return [
        "".join(cell.get("source", []))
        for cell in json.loads(path.read_text(encoding="utf-8"))["cells"]
        if cell["cell_type"] == "code"
    ]


def activities(roots):
    for activity in roots:
        yield activity
        props = activity.get("typeProperties", {})
        for key in ("activities", "ifTrueActivities", "ifFalseActivities"):
            yield from activities(props.get(key, []))


class CoreModeDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name)

    def compose(self, mode="workspace", modules="core"):
        return compose_release(ROOT, self.output, modules, core_api_mode=mode)

    def pipeline(self, name):
        return json.loads(
            (self.output / "src" / f"{name}.DataPipeline" / "pipeline-content.json").read_text(encoding="utf-8")
        )["properties"]

    def test_workspace_payload_has_only_core_connection_and_valid_child_references(self):
        summary = self.compose()
        config = yaml.safe_load(
            (self.output / "config" / "deployment_config.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(config["connections"], {"fabric_connection": "fos fabric-service-api workspace"})
        self.assertEqual(
            config["connection_specs"]["fabric_connection"]["base_url"],
            "https://api.fabric.microsoft.com/v1",
        )
        self.assertEqual(config["post_deployment"]["jobs"][0]["parameters"]["core_api_mode"]["value"], "workspace")
        order = json.loads((self.output / "config" / "deployment_order.json").read_text(encoding="utf-8"))
        ids = {entry["fos_id"] for entry in order}
        names = [entry["name"] for entry in order]
        self.assertLess(names.index("Load_Core_Workspace_Items_Page.DataPipeline"), names.index("Load_Items_E2E.DataPipeline"))
        for path in (self.output / "src").glob("*.DataPipeline/pipeline-content.json"):
            pipeline = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("/admin", json.dumps(pipeline))
            for activity in activities(pipeline["properties"]["activities"]):
                props = activity["typeProperties"]
                if activity["type"] == "ExecutePipeline":
                    self.assertIn(props["pipeline"]["referenceName"], ids)
                    self.assertTrue(props["waitOnCompletion"])
                if activity["type"] == "Copy":
                    self.assertIn(props["source"]["datasetSettings"]["externalReferences"]["connection"], ids)
                    self.assertEqual(props["source"]["paginationRules"], {"AbsoluteUrl": "$.continuationUri"})
        self.assertEqual(summary["source_items"], len(list((self.output / "src").iterdir())))

    def test_item_pages_are_sequential_and_failures_cannot_publish_partial_inventory(self):
        self.compose()
        pipeline = self.pipeline("Load_Items_E2E")
        roots = {activity["name"]: activity for activity in pipeline["activities"]}
        self.assertEqual(roots["Refresh workspaces"]["type"], "ExecutePipeline")
        loop = roots["Collect all workspace pages"]["typeProperties"]
        page_activities = {activity["name"]: activity for activity in loop["activities"]}
        self.assertTrue(page_activities["Get workspace page"]["typeProperties"]["firstRowOnly"])
        next_page = page_activities["Next workspace page"]["typeProperties"]["value"]["value"]
        self.assertIn(".continuationUri", next_page)
        self.assertNotIn("uriComponent", next_page)
        self.assertEqual(
            page_activities["Stop failed page"]["dependsOn"][0]["dependencyConditions"],
            ["Failed", "Skipped"],
        )
        self.assertIn("page_failed", loop["expression"]["value"])
        self.assertEqual(
            roots["Transfer Core snapshot"]["dependsOn"],
            [{"activity": "Check collection succeeded", "dependencyConditions": ["Succeeded"]}],
        )
        child = self.pipeline("Load_Core_Workspace_Items_Page")
        foreach = child["activities"][0]["typeProperties"]
        self.assertTrue(foreach["isSequential"])
        self.assertIn("item().id", foreach["activities"][0]["typeProperties"]["source"]["datasetSettings"]["typeProperties"]["relativeUrl"]["value"])
        self.assertEqual(pipeline["variables"]["empty_scope"]["defaultValue"], True)
        self.assertEqual(
            page_activities["Check empty scope"]["typeProperties"]["value"]["value"],
            "@and(variables('empty_scope'),empty(activity('Get workspace page').output.firstRow.value))",
        )

    def test_capacity_details_are_explicitly_opt_in(self):
        self.compose()
        pipeline = self.pipeline("Load_Capacities_E2E")
        self.assertFalse(pipeline["parameters"]["include_capacity_details"]["defaultValue"])
        optional = next(a for a in pipeline["activities"] if a["type"] == "IfCondition")
        self.assertEqual(optional["typeProperties"]["ifFalseActivities"], [])
        self.assertEqual(optional["typeProperties"]["ifTrueActivities"][0]["type"], "Copy")

    def test_core_orchestrator_loads_items_only_after_prerequisites(self):
        for mode, prerequisites in (
            ("admin", {"Load Workspaces", "Load Capacities"}),
            ("workspace", {"Load Capacities"}),
        ):
            with self.subTest(mode=mode):
                self.compose(mode)
                config = yaml.safe_load(
                    (self.output / "config" / "deployment_config.yaml").read_text(encoding="utf-8")
                )
                core_folder = next(folder for folder in config["folders"] if folder["name"] == "Core")
                self.assertIn("Load_Core_E2E.DataPipeline", core_folder["items"])
                order = json.loads((self.output / "config" / "deployment_order.json").read_text(encoding="utf-8"))
                ids = {entry["fos_id"]: index for index, entry in enumerate(order)}
                parent = next(index for index, entry in enumerate(order) if entry["name"] == "Load_Core_E2E.DataPipeline")
                roots = {activity["name"]: activity for activity in self.pipeline("Load_Core_E2E")["activities"]}
                self.assertEqual(set(roots), prerequisites | {"Load Active Items"})
                item_load = roots["Load Active Items"]
                self.assertCountEqual(
                    item_load["dependsOn"],
                    [{"activity": name, "dependencyConditions": ["Succeeded"]} for name in prerequisites],
                )
                for activity in roots.values():
                    props = activity["typeProperties"]
                    self.assertTrue(props["waitOnCompletion"])
                    self.assertLess(ids[props["pipeline"]["referenceName"]], parent)
                    self.assertEqual(props["parameters"]["display_data"]["value"], "@pipeline().parameters.display_data")

    def test_admin_mode_preserves_all_exported_pipelines(self):
        self.compose("admin", "admin-monitoring")
        for source in (ROOT / "src" / "modules" / "core").glob("*.DataPipeline/pipeline-content.json"):
            self.assertEqual(
                source.read_bytes(),
                (self.output / "src" / source.parent.name / source.name).read_bytes(),
            )

    def test_rejects_invalid_modes_and_transitive_admin_dependency(self):
        for mode, modules, message in (
            ("automatic", "core", "must be"),
            ("workspace", "admin-monitoring", "requires"),
            ("workspace", "cost-allocation", "requires"),
        ):
            with self.subTest(mode=mode, modules=modules):
                with self.assertRaisesRegex(CompositionError, message):
                    self.compose(mode, modules)

    def test_environment_selection_is_used_for_airgapped_composition(self):
        with patch.dict(os.environ, {"FOS_CORE_API_MODE": "workspace"}):
            compose_release(ROOT, self.output, "core")
        config = yaml.safe_load(
            (self.output / "config" / "deployment_config.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(config["core_api_mode"], "workspace")

    def test_notebook_dispatch_and_runtime_staging_are_executable(self):
        source = code_cells(ROOT / "scripts" / "Deploy_FOS.ipynb")
        self.assertTrue(any("core_runtime = Path(" in cell for cell in source))
        self.assertTrue(any("core_api_mode=core_api_mode" in cell for cell in source))
        for path in (ROOT / "src" / "modules" / "core").glob("*.Notebook/*.ipynb"):
            cells = code_cells(path)
            code = "\n".join(cells)
            self.assertIn("ensure_collection_mode", code)
            if not path.parent.name.startswith("Init"):
                dispatch = next(cell for cell in cells if 'if core_api_mode == "workspace":' in cell)
                self.assertIn("notebookutils.notebook.exit", dispatch)
                self.assertLess(cells.index(dispatch), next(i for i, cell in enumerate(cells) if "bronze_file_location =" in cell))
            for cell in cells:
                if not cell.lstrip().startswith("%"):
                    ast.parse(cell)

    def test_runtime_staging_surfaces_copy_failure(self):
        cell = next(
            cell for cell in code_cells(ROOT / "scripts" / "Deploy_FOS.ipynb")
            if "core_runtime = Path(" in cell
        )
        fs = MagicMock()
        fs.exists.return_value = False
        fs.cp.return_value = False
        namespace = {
            "Path": lambda path: RUNTIME_PATH,
            "post_deployment": {"jobs": [{"item": "Init_FOS_Core_Lakehouse_Tables.Notebook"}]},
            "fos_lakehouse_id": "lakehouse", "table_definitions_path": str(RUNTIME_PATH),
            "target_directory": "target/config", "os": os,
            "notebookutils": SimpleNamespace(fs=fs),
        }
        with self.assertRaisesRegex(RuntimeError, "Failed to stage"):
            exec(cell, namespace)
        fs.cp.return_value = True
        exec(cell, namespace)
        self.assertEqual(fs.cp.call_args.args[1], "target/config/fos_core_workspace.py")

    def test_airgapped_capacity_utilization_selection_composes_history(self):
        release_dir = ROOT / "cicd" / "release"
        with (
            patch.object(sys, "path", [str(release_dir), *sys.path]),
            patch.dict(os.environ, {"FOS_MODULE_IDS": "capacity-utilization"}),
        ):
            settings = runpy.run_path(str(release_dir / "deploy_fos.py"))
        with tempfile.TemporaryDirectory() as output:
            summary = compose_release(ROOT, output, settings["selected_modules"])
        self.assertEqual(summary["modules"], ["core", "capacity-utilization-history"])

    def test_airgapped_job_passes_mode_with_and_without_git_context(self):
        tree = ast.parse((ROOT / "cicd" / "release" / "deploy_fos.py").read_text(encoding="utf-8"))
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_deploy_notebook")
        for git_context in ({}, {"FOS_CURRENT_BRANCH": "test", "GITHUB_REPOSITORY": "example/fos"}):
            with self.subTest(git_context=git_context), patch.dict(os.environ, git_context, clear=True):
                run = MagicMock()
                namespace = {
                    "os": os, "json": json, "temp_lakehouse_name": "Staging",
                    "trg_workspace_name": "Target", "DEPLOY_NOTEBOOK_ITEM": "Deploy_FOS",
                    "core_api_mode": "workspace", "run_fab_command": run,
                }
                exec(compile(ast.Module(body=[function], type_ignores=[]), "<deploy>", "exec"), namespace)
                namespace["run_deploy_notebook"]()
                payload = json.loads(run.call_args.args[0].split(" -i ", 1)[1])
                self.assertEqual(payload["parameters"]["core_api_mode"], {"type": "String", "value": "workspace"})


class CollectionModeGuardTests(unittest.TestCase):
    def test_rejects_mode_changes_and_legacy_tenant_data(self):
        spark = MagicMock()
        spark.catalog.tableExists.return_value = True
        spark.table.return_value.collect.return_value = [{"mode": "admin"}]
        with self.assertRaisesRegex(ValueError, "cannot be changed"):
            runtime.ensure_collection_mode(spark, "workspace")
        spark.catalog.tableExists.side_effect = lambda name: name.endswith(".workspaces")
        spark.table.return_value.take.return_value = [{"WorkspaceId": "existing"}]
        with self.assertRaisesRegex(ValueError, "empty Core inventory"):
            runtime.ensure_collection_mode(spark, "workspace")
        spark.createDataFrame.assert_not_called()

    def test_rejects_invalid_mode_and_accepts_same_mode(self):
        spark = MagicMock()
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            runtime.ensure_collection_mode(spark, "auto")
        spark.catalog.tableExists.return_value = True
        spark.table.return_value.collect.return_value = [{"mode": "workspace"}]
        runtime.ensure_collection_mode(spark, "workspace")
        spark.createDataFrame.assert_not_called()


@unittest.skipUnless(os.environ.get("FOS_TEST_SPARK") == "1", "Set FOS_TEST_SPARK=1 for local Spark normalization tests")
class WorkspaceNormalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pyspark.sql import SparkSession

        cls.python_environment = patch.dict(os.environ, {
            "PYSPARK_PYTHON": sys.executable, "PYSPARK_DRIVER_PYTHON": sys.executable,
        })
        cls.python_environment.start()
        cls.addClassCleanup(cls.python_environment.stop)
        cls.spark = (
            SparkSession.builder.master("local[1]").appName("fos-core-workspace-tests")
            .config("spark.ui.enabled", "false")
            .config("spark.sql.shuffle.partitions", "1")
            .getOrCreate()
        )
        cls.spark.sparkContext.setLogLevel("ERROR")

    @classmethod
    def tearDownClass(cls):
        cls.spark.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw = Path(self.tmp.name)

    def snapshot(self, filename, values):
        (self.raw / filename).write_text(json.dumps({"value": values}), encoding="utf-8")

    def test_workspace_and_capacity_normalization_with_missing_optional_fields(self):
        self.snapshot("workspaces.json", [
            {"id": "aaa", "displayName": "Team", "type": "Workspace", "capacityId": "bbb"},
            {"id": "ccc", "displayName": "Shared", "type": "Workspace"},
        ])
        rows = runtime.workspace_rows(self.spark, self.raw.as_posix()).orderBy("WorkspaceId").collect()
        self.assertEqual(rows[0]["WorkspaceId"], "AAA")
        self.assertEqual(rows[0]["WorkspaceName"], "Team")
        self.assertIsNone(rows[0]["DomainId"])
        self.assertIsNone(rows[1]["CapacityId"])
        self.assertEqual(
            [row.asDict() for row in runtime.capacity_rows(self.spark, self.raw.as_posix(), False).collect()],
            [{"CapacityId": "BBB"}],
        )

    def test_capacity_details_enrich_without_dropping_workspace_only_capacities(self):
        self.snapshot("workspaces.json", [{"id": "ws", "capacityId": "aaa"}, {"id": "ws2", "capacityId": "bbb"}])
        self.snapshot("capacities.json", [{"id": "aaa", "displayName": "Capacity", "sku": "F4", "region": "West Europe"}])
        rows = runtime.capacity_rows(self.spark, self.raw.as_posix(), True).orderBy("CapacityId").collect()
        self.assertEqual(rows[0]["sku"], "F4")
        self.assertEqual(rows[1]["CapacityId"], "BBB")
        self.assertIsNone(rows[1]["sku"])

    def test_empty_workspaces_and_no_item_files_keep_a_typed_empty_result(self):
        self.snapshot("workspaces.json", [])
        rows = runtime.workspace_rows(self.spark, self.raw.as_posix())
        self.assertEqual(rows.count(), 0)
        self.assertIn("CapacityId", rows.columns)
        self.assertEqual(runtime.capacity_rows(self.spark, self.raw.as_posix(), False).count(), 0)
        items = runtime.item_rows(self.spark, self.raw.as_posix(), True)
        self.assertEqual(items.count(), 0)
        self.assertIn("workspaceId", items.columns)

    def test_multiple_response_pages_are_all_normalized(self):
        (self.raw / "workspaces.json").write_text(json.dumps([
            {"value": [{"id": "aaa", "displayName": "First"}], "continuationUri": "next"},
            {"value": [{"id": "bbb", "displayName": "Second"}]},
        ]), encoding="utf-8")
        self.assertEqual(
            [row["WorkspaceId"] for row in runtime.workspace_rows(self.spark, self.raw.as_posix()).orderBy("WorkspaceId").collect()],
            ["AAA", "BBB"],
        )

    def test_item_names_capacity_join_and_workspace_validation(self):
        class FileReader:
            def __init__(self, reader):
                self.reader = reader

            def schema(self, schema):
                self.reader = self.reader.schema(schema)
                return self

            def option(self, *args):
                self.reader = self.reader.option(*args)
                return self

            def json(self, path):
                # Windows local Hadoop has no native glob support; Fabric does.
                files = sorted(Path(path).parent.glob(Path(path).name))
                return self.reader.json([file.as_posix() for file in files])

        ws = "aaaaaaaa-0000-4000-8000-000000000001"
        self.snapshot(ws + ".json", [{"id": "item", "displayName": "Notebook", "type": "Notebook", "workspaceId": ws}])
        workspaces = self.spark.sql(f"SELECT '{ws.upper()}' AS WorkspaceId, 'CAP' AS CapacityId")
        adapter = SimpleNamespace(read=FileReader(self.spark.read), table=lambda name: workspaces)
        row = runtime.item_rows(adapter, self.raw.as_posix(), False).first()
        self.assertEqual(row["name"], "Notebook")
        self.assertEqual(row["workspaceId"], ws.upper())
        self.assertEqual(row["capacityId"], "CAP")
        self.snapshot(ws + ".json", [{"id": "item", "workspaceId": "other"}])
        with self.assertRaisesRegex(ValueError, "does not match"):
            runtime.item_rows(adapter, self.raw.as_posix(), False)

    def test_malformed_envelopes_fail_instead_of_becoming_empty_inventory(self):
        (self.raw / "workspaces.json").write_text('{"unexpected":[]}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no value array"):
            runtime.workspace_rows(self.spark, self.raw.as_posix())

    def test_merge_fills_missing_fields_and_never_treats_invisibility_as_deletion(self):
        from pyspark.sql import functions as F

        delta = MagicMock()
        chain = delta.forName.return_value.alias.return_value.merge.return_value
        chain.whenMatchedUpdate.return_value = chain
        chain.whenNotMatchedInsertAll.return_value = chain
        target = self.spark.sql("SELECT 'id' AS id, 'name' AS name, 'old' AS description, false AS fos_deleted, current_timestamp() AS fos_modified_at")
        adapter = SimpleNamespace(table=lambda name: target)
        rows = self.spark.sql("SELECT 'ID' AS id, 'new' AS name")
        with patch.dict("sys.modules", {"delta.tables": SimpleNamespace(DeltaTable=delta)}):
            self.assertEqual(runtime.merge_inventory(adapter, "active_items", rows, "id"), 1)
        merged = delta.forName.return_value.alias.return_value.merge.call_args.args[0]
        row = merged.select("id", "name", "description", "fos_deleted").first()
        self.assertEqual(tuple(row), ("ID", "new", None, False))
        self.assertNotIn("description", chain.whenMatchedUpdate.call_args.kwargs["set"])
        chain.whenNotMatchedBySourceUpdate.assert_not_called()
        chain.whenNotMatchedBySourceDelete.assert_not_called()
        with patch.dict("sys.modules", {"delta.tables": SimpleNamespace(DeltaTable=delta)}):
            with self.assertRaisesRegex(ValueError, "null id"):
                runtime.merge_inventory(adapter, "active_items", rows.withColumn("id", F.lit(None)), "id")


if __name__ == "__main__":
    unittest.main()
