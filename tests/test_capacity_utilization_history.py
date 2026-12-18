import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from cicd.release.compose_release import compose_release


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/modules/capacity-utilization-history"
ADMIN = ROOT / "src/modules/admin-monitoring"
PIPELINE = "Load_Capacity_Metrics_E2E.DataPipeline"
PIPELINE_ID = "1ece8f23-c454-3431-b8d5-3771b680b676"
LAKEHOUSE_ID = "169b8e49-1247-331d-a665-aaa4afed18cc"
WORKSPACE_ID = "66db2b7f-f5d7-34ab-b4ef-640bd59a9b38"
CONFIG = "FOS_Capacity_Utilization_Config"
LEGACY_CONFIG = "FOS_Admin_Monitoring_Config"
NOTEBOOKS = {
    "01_Transfer_CapacityMetricData_Timepoints_Unit.Notebook": (
        "566de09d-e22b-344c-abce-926d9711a9ee",
        "capacity_metrics_by_timepoint",
    ),
    "02_Transfer_CapacityMetricData_ItemKind_Unit.Notebook": (
        "6fdbea7b-ccc3-3932-8bc9-3e086e2f9002",
        "capacity_metrics_by_item_kind_by_day",
    ),
    "03_Transfer_CapacityMetricData_ItemOperation_Unit.Notebook": (
        "8e0ef3d3-4385-36a6-85ed-0a7aab9b28b9",
        "capacity_metrics_by_item_by_operation_by_day",
    ),
}


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class CapacityUtilizationHistoryTests(unittest.TestCase):
    def test_pipeline_remains_single_and_keeps_original_references(self):
        order = load_json(
            ROOT / "config/modules/capacity-utilization-history/deployment_order.json"
        )
        self.assertEqual(order[-1], {"name": PIPELINE, "fos_id": PIPELINE_ID})
        self.assertEqual(
            order[-4:-1],
            [{"name": name, "fos_id": fid} for name, (fid, _) in NOTEBOOKS.items()],
        )
        properties = load_json(SOURCE / PIPELINE / "pipeline-content.json")["properties"]
        activities = properties["activities"]
        self.assertEqual(len(activities), len(NOTEBOOKS))
        for index, (activity, (fid, _)) in enumerate(zip(activities, NOTEBOOKS.values())):
            self.assertEqual(activity["type"], "TridentNotebook")
            self.assertEqual(activity["typeProperties"]["notebookId"], fid)
            self.assertEqual(activity["typeProperties"]["workspaceId"], WORKSPACE_ID)
            self.assertEqual(
                activity["dependsOn"],
                [{"activity": activities[index - 1]["name"], "dependencyConditions": ["Succeeded"]}]
                if index else [],
            )
        units = {PIPELINE, *NOTEBOOKS}
        self.assertTrue(units.isdisjoint(p.name for p in ADMIN.iterdir()))
        self.assertFalse(any((SOURCE / name / ".schedules").exists() for name in units))
        admin_export = yaml.safe_load(
            (ROOT / "cicd/modules/admin-monitoring/item_src_config.yaml").read_text(encoding="utf-8")
        )
        self.assertIn(PIPELINE, admin_export["reference_items"])
        self.assertTrue(units.isdisjoint(admin_export["items"]))

    def test_history_keeps_lakehouse_data_contract(self):
        for name, (_, table) in NOTEBOOKS.items():
            with self.subTest(notebook=name):
                notebook = load_json(SOURCE / name / "notebook-content.ipynb")
                lakehouse = notebook["metadata"]["dependencies"]["lakehouse"]
                self.assertEqual(lakehouse["default_lakehouse"], LAKEHOUSE_ID)
                self.assertEqual(lakehouse["default_lakehouse_workspace_id"], WORKSPACE_ID)
                source = "\n".join("".join(cell["source"]) for cell in notebook["cells"])
                self.assertIn(f'gold_table_name = "{table}"', source)
                self.assertIn(f'FOS_Lakehouse.staging.{table}_silver', source)
                self.assertIn('spark.sql("USE capacity_metrics")', source)
                self.assertIn('Tables/capacity_metrics/{gold_table_name}', source)
        timepoints = load_json(SOURCE / next(iter(NOTEBOOKS)) / "notebook-content.ipynb")
        source = "\n".join("".join(cell["source"]) for cell in timepoints["cells"])
        self.assertLess(
            source.index("CREATE SCHEMA IF NOT EXISTS capacity_metrics"),
            source.index("USE capacity_metrics"),
        )
        self.assertIn("adm.calendar_timepoints", source)

    def test_history_configuration_precedence_and_legacy_fallback(self):
        variables = load_json(SOURCE / f"{CONFIG}.VariableLibrary/variables.json")["variables"]
        self.assertEqual(
            {var["name"]: (var["type"], var["value"]) for var in variables},
            {"metric_workspace": ("String", ""), "metric_dataset": ("String", "")},
        )
        for name in NOTEBOOKS:
            notebook = load_json(SOURCE / name / "notebook-content.ipynb")
            config_source, = [
                "".join(cell["source"])
                for cell in notebook["cells"]
                if f'getLibrary("{CONFIG}")' in "".join(cell["source"])
            ]
            # Run only the pure configuration cell with mocked Fabric libraries, never Spark/DAX.
            for new, legacy, result in (
                (("new_ws", "new_ds"), None, ("new_ws", "new_ds")),
                (("", ""), ("legacy_ws", "legacy_ds"), ("legacy_ws", "legacy_ds")),
                (("partial_ws", ""), ("legacy_ws", "legacy_ds"), None),
                (("", ""), None, None),
            ):
                with self.subTest(notebook=name, new_pair=new, legacy_pair=legacy):
                    libraries = {
                        CONFIG: SimpleNamespace(metric_workspace=new[0], metric_dataset=new[1]),
                    }
                    if legacy:
                        libraries[LEGACY_CONFIG] = SimpleNamespace(
                            metric_workspace=legacy[0], metric_dataset=legacy[1]
                        )
                    get_library = Mock(side_effect=libraries.__getitem__)
                    namespace = {
                        "notebookutils": SimpleNamespace(
                            variableLibrary=SimpleNamespace(getLibrary=get_library)
                        ),
                    }
                    if result:
                        exec(config_source, namespace)
                        self.assertEqual(
                            (namespace["metric_workspace"], namespace["metric_dataset"]), result
                        )
                    else:
                        with self.assertRaisesRegex(ValueError, CONFIG):
                            exec(config_source, namespace)
                    self.assertEqual(
                        [call.args[0] for call in get_library.call_args_list],
                        [CONFIG, LEGACY_CONFIG] if new == ("", "") else [CONFIG],
                    )

    def test_standalone_import_composes_before_admin_without_native_rti(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / "history"
            with_admin = Path(tmp) / "with-admin"
            self.assertEqual(
                compose_release(ROOT, history, "capacity-utilization-history")["modules"],
                ["core", "capacity-utilization-history"],
            )
            compose_release(ROOT, with_admin, "admin-monitoring")
            admin_pipeline = "Load_FOS_Data_E2E.DataPipeline"
            for package in (history, with_admin):
                with self.subTest(package=package.name):
                    order = load_json(package / "config/deployment_order.json")
                    names = [entry["name"] for entry in order]
                    self.assertEqual(names.count(PIPELINE), 1)
                    self.assertLess(names.index(f"{CONFIG}.VariableLibrary"), names.index(PIPELINE))
                    self.assertNotIn("CapacityEvents_Eventstream.Eventstream", names)
                    if package == history:
                        self.assertNotIn(admin_pipeline, names)
                    else:
                        self.assertLess(names.index(PIPELINE), names.index(admin_pipeline))
                    deployment = yaml.safe_load(
                        (package / "config/deployment_config.yaml").read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        set(deployment["lakehouse_schemas"]["FOS_Lakehouse.Lakehouse"]),
                        {"adm", "staging", "config", "capacity_metrics"},
                    )
                    utilization = next(
                        f for f in deployment["folders"] if f["name"] == "Capacity Utilization"
                    )
                    self.assertEqual(
                        utilization["folders"][0]["items"],
                        [f"{CONFIG}.VariableLibrary", *NOTEBOOKS, PIPELINE],
                    )
            root = load_json(with_admin / "src" / admin_pipeline / "pipeline-content.json")
            self.assertEqual(json.dumps(root).count(PIPELINE_ID), 1)
