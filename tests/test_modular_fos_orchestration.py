import json
import tempfile
import unittest
from pathlib import Path

import yaml

from cicd.release.compose_release import compose_release


ROOT = Path(__file__).resolve().parents[1]
DAILY = "Load_FOS_Data_E2E"
CORE = "Load_Core_E2E"
ADMIN = "Load_Admin_Monitoring_E2E"
METRICS = "Load_Capacity_Metrics_E2E"
OPTIMIZATION = "Load_Optimization_Module_E2E"
ADMIN_PARAMETERS = {
    "activity_days_in_scope": {"type": "int", "defaultValue": 2},
    "display_data": {"type": "bool", "defaultValue": False},
}
DISPLAY = {"display_data": "display_data"}
DOMAIN_LIBRARY = "FOS_Admin_Monitoring_Config"
DOMAIN_FLAG = f"{DOMAIN_LIBRARY}_has_tenant_domains"


def pipeline_item(name):
    return f"{name}.DataPipeline"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def folders_for(folders, item, path=()):
    for folder in folders:
        location = (*path, folder["name"])
        if item in folder.get("items", []):
            yield location
        yield from folders_for(folder.get("folders", []), item, location)


class ModularFosOrchestrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.output = Path(temp.name)
        cls.summary = compose_release(ROOT, cls.output, "admin-monitoring", core_api_mode="admin")
        order = read_json(cls.output / "config" / "deployment_order.json")
        cls.order = [entry["name"] for entry in order]
        cls.ids = {entry["name"]: entry["fos_id"] for entry in order}

    def pipeline(self, name):
        return read_json(self.output / "src" / pipeline_item(name) / "pipeline-content.json")["properties"]

    def activities_by_name(self, activities, expected):
        self.assertCountEqual([activity["name"] for activity in activities], expected)
        return {activity["name"]: activity for activity in activities}

    def assert_dependencies(self, activity, names, condition="Completed"):
        self.assertCountEqual(
            activity.get("dependsOn", []),
            [{"activity": name, "dependencyConditions": [condition]} for name in names],
        )

    def assert_reference_before(self, reference, target_item, caller_item):
        self.assertEqual(reference, self.ids[target_item])
        self.assertLess(self.order.index(target_item), self.order.index(caller_item))

    def assert_call(self, caller, activity, target, parameters, *, inactive=False):
        self.assertEqual(activity["type"], "ExecutePipeline")
        self.assertEqual(activity.get("state", "Active"), "Inactive" if inactive else "Active")
        if inactive:
            self.assertEqual(activity["onInactiveMarkAs"], "Succeeded")
        props = activity["typeProperties"]
        self.assertIs(props["waitOnCompletion"], True)
        self.assertEqual(props["pipeline"]["type"], "PipelineReference")
        self.assert_reference_before(
            props["pipeline"]["referenceName"], pipeline_item(target), pipeline_item(caller)
        )
        self.assertEqual(
            props["parameters"],
            {
                name: {"value": f"@pipeline().parameters.{source}", "type": "Expression"}
                for name, source in parameters.items()
            },
        )
        self.assertLessEqual(parameters.keys(), self.pipeline(target)["parameters"].keys())

    def test_daily_graph_keeps_legacy_inputs_and_loads_core_once(self):
        parent = self.pipeline(DAILY)
        self.assertEqual(
            parent["parameters"],
            {
                **ADMIN_PARAMETERS,
                "metric_days_in_scope": {"type": "int", "defaultValue": 2},
                "om_top_n_semantic_models_per_capacity": {"type": "int", "defaultValue": 0},
            },
        )
        calls = {
            "Load_Core": (CORE, (), DISPLAY),
            "Load_Admin_Monitoring": (
                ADMIN, ("Load_Core",), {**DISPLAY, "activity_days_in_scope": "activity_days_in_scope"}
            ),
            "Load_Capacity_Metrics": (
                METRICS, ("Load_Core",), {**DISPLAY, "metric_days_in_scope": "metric_days_in_scope"}
            ),
            OPTIMIZATION: (
                OPTIMIZATION,
                ("Load_Admin_Monitoring", "Load_Capacity_Metrics"),
                {**DISPLAY, "top_n_semantic_models_per_capacity": "om_top_n_semantic_models_per_capacity"},
            ),
        }
        activities = self.activities_by_name(parent["activities"], list(calls))
        for name, (target, dependencies, parameters) in calls.items():
            with self.subTest(activity=name):
                self.assert_dependencies(activities[name], dependencies)
                self.assert_call(DAILY, activities[name], target, parameters, inactive=name == OPTIMIZATION)

        core_calls = {
            "Load Workspaces": ("Load_PBI_Workspaces_E2E", ()),
            "Load Capacities": ("Load_Capacities_E2E", ()),
            "Load Active Items": ("Load_Items_E2E", ("Load Workspaces", "Load Capacities")),
        }
        activities = self.activities_by_name(self.pipeline(CORE)["activities"], list(core_calls))
        for name, (target, dependencies) in core_calls.items():
            with self.subTest(core_activity=name):
                self.assert_dependencies(activities[name], dependencies, condition="Succeeded")
                self.assert_call(CORE, activities[name], target, DISPLAY)

    def test_admin_child_preserves_internal_graph_and_domain_gate(self):
        admin = self.pipeline(ADMIN)
        self.assertEqual(admin["parameters"], ADMIN_PARAMETERS)
        calls = {
            "Load_Capacity_Refreshables": ("Load_Capacity_Refreshables_E2E", ()),
            "Load_Inventory": ("Load_Inventory_E2E", ("Load_Capacity_Refreshables",)),
            "Load_Activities": ("Load_Activities_E2E", ("Load_Inventory",)),
            "Load_Tenant_Settings": ("Load_Tenant_Settings_E2E", ("Load_Activities",)),
            "Load_Delegated_Tenant_Settings_Overrides": (
                "Load_Delegated_Tenant_Settings_Overrides_E2E", ("Load_Tenant_Settings",)
            ),
            "Load_Git_Connections_E2E": (
                "Load_Git_Connections_E2E", ("Load_Delegated_Tenant_Settings_Overrides",)
            ),
            "Load_WidelyShared_OrganizationLinks": (
                "Load_WidelyShared_OrganizationLinks_E2E", ("If has domains",)
            ),
            "Load_WidelyShared_PublishedToWeb": (
                "Load_WidelyShared_PublishedToWeb_E2E", ("Load_WidelyShared_OrganizationLinks",)
            ),
            "Load_Tag_E2E": ("Load_Tags_E2E", ("Load_WidelyShared_PublishedToWeb",)),
        }
        notebooks = {"Generate_Calendar_Table": (), "Check_FOS_Version": ("Generate_Calendar_Table",)}
        activities = self.activities_by_name(admin["activities"], [*calls, *notebooks, "If has domains"])
        for name, (target, dependencies) in calls.items():
            with self.subTest(activity=name):
                parameters = (
                    {**DISPLAY, "fromDateDayAgo": "activity_days_in_scope"} if name == "Load_Activities" else DISPLAY
                )
                self.assert_dependencies(activities[name], dependencies)
                self.assert_call(ADMIN, activities[name], target, parameters)
        for name, dependencies in notebooks.items():
            with self.subTest(notebook=name):
                activity = activities[name]
                self.assert_dependencies(activity, dependencies)
                self.assertEqual(activity["type"], "TridentNotebook")
                self.assertEqual(activity.get("state", "Active"), "Active")
                props = activity["typeProperties"]
                self.assert_reference_before(props["notebookId"], f"{name}.Notebook", pipeline_item(ADMIN))
                self.assertEqual(props["workspaceId"], self.ids["FOS.Workspace"])

        gate = activities["If has domains"]
        self.assert_dependencies(gate, ("Load_Git_Connections_E2E",))
        self.assertEqual(gate["type"], "IfCondition")
        self.assertEqual(gate.get("state", "Active"), "Active")
        self.assertEqual(
            admin["libraryVariables"],
            {DOMAIN_FLAG: {"type": "Bool", "variableName": "has_tenant_domains", "libraryName": DOMAIN_LIBRARY}},
        )
        library_item = f"{DOMAIN_LIBRARY}.VariableLibrary"
        self.assertTrue((self.output / "src" / library_item / "variables.json").is_file())
        self.assertLess(self.order.index(library_item), self.order.index(pipeline_item(ADMIN)))
        props = gate["typeProperties"]
        self.assertEqual(
            props["expression"],
            {"value": f"@if(pipeline().libraryVariables.{DOMAIN_FLAG}, 1, 0)", "type": "Expression"},
        )
        self.assertEqual(props.get("ifFalseActivities", []), [])
        domains = self.activities_by_name(props["ifTrueActivities"], ["Load_Domains"])["Load_Domains"]
        self.assert_dependencies(domains, ())
        self.assert_call(ADMIN, domains, "Load_Domains_E2E", DISPLAY)

    def test_composed_module_ownership_and_daily_entry_point(self):
        self.assertEqual(self.summary["modules"], ["core", "capacity-utilization-history", "admin-monitoring"])
        folders = read_yaml(self.output / "config" / "deployment_config.yaml")["folders"]
        expected = {
            CORE: ("core", "Core"),
            METRICS: ("capacity-utilization-history", "Capacity Utilization"),
            ADMIN: ("admin-monitoring", "Admin Monitoring"),
            OPTIMIZATION: ("admin-monitoring", "Admin Monitoring"),
            DAILY: ("admin-monitoring", None),
        }
        exports = {
            module: read_yaml(ROOT / "cicd" / "modules" / module / "item_src_config.yaml")
            for module in self.summary["modules"]
        }
        for name, (owner, folder_root) in expected.items():
            with self.subTest(pipeline=name):
                item = pipeline_item(name)
                self.assertEqual(self.order.count(item), 1)
                self.assertTrue((ROOT / "src" / "modules" / owner / item / "pipeline-content.json").is_file())
                self.assertEqual([module for module, export in exports.items() if item in export["items"]], [owner])
                placements = list(folders_for(folders, item))
                if folder_root is not None:
                    self.assertEqual([path[0] for path in placements], [folder_root])

        references = exports["admin-monitoring"]["reference_items"]
        self.assertLessEqual({pipeline_item(CORE), pipeline_item(METRICS)}, set(references))
        self.assertTrue({pipeline_item(ADMIN), pipeline_item(DAILY)}.isdisjoint(references))
        schedules = read_json(self.output / "src" / pipeline_item(DAILY) / ".schedules")["schedules"]
        self.assertTrue(
            any(
                schedule["enabled"] and schedule["jobType"] == "Execute" and schedule["configuration"]["type"] == "Daily"
                for schedule in schedules
            )
        )
        self.assertFalse((self.output / "src" / pipeline_item(ADMIN) / ".schedules").exists())
