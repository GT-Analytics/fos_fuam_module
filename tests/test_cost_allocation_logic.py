"""Tests of the Cost Allocation module: the shipped notebooks run on DuckDB with synthetic data.

All data in this file is synthetic and only exists to prove the allocation logic. It does not
describe any real capacity, workspace, billing or consumption.
"""

import collections
import datetime
import json
import random
import re
import unittest

import yaml
from pathlib import Path

try:
    import duckdb
except ImportError:  # pragma: no cover - the CI installs duckdb
    duckdb = None

from tests.notebook_runner import FakeSpark, NotebookRunner

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE = REPO_ROOT / "src" / "modules" / "cost-allocation"
INIT_NOTEBOOK = MODULE / "Init_Cost_Allocation_Lakehouse_Tables.Notebook" / "notebook-content.ipynb"
LOAD_NOTEBOOK = MODULE / "Load_Cost_Allocation.Notebook" / "notebook-content.ipynb"
FUAM_DEFINITIONS = REPO_ROOT / "data" / "modules"
FCA_MODEL = REPO_ROOT / "src" / "modules" / "cost-analysis" / "Cost_Analysis_Core_SM.SemanticModel" / "definition" / "tables"

# The columns of the FUAM and FCA tables that the load reads. The synthetic tables have exactly these columns;
# test_source_columns_exist_in_the_real_tables checks them against the real definitions.
SOURCE_TABLES = {
    "core.capacities": {
        "CapacityId": "STRING", "displayName": "STRING", "sku": "STRING", "region": "STRING",
        "state": "STRING", "fos_deleted": "BOOLEAN",
    },
    "core.workspaces": {
        "WorkspaceId": "STRING", "WorkspaceName": "STRING", "Type": "STRING", "State": "STRING", "DomainId": "STRING",
    },
    "core.active_items": {
        "id": "STRING", "name": "STRING", "type": "STRING", "workspaceId": "STRING", "fos_deleted": "BOOLEAN",
    },
    "adm.domains_flatten": {"DomainId": "STRING", "MainDomainName": "STRING", "SubDomainName": "STRING"},
    "core.workspace_tags": {"WorkspaceId": "STRING", "tagId": "STRING", "displayName": "STRING"},
    "capacity_metrics.capacity_metrics_by_item_by_operation_by_day": {
        "DateKey": "STRING", "CapacityId": "STRING", "WorkspaceId": "STRING", "ItemId": "STRING",
        "ItemKind": "STRING", "TotalCUs": "DOUBLE",
    },
    "cost.resources": {
        "ResourceKey": "BIGINT", "ResourceId": "STRING", "ResourceName": "STRING", "ResourceType": "STRING",
        "RegionId": "STRING",
    },
    "cost.subscriptions": {"SubscriptionKey": "BIGINT", "SubAccountName": "STRING"},
    "cost.meters": {
        "MeterKey": "BIGINT", "Name": "STRING", "Name_Lower": "STRING", "Main": "STRING", "Included": "STRING",
        "Category": "STRING", "State": "STRING",
    },
    "cost.focus_fabric": {
        "ChargePeriodStart_DateKey": "INT", "ResourceKey": "BIGINT", "SubscriptionKey": "BIGINT", "MeterKey": "BIGINT",
        "BillingCurrency": "STRING", "BillingType": "STRING", "EffectiveCost": "DECIMAL(38,10)", "BilledCost": "DOUBLE",
    },
}

# kind -> (MeterKey, Name, Name_Lower, Main, Included, Category, State).
# The flags are text, as in the real table: Cost Analysis loads Meters.csv without schema inference.
# "autocreated" is what Cost Analysis adds for a meter that its reference does not know: no Name, State "Unknow",
# and an Included flag that it guesses from the BillingType.
METERS = {
    "used": (1, "Power BI Usage CU", None, "FALSE", "TRUE", "Power BI", "GA"),
    "idle": (2, "Compute Pool Capacity Usage CU", None, "TRUE", "TRUE", "Not used CU", "GA"),
    "autoscale": (3, "autoscale for Spark Capacity Usage CU", None, "FALSE", "FALSE", "Spark", "GA"),
    "storage": (4, "OneLake Storage Data Stored", None, "FALSE", "FALSE", "OneLake", "GA"),
    "ondemand": (5, "Copilot OD On-Demand Usage CU", None, "FALSE", "FALSE", "On-Demand Copilot", "Preview"),
    "overage": (6, "Capacity Overage Capacity Usage CU", None, "FALSE", "FALSE", "Capacity Overage", "GA"),
    "autocreated": (7, None, "fabric meter 777 capacity usage cu", "FALSE", "TRUE", "Fabric CU", "Unknow"),
    # an On-Demand meter that an older installation still has in its previous category: only its name tells that it is On-Demand
    "legacy_ondemand": (8, "Fabric OD On-Demand Usage CU", None, "FALSE", "FALSE", "OneLake", "Preview"),
}

CAP_A = "AAAAAAAA-0000-4000-8000-000000000001"
CAP_B = "BBBBBBBB-0000-4000-8000-000000000002"
CAP_OLD = "CCCCCCCC-0000-4000-8000-000000000003"
WS1 = "11111111-1111-4111-8111-111111111111"
WS2 = "22222222-2222-4222-8222-222222222222"
WS3 = "33333333-3333-4333-8333-333333333333"
D1, D2, D3 = 20260101, 20260102, 20260103
TODAY = datetime.date(2026, 1, 10)
# the ARM type of a Fabric capacity; the Cost Analysis data holds the FOCUS display name "Fabric Capacity" in ResourceType instead
FABRIC_ARM_TYPE = "microsoft.fabric/capacities"
# The cell that validates the facts. A test runs the notebook up to this cell, changes the facts and runs the rest.
BEFORE_VALIDATION = "CHECKS = ["


def approx(test, actual, expected, places=6):
    test.assertAlmostEqual(float(actual), float(expected), places=places)


class AllocationWorld:
    """Synthetic FUAM and FCA tables plus helpers that load them and run the notebooks."""

    def __init__(self):
        self.con = duckdb.connect()
        # the lakehouse is a catalog, so DuckDB resolves <schema>.<table> like Fabric does in every context; Fabric also
        # resolves FOS_Lakehouse.<schema>.<table> in a statement, but not inside an expanded view: the notebooks avoid it
        # (test_the_notebooks_never_use_a_three_part_table_name)
        self.con.execute("ATTACH ':memory:' AS FOS_Lakehouse")
        self.con.execute("USE FOS_Lakehouse")
        self.spark = FakeSpark(self.con)
        for schema in ("core", "adm", "capacity_metrics", "cost"):
            self.con.execute(f"CREATE SCHEMA {schema}")
        for table, columns in SOURCE_TABLES.items():
            ddl = ", ".join(f"{name} {datatype}" for name, datatype in columns.items())
            self.con.execute(f"CREATE TABLE {table} ({ddl})")
        for meter_key, name, name_lower, main, included, category, state in METERS.values():
            self.con.execute(
                "INSERT INTO cost.meters VALUES (?, ?, ?, ?, ?, ?, ?)",
                [meter_key, name, name_lower or name.lower(), main, included, category, state],
            )
        self.initialized = False

    # ---- FUAM side
    def fuam_capacity(self, capacity_id, name, sku="F64", region="West Europe", deleted=False):
        self.con.execute("INSERT INTO core.capacities VALUES (?, ?, ?, ?, 'Active', ?)", [capacity_id, name, sku, region, deleted])

    def workspace(self, workspace_id, name, domain_id=None):
        self.con.execute("INSERT INTO core.workspaces VALUES (?, ?, 'Workspace', 'Active', ?)", [workspace_id, name, domain_id])

    def item(self, item_id, name, workspace_id, item_type="Notebook"):
        self.con.execute("INSERT INTO core.active_items VALUES (?, ?, ?, ?, FALSE)", [item_id, name, item_type, workspace_id])

    def consume(self, date_key, capacity_id, workspace_id, item_id, cu, kind="Notebook"):
        self.con.execute(
            "INSERT INTO capacity_metrics.capacity_metrics_by_item_by_operation_by_day VALUES (?, ?, ?, ?, ?, ?)",
            [str(date_key), capacity_id, workspace_id, item_id, kind, cu],
        )

    # ---- FCA side
    def azure_capacity(self, resource_key, name, region_id="westeurope", resource_type=FABRIC_ARM_TYPE, group="rg", focus_type="Fabric Capacity"):
        """An Azure resource of the cost data. focus_type is what the column ResourceType holds for a Fabric capacity:
        the FOCUS display name `Fabric Capacity` (what the real Cost Analysis data has), the ARM type, or nothing.
        The resource id is always an ARM path; a resource of another provider keeps its own type."""
        resource_id = f"/subscriptions/00000000-0000-0000-0000-000000000000/resourcegroups/{group}/providers/{resource_type}/{name}"
        stored_type = focus_type if resource_type == FABRIC_ARM_TYPE else resource_type
        self.con.execute("INSERT INTO cost.resources VALUES (?, ?, ?, ?, ?)", [resource_key, resource_id, name, stored_type, region_id])
        return resource_id

    def subscription(self, key, name):
        self.con.execute("INSERT INTO cost.subscriptions VALUES (?, ?)", [key, name])

    def cost(self, date_key, resource_key, kind, amount, currency="EUR", billed=None, billing_type=None, subscription_key=1):
        meter_key = METERS[kind][0] if kind in METERS else None
        if kind == "pause":
            meter_key, billing_type = METERS["used"][0], "Capacity Pause/Delete Surcharge"
        self.con.execute(
            "INSERT INTO cost.focus_fabric VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [date_key, resource_key, subscription_key, meter_key, currency, billing_type, amount, amount if billed is None else billed],
        )

    # ---- notebooks
    def init(self):
        NotebookRunner(INIT_NOTEBOOK, self.spark).run()
        self.initialized = True

    def load(self, reload_days=0, today=None, **overrides):
        if not self.initialized:
            self.init()
        runner = NotebookRunner(LOAD_NOTEBOOK, self.spark)
        _, exit_value = runner.run(overrides={"reload_days": reload_days, **overrides}, today=today or TODAY)
        return json.loads(exit_value) if exit_value else None

    def rows(self, sql):
        cursor = self.con.execute(sql)
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def scalar(self, sql):
        return self.con.execute(sql).fetchone()[0]

    def checks(self):
        return {r["CheckName"]: r for r in self.rows("SELECT * FROM allocation.validation_results")}


def shared_capacity_world(focus_type="Fabric Capacity"):
    """One capacity, two workspaces, three items, one day: the reference scenario."""
    world = AllocationWorld()
    world.fuam_capacity(CAP_A, "cap-a")
    world.azure_capacity(10, "cap-a", focus_type=focus_type)
    world.subscription(1, "Subscription A")
    world.workspace(WS1, "Finance")
    world.workspace(WS2, "Sales")
    world.item("a1", "Finance notebook", WS1)
    world.item("b1", "Finance model", WS1, "SemanticModel")
    world.item("c1", "Sales warehouse", WS2, "Warehouse")
    world.consume(D1, CAP_A, WS1, "a1", 300)
    world.consume(D1, CAP_A, WS1, "b1", 100)
    world.consume(D1, CAP_A, WS2, "c1", 600)
    world.cost(D1, 10, "used", 100)
    world.cost(D1, 10, "idle", 60)
    return world


class AllocationScenarioTests(unittest.TestCase):
    def setUp(self):
        if duckdb is None:
            self.skipTest("duckdb is not installed")

    def allocated_by(self, world, column):
        rows = world.rows(
            f"SELECT {column} AS k, SUM(AllocatedCost) AS cost, SUM(IdleShareCost) AS idle FROM allocation.fact_item_allocation_daily GROUP BY {column}"
        )
        return {r["k"]: r for r in rows}

    def test_workspaces_sharing_a_capacity_split_the_consumed_cost_by_cu_share(self):
        world = shared_capacity_world()
        summary = world.load()
        self.assertEqual(summary["failed"], [])

        by_workspace = self.allocated_by(world, "WorkspaceId")
        approx(self, by_workspace[WS1]["cost"], 40)
        approx(self, by_workspace[WS2]["cost"], 60)
        by_item = self.allocated_by(world, "ItemId")
        approx(self, by_item["a1"]["cost"], 30)
        approx(self, by_item["b1"]["cost"], 10)
        approx(self, by_item["c1"]["cost"], 60)
        approx(self, world.scalar("SELECT SUM(ConsumptionShare) FROM allocation.fact_item_allocation_daily"), 1)

    def test_idle_capacity_stays_unallocated_but_visible_with_its_share(self):
        world = shared_capacity_world()
        world.load()

        pools = {r["PoolId"]: r for r in world.rows("SELECT * FROM allocation.fact_cost_pool_daily")}
        approx(self, pools["CAPACITY_USED"]["AllocatedCost"], 100)
        approx(self, pools["CAPACITY_USED"]["UnallocatedCost"], 0)
        approx(self, pools["CAPACITY_IDLE"]["AllocatedCost"], 0)
        approx(self, pools["CAPACITY_IDLE"]["UnallocatedCost"], 60)
        self.assertEqual(pools["CAPACITY_IDLE"]["UnallocatedReason"], "POLICY")
        self.assertIsNone(pools["CAPACITY_USED"]["UnallocatedReason"])
        # informational idle share: 60 spread by the same shares
        idle = self.allocated_by(world, "WorkspaceId")
        approx(self, idle[WS1]["idle"], 24)
        approx(self, idle[WS2]["idle"], 36)

    def test_fully_loaded_allocation_when_the_policy_allocates_idle_capacity(self):
        world = shared_capacity_world()
        world.init()
        world.con.execute("UPDATE allocation.config_cost_pool_policy SET Allocatable = TRUE WHERE PoolId = 'CAPACITY_IDLE'")
        summary = world.load()
        self.assertEqual(summary["failed"], [])

        by_workspace = self.allocated_by(world, "WorkspaceId")
        approx(self, by_workspace[WS1]["cost"], 64)
        approx(self, by_workspace[WS2]["cost"], 96)
        approx(self, by_workspace[WS1]["idle"], 0)
        # the whole cost of the capacity is allocated, nothing is left over
        approx(self, world.scalar("SELECT SUM(UnallocatedCost) FROM allocation.fact_cost_pool_daily"), 0)

    def test_billed_cost_reconciles_to_allocated_plus_unallocated(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "storage", 5)
        world.cost(D1, 10, "autoscale", 7)
        world.cost(D1, 10, "ondemand", 3)
        world.cost(D1, 10, "pause", 2)
        world.cost(D1, 10, "overage", 1)
        world.cost(D1, 10, "unknown", 4)
        summary = world.load()
        self.assertEqual(summary["failed"], [])

        source = world.scalar("SELECT SUM(EffectiveCost) FROM cost.focus_fabric")
        pool_total = world.scalar("SELECT SUM(EffectiveCost) FROM allocation.fact_cost_pool_daily")
        allocated = world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_cost_pool_daily")
        unallocated = world.scalar("SELECT SUM(UnallocatedCost) FROM allocation.fact_cost_pool_daily")
        approx(self, pool_total, source)
        approx(self, allocated + unallocated, source)
        approx(self, source, 100 + 60 + 5 + 7 + 3 + 2 + 1 + 4)
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), allocated)

        pools = {r["PoolId"]: float(r["EffectiveCost"]) for r in world.rows("SELECT PoolId, SUM(EffectiveCost) AS EffectiveCost FROM allocation.fact_cost_pool_daily GROUP BY PoolId")}
        self.assertEqual(
            pools,
            {"CAPACITY_USED": 100.0, "CAPACITY_IDLE": 60.0, "STORAGE": 5.0, "AUTOSCALE_OVERAGE": 8.0,
             "ON_DEMAND": 3.0, "PAUSE_SURCHARGE": 2.0, "OTHER": 4.0},
        )
        self.assertEqual(world.checks()["UNCLASSIFIED_METER_COST"]["Status"], "WARN")

    def test_billed_cost_is_kept_next_to_the_effective_cost(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "used", 0, billed=500)  # reservation purchase: cash cost, no effective cost
        world.load()
        approx(self, world.scalar("SELECT SUM(BilledCost) FROM allocation.fact_cost_pool_daily"), 100 + 60 + 500)
        approx(self, world.scalar("SELECT SUM(EffectiveCost) FROM allocation.fact_cost_pool_daily"), 160)

    def test_day_without_consumption_leaves_the_allocatable_cost_unallocated(self):
        world = shared_capacity_world()
        world.cost(D2, 10, "used", 80)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("COST_WITHOUT_CONSUMPTION_DATA", summary["warnings"])

        row = world.rows("SELECT * FROM allocation.fact_cost_pool_daily WHERE DateKey = 20260102")[0]
        approx(self, row["AllocatedCost"], 0)
        approx(self, row["UnallocatedCost"], 80)
        self.assertEqual(row["UnallocatedReason"], "NO_CONSUMPTION")
        self.assertEqual(world.scalar("SELECT COUNT(*) FROM allocation.fact_item_allocation_daily WHERE DateKey = 20260102"), 0)

    def test_consumption_without_cost_is_shown_with_no_allocated_cost(self):
        world = shared_capacity_world()
        world.consume(D3, CAP_A, WS1, "a1", 50)
        world.load()
        rows = world.rows("SELECT * FROM allocation.fact_item_allocation_daily WHERE DateKey = 20260103")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["CostStatus"], "NO_COST")
        approx(self, rows[0]["AllocatedCost"], 0)
        approx(self, rows[0]["ConsumptionShare"], 1)
        self.assertEqual(world.checks()["CONSUMPTION_WITHOUT_COST"]["Status"], "INFO")

    def test_capacities_without_counterpart_are_flagged_not_estimated(self):
        world = shared_capacity_world()
        world.azure_capacity(11, "cap-azure-only")  # billed by Azure, not monitored by FUAM
        world.cost(D1, 11, "used", 40)
        world.fuam_capacity(CAP_B, "cap-trial", sku="FT1")  # trial capacity: no Azure resource
        world.consume(D1, CAP_B, WS3, "t1", 500)
        reservation = world.azure_capacity(12, "reservation-order", resource_type="microsoft.capacity/reservationorders")
        self.assertTrue(reservation)
        world.cost(D1, 12, "used", 9)

        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("COST_OF_UNMAPPED_CAPACITIES", summary["warnings"])

        dim = {r["CapacityKey"]: r for r in world.rows("SELECT * FROM allocation.dim_capacity")}
        self.assertEqual(dim["R:10"]["MatchStatus"], "MATCHED")
        self.assertEqual(dim["R:11"]["MatchStatus"], "FCA_ONLY")
        self.assertEqual(dim["R:12"]["MatchStatus"], "NOT_A_CAPACITY")
        self.assertEqual(dim[f"C:{CAP_B}"]["MatchStatus"], "NO_COST_SOURCE")
        self.assertIn("trial", dim[f"C:{CAP_B}"]["Note"])

        reasons = {r["CapacityKey"]: r["UnallocatedReason"] for r in world.rows("SELECT * FROM allocation.fact_cost_pool_daily WHERE PoolId = 'CAPACITY_USED'")}
        self.assertEqual(reasons["R:11"], "UNMAPPED_CAPACITY")
        self.assertEqual(reasons["R:12"], "NON_CAPACITY_RESOURCE")
        self.assertIsNone(reasons["R:10"])
        trial = world.rows(f"SELECT * FROM allocation.fact_item_allocation_daily WHERE CapacityKey = 'C:{CAP_B}'")[0]
        self.assertEqual(trial["CostStatus"], "UNMAPPED_CAPACITY")
        approx(self, trial["AllocatedCost"], 0)

    def test_ambiguous_names_are_not_allocated_until_an_override_is_added(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A, "dup", region="West Europe")
        key_one, key_two = 20, 21
        world.azure_capacity(key_one, "dup", region_id="westeurope", group="rg-one")
        resource_two = world.azure_capacity(key_two, "dup", region_id="westeurope", group="rg-two")
        world.workspace(WS1, "Finance")
        world.consume(D1, CAP_A, WS1, "a1", 100)
        world.cost(D1, key_one, "used", 30)
        world.cost(D1, key_two, "used", 70)

        summary = world.load()
        self.assertIn("AMBIGUOUS_CAPACITY_MAPPING", summary["warnings"])
        self.assertEqual(world.scalar(f"SELECT MatchStatus FROM allocation.dim_capacity WHERE CapacityKey = 'C:{CAP_A}'"), "AMBIGUOUS")
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 0)

        # the override maps the capacity to the second resource; the first one stays unmapped
        world.con.execute("INSERT INTO allocation.config_capacity_map_override VALUES (?, ?, 'checked with the owner')", [CAP_A.lower(), resource_two.upper()])
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        dim = {r["CapacityKey"]: r for r in world.rows("SELECT * FROM allocation.dim_capacity")}
        self.assertEqual(dim["R:21"]["MatchStatus"], "MATCHED")
        self.assertEqual(dim["R:21"]["MatchMethod"], "OVERRIDE")
        self.assertEqual(dim["R:20"]["MatchStatus"], "FCA_ONLY")
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 70)

    def test_same_name_in_two_regions_is_resolved_with_the_region(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A, "same", region="North Europe")
        world.azure_capacity(30, "same", region_id="westeurope")
        world.azure_capacity(31, "same", region_id="northeurope")
        world.consume(D1, CAP_A, WS1, "a1", 10)
        world.cost(D1, 30, "used", 10)
        world.cost(D1, 31, "used", 90)
        world.load()
        row = world.rows(f"SELECT * FROM allocation.dim_capacity WHERE CapacityId = '{CAP_A}'")[0]
        self.assertEqual(row["CapacityKey"], "R:31")
        self.assertEqual(row["MatchMethod"], "NAME_AND_REGION")
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 90)

    def test_a_workspace_that_moves_between_capacities_is_charged_by_day(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A, "cap-a")
        world.fuam_capacity(CAP_B, "cap-b")
        world.azure_capacity(10, "cap-a")
        world.azure_capacity(11, "cap-b")
        world.consume(D1, CAP_A, WS1, "a1", 100)
        world.consume(D1, CAP_A, WS2, "c1", 100)
        world.consume(D2, CAP_B, WS1, "a1", 100)  # workspace 1 moved to capacity B on day 2
        world.cost(D1, 10, "used", 50)
        world.cost(D2, 11, "used", 80)
        world.cost(D2, 10, "used", 20)  # capacity A has cost on day 2 but nobody uses it
        summary = world.load()
        self.assertEqual(summary["failed"], [])

        ws1 = {r["DateKey"]: float(r["cost"]) for r in world.rows(f"SELECT DateKey, SUM(AllocatedCost) AS cost FROM allocation.fact_item_allocation_daily WHERE WorkspaceId = '{WS1}' GROUP BY DateKey")}
        self.assertAlmostEqual(ws1[D1], 25)
        self.assertAlmostEqual(ws1[D2], 80)
        row = world.rows("SELECT * FROM allocation.fact_cost_pool_daily WHERE DateKey = 20260102 AND CapacityKey = 'R:10'")[0]
        self.assertEqual(row["UnallocatedReason"], "NO_CONSUMPTION")

    def test_a_capacity_recreated_with_the_same_name_is_one_billing_entity(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_OLD, "cap-a", deleted=True)
        world.fuam_capacity(CAP_A, "cap-a")
        world.azure_capacity(10, "cap-a")
        world.consume(D1, CAP_OLD, WS1, "a1", 100)
        world.consume(D2, CAP_A, WS1, "a1", 100)
        world.cost(D1, 10, "used", 10)
        world.cost(D2, 10, "used", 20)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        dim = world.rows("SELECT * FROM allocation.dim_capacity WHERE CapacityKey = 'R:10'")[0]
        self.assertEqual(dim["FuamCapacityCount"], 2)
        self.assertFalse(dim["IsDeleted"])
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 30)

    def test_costs_in_two_currencies_are_allocated_per_currency(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "used", 50, currency="USD")
        summary = world.load()
        self.assertIn("MULTIPLE_BILLING_CURRENCIES", summary["warnings"])
        self.assertEqual(summary["failed"], [])
        per_currency = {r["BillingCurrency"]: float(r["cost"]) for r in world.rows("SELECT BillingCurrency, SUM(AllocatedCost) AS cost FROM allocation.fact_item_allocation_daily GROUP BY BillingCurrency")}
        self.assertEqual(per_currency, {"EUR": 100.0, "USD": 50.0})

    def test_consumption_without_workspace_gets_its_own_share(self):
        world = shared_capacity_world()
        world.consume(D1, CAP_A, None, "ghost", 1000)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("UNATTRIBUTED_WORKSPACE_CONSUMPTION", summary["warnings"])
        by_workspace = self.allocated_by(world, "WorkspaceId")
        approx(self, by_workspace["(unattributed)"]["cost"], 100 * 1000 / 2000)
        approx(self, by_workspace[WS2]["cost"], 100 * 600 / 2000)
        name = world.scalar("SELECT WorkspaceName FROM allocation.dim_workspace WHERE WorkspaceId = '(unattributed)'")
        self.assertIn("Unattributed", name)

    def test_identifiers_are_normalized_across_fuam_tables(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A.lower(), "  Cap-A ")  # capacity ids are upper case in FUAM metrics, names are trimmed and case-insensitive
        world.azure_capacity(10, "cap-a")
        world.workspace(WS1.upper(), "Finance")
        world.item("A1", "Finance notebook", WS1.upper())
        world.consume(D1, CAP_A, WS1, "a1", 10)
        world.cost(D1, 10, "used", 10)
        world.load()
        self.assertEqual(world.scalar("SELECT COUNT(*) FROM allocation.dim_capacity WHERE CapacityKey = 'R:10' AND MatchStatus = 'MATCHED'"), 1)
        self.assertEqual(world.scalar(f"SELECT WorkspaceName FROM allocation.dim_workspace WHERE WorkspaceId = '{WS1}'"), "Finance")
        self.assertEqual(world.scalar("SELECT ItemName FROM allocation.dim_item WHERE ItemId = 'a1'"), "Finance notebook")
        self.assertTrue(world.scalar("SELECT IsActive FROM allocation.dim_item WHERE ItemId = 'a1'"))

    def test_business_unit_comes_from_the_mapping_table_then_the_domain(self):
        world = shared_capacity_world()
        world.con.execute("INSERT INTO adm.domains_flatten VALUES ('d1', 'Finance Domain', 'Controlling')")
        world.con.execute(f"UPDATE core.workspaces SET DomainId = 'd1' WHERE WorkspaceId = '{WS1}'")
        world.con.execute(f"INSERT INTO core.workspace_tags VALUES ('{WS1}', 't1', 'prod'), ('{WS1}', 't2', 'finops')")
        world.init()
        world.con.execute(f"INSERT INTO allocation.config_workspace_mapping VALUES ('{WS2.upper()}', 'Sales BU', 'EMEA', 'CC-100', NULL)")
        world.load()
        ws = {r["WorkspaceId"]: r for r in world.rows("SELECT * FROM allocation.dim_workspace")}
        self.assertEqual((ws[WS1]["BusinessUnit"], ws[WS1]["Team"], ws[WS1]["MappingSource"]), ("Finance Domain", "Controlling", "DOMAIN"))
        self.assertEqual((ws[WS2]["BusinessUnit"], ws[WS2]["Team"], ws[WS2]["CostCenter"], ws[WS2]["MappingSource"]), ("Sales BU", "EMEA", "CC-100", "MAPPING_TABLE"))
        self.assertEqual((ws[WS1]["PrimaryTag"], ws[WS1]["TagCount"]), ("finops", 2))
        world.consume(D1, CAP_A, WS3, "x", 1)
        world.load()
        self.assertEqual(world.scalar(f"SELECT BusinessUnit FROM allocation.dim_workspace WHERE WorkspaceId = '{WS3}'"), "Unmapped")

    def test_meter_override_moves_a_meter_to_another_pool(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "storage", 5)
        world.init()
        world.con.execute("INSERT INTO allocation.config_meter_pool_override VALUES ('OneLake Storage Data Stored', 'CAPACITY_USED', 'chargeback storage too')")
        world.load()
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 105)

    def test_negative_cost_lines_are_allocated_and_reported(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "used", -20)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("NEGATIVE_COST_LINES", summary["warnings"])
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 80)

    def test_reloading_is_idempotent(self):
        world = shared_capacity_world()
        world.consume(D2, CAP_A, WS1, "a1", 10)
        world.cost(D2, 10, "used", 10)
        world.load()
        first = world.rows("SELECT * FROM allocation.fact_item_allocation_daily ORDER BY DateKey, ItemId")
        first_pools = world.rows("SELECT * FROM allocation.fact_cost_pool_daily ORDER BY DateKey, PoolId")
        world.load()
        world.load()
        self.assertEqual(world.rows("SELECT * FROM allocation.fact_item_allocation_daily ORDER BY DateKey, ItemId"), first)
        self.assertEqual(world.rows("SELECT * FROM allocation.fact_cost_pool_daily ORDER BY DateKey, PoolId"), first_pools)
        self.assertEqual(world.scalar("SELECT COUNT(*) FROM allocation.dim_capacity WHERE CapacityKey = 'R:10'"), 1)

    def test_the_reload_window_only_touches_recent_days(self):
        world = shared_capacity_world()
        world.consume(D3, CAP_A, WS1, "a1", 100)
        world.cost(D3, 10, "used", 10)
        world.load()
        old = world.rows("SELECT * FROM allocation.fact_item_allocation_daily WHERE DateKey < 20260103 ORDER BY ItemId")

        # late data for day 3; today is 2026-01-10: a window of 8 days starts on 2026-01-02, day 1 is not recomputed
        world.consume(D3, CAP_A, WS2, "c1", 100)
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 20260102)
        self.assertEqual(world.rows("SELECT * FROM allocation.fact_item_allocation_daily WHERE DateKey < 20260103 ORDER BY ItemId"), old)
        day3 = {r["WorkspaceId"]: float(r["cost"]) for r in world.rows("SELECT WorkspaceId, SUM(AllocatedCost) AS cost FROM allocation.fact_item_allocation_daily WHERE DateKey = 20260103 GROUP BY WorkspaceId")}
        self.assertEqual(day3, {WS1: 5.0, WS2: 5.0})

    def test_a_correction_of_a_day_outside_of_the_window_is_found_and_recomputed(self):
        world = shared_capacity_world()
        world.consume(D3, CAP_A, WS1, "a1", 100)
        world.cost(D3, 10, "used", 10)
        world.load()

        world.consume(D1, CAP_A, WS2, "c1", 5000)  # the capacity metrics of day 1 are corrected
        summary = world.load(reload_days=8)  # the window starts on 2026-01-02
        self.assertEqual(summary["reloadFromDateKey"], 20260101)
        self.assertIn("history", summary["reloadReason"])
        day1 = {r["WorkspaceId"]: float(r["cost"]) for r in world.rows("SELECT WorkspaceId, SUM(AllocatedCost) AS cost FROM allocation.fact_item_allocation_daily WHERE DateKey = 20260101 GROUP BY WorkspaceId")}
        approx(self, day1[WS1], 100 * 400 / 6000)
        approx(self, day1[WS2], 100 * 5600 / 6000)
        self.assertEqual(world.load(reload_days=8)["reloadFromDateKey"], 20260102)  # nothing new: the window again

    def test_the_first_run_computes_the_whole_history_whatever_the_window(self):
        world = shared_capacity_world()  # the data is of 2026-01-01, a window of 8 days would start on 2026-01-02
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 0)
        self.assertIn("first", summary["reloadReason"])
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 100)

    def test_a_change_of_the_policy_recomputes_the_whole_history(self):
        world = shared_capacity_world()
        world.load(reload_days=8)
        self.assertEqual(world.load(reload_days=8)["reloadFromDateKey"], 20260102)  # same configuration: the window

        world.con.execute("UPDATE allocation.config_cost_pool_policy SET Allocatable = TRUE WHERE PoolId = 'CAPACITY_IDLE'")
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 0)
        self.assertIn("changed", summary["reloadReason"])
        # day 1 is outside of the window and follows the new policy as well
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 160)
        self.assertEqual(world.load(reload_days=8)["reloadFromDateKey"], 20260102)

    def test_a_change_of_the_capacity_mapping_recomputes_the_whole_history(self):
        world = shared_capacity_world()
        world.load(reload_days=8)
        world.con.execute("UPDATE core.capacities SET displayName = 'renamed'")  # no longer matches the Azure resource
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 0)
        approx(self, world.scalar("SELECT COALESCE(SUM(AllocatedCost), 0) FROM allocation.fact_item_allocation_daily"), 0)

    def test_a_failed_run_does_not_become_the_reference_of_the_next_run(self):
        world = shared_capacity_world()
        world.load()
        world.con.execute("UPDATE allocation.config_cost_pool_policy SET Allocatable = TRUE WHERE PoolId = 'CAPACITY_IDLE'")
        options = {"reload_days": 8, "fail_on_error": False}
        runner = NotebookRunner(LOAD_NOTEBOOK, world.spark)
        namespace, _ = runner.run(overrides=options, today=TODAY, stop_before=BEFORE_VALIDATION)
        world.con.execute("UPDATE allocation.fact_item_allocation_daily SET AllocatedCost = AllocatedCost * 2")
        runner.run(overrides=options, today=TODAY, namespace=namespace, start_after="INSERT INTO dim_date")
        statuses = [r["Status"] for r in world.rows("SELECT Status FROM allocation.run_log ORDER BY RunTimestamp")]
        self.assertEqual(statuses, ["SUCCEEDED", "FAILED"])

        # the last successful run used the previous configuration: the whole history is computed again
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 0)
        self.assertEqual(summary["failed"], [])

    def test_every_run_is_recorded_in_the_run_log(self):
        world = shared_capacity_world()
        world.load(reload_days=45)
        world.load(reload_days=45)
        rows = world.rows("SELECT * FROM allocation.run_log ORDER BY RunTimestamp")
        self.assertEqual([r["Status"] for r in rows], ["SUCCEEDED", "SUCCEEDED"])
        self.assertEqual([r["ReloadFromDateKey"] for r in rows], [0, 20251126])
        self.assertEqual([r["ReloadDays"] for r in rows], [45, 45])
        self.assertEqual(rows[0]["ConfigFingerprint"], rows[1]["ConfigFingerprint"])
        self.assertEqual(rows[1]["ChecksFailed"], 0)

    def test_the_cost_pool_dimension_follows_the_policy(self):
        world = shared_capacity_world()
        world.load()
        pools = {r["PoolId"]: (r["Allocatable"], r["IsConfigured"]) for r in world.rows("SELECT * FROM allocation.dim_cost_pool")}
        self.assertEqual(len(pools), 7)
        self.assertEqual(pools["CAPACITY_USED"], (True, True))
        self.assertEqual(pools["CAPACITY_IDLE"], (False, True))

    def test_a_duplicated_pool_in_the_policy_is_merged_and_reported(self):
        world = shared_capacity_world()
        world.init()
        world.con.execute("INSERT INTO allocation.config_cost_pool_policy VALUES ('capacity_used ', 'Duplicate', FALSE, 'CU', 9, NULL)")
        summary = world.load()
        self.assertEqual(summary["failed"], [])  # the cost is not counted twice
        self.assertIn("DUPLICATE_POOL_POLICY", summary["warnings"])
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 100)
        self.assertEqual(world.scalar("SELECT COUNT(*) FROM allocation.dim_cost_pool WHERE PoolId = 'CAPACITY_USED'"), 1)

    def test_a_wrong_pool_id_in_an_override_is_reported_and_nothing_is_allocated_to_it(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "storage", 5)
        world.init()
        world.con.execute("INSERT INTO allocation.config_meter_pool_override VALUES ('OneLake Storage Data Stored', 'CAPACITY_USD', 'typo')")
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("UNKNOWN_POOL_IN_OVERRIDE", summary["warnings"])
        approx(self, world.scalar("SELECT SUM(AllocatedCost) FROM allocation.fact_item_allocation_daily"), 100)
        unknown = world.rows("SELECT * FROM allocation.dim_cost_pool WHERE PoolId = 'CAPACITY_USD'")
        self.assertEqual(len(unknown), 1)
        self.assertFalse(unknown[0]["IsConfigured"])
        approx(self, world.scalar("SELECT SUM(UnallocatedCost) FROM allocation.fact_cost_pool_daily WHERE PoolId = 'CAPACITY_USD'"), 5)

    def test_the_calendar_has_no_gap(self):
        world = shared_capacity_world()
        world.consume(D3, CAP_A, WS1, "a1", 10)
        world.cost(D3, 10, "used", 10)
        world.load()
        days = [r["DateKey"] for r in world.rows("SELECT DateKey FROM allocation.dim_date ORDER BY DateKey")]
        self.assertEqual(days, [20260101, 20260102, 20260103])
        day = world.rows("SELECT * FROM allocation.dim_date WHERE DateKey = 20260102")[0]
        self.assertEqual(
            (day["Date"], day["Year"], day["Quarter"], day["Month"], day["MonthName"], day["Day"], day["YearMonth"], day["YearMonthLabel"]),
            (datetime.date(2026, 1, 2), 2026, 1, 1, "January", 2, 202601, "2026-01"),
        )

    def test_validation_fails_when_a_fact_key_is_missing_or_a_dimension_key_is_duplicated(self):
        world = shared_capacity_world()
        world.init()
        options = {"reload_days": 0, "fail_on_error": False}
        runner = NotebookRunner(LOAD_NOTEBOOK, world.spark)
        namespace, _ = runner.run(overrides=options, today=TODAY, stop_before=BEFORE_VALIDATION)
        world.con.execute(f"DELETE FROM allocation.dim_workspace WHERE WorkspaceId = '{WS1}'")
        world.con.execute("INSERT INTO allocation.dim_item SELECT * FROM allocation.dim_item WHERE ItemId = 'a1'")
        _, exit_value = runner.run(overrides=options, today=TODAY, namespace=namespace, start_after="INSERT INTO dim_date")
        failed = json.loads(exit_value)["failed"]
        self.assertIn("FACT_KEYS_EXIST_IN_DIMENSIONS", failed)
        self.assertIn("DIMENSION_KEYS_ARE_UNIQUE", failed)

    def test_validation_fails_when_allocated_cost_does_not_reconcile(self):
        world = shared_capacity_world()
        world.init()
        runner = NotebookRunner(LOAD_NOTEBOOK, world.spark)
        namespace, _ = runner.run(overrides={"reload_days": 0}, today=TODAY, stop_before=BEFORE_VALIDATION)
        world.con.execute("UPDATE allocation.fact_item_allocation_daily SET AllocatedCost = AllocatedCost * 2")
        world.con.execute("UPDATE allocation.fact_cost_pool_daily SET EffectiveCost = EffectiveCost + 1 WHERE PoolId = 'CAPACITY_IDLE'")
        with self.assertRaises(Exception) as raised:
            runner.run(overrides={"reload_days": 0}, today=TODAY, namespace=namespace, start_after="INSERT INTO dim_date")
        message = str(raised.exception)
        self.assertIn("validation failed", message)
        self.assertIn("ITEM_ALLOCATION_MATCHES_POOL_ALLOCATION", message)
        self.assertIn("POOL_TOTAL_MATCHES_SOURCE", message)
        self.assertIn("ALLOCATED_PLUS_UNALLOCATED_EQUALS_COST", message)
        checks = world.checks()
        self.assertEqual(checks["SHARES_SUM_TO_ONE"]["Status"], "PASS")
        self.assertEqual(checks["ITEM_ALLOCATION_MATCHES_POOL_ALLOCATION"]["Status"], "FAIL")

    def test_validation_errors_can_be_reported_without_failing_the_run(self):
        world = shared_capacity_world()
        world.init()
        runner = NotebookRunner(LOAD_NOTEBOOK, world.spark)
        namespace, _ = runner.run(overrides={"reload_days": 0, "fail_on_error": False}, today=TODAY, stop_before=BEFORE_VALIDATION)
        world.con.execute("UPDATE allocation.fact_item_allocation_daily SET AllocatedCost = AllocatedCost * 2")
        _, exit_value = runner.run(
            overrides={"reload_days": 0, "fail_on_error": False}, today=TODAY, namespace=namespace, start_after="INSERT INTO dim_date"
        )
        self.assertIn("ITEM_ALLOCATION_MATCHES_POOL_ALLOCATION", json.loads(exit_value)["failed"])

    def test_no_data_at_all_is_reported_not_estimated(self):
        world = AllocationWorld()
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertEqual(world.scalar("SELECT COUNT(*) FROM allocation.fact_item_allocation_daily"), 0)

    def test_missing_consumption_data_everywhere_is_a_warning(self):
        world = AllocationWorld()
        world.azure_capacity(10, "cap-a")
        world.cost(D1, 10, "used", 10)
        summary = world.load()
        self.assertIn("NO_CONSUMPTION_DATA_AT_ALL", summary["warnings"])
        approx(self, world.scalar("SELECT SUM(UnallocatedCost) FROM allocation.fact_cost_pool_daily"), 10)


class HardeningTests(unittest.TestCase):
    """Scenarios found by an independent review: silent loss, silent mis-allocation and stale history."""

    def setUp(self):
        if duckdb is None:
            self.skipTest("duckdb is not installed")

    def pools(self, world):
        return {
            r["PoolId"]: float(r["c"])
            for r in world.rows("SELECT PoolId, SUM(EffectiveCost) AS c FROM allocation.fact_cost_pool_daily GROUP BY PoolId")
        }

    def allocated(self, world):
        return float(world.scalar("SELECT COALESCE(SUM(AllocatedCost), 0) FROM allocation.fact_item_allocation_daily"))

    def test_a_capacity_is_recognized_whatever_the_resource_type_column_holds(self):
        # First run on real Cost Analysis data: ResourceType holds the FOCUS display name "Fabric Capacity", not the ARM type,
        # so no capacity was recognized and nothing was allocated. The ARM resource id is an independent way to tell.
        for focus_type in ("Fabric Capacity", "FABRIC CAPACITY", "microsoft.fabric/capacities", None, ""):
            with self.subTest(resource_type=focus_type):
                world = shared_capacity_world(focus_type=focus_type)
                world.load()
                self.assertEqual(world.scalar("SELECT MatchStatus FROM allocation.dim_capacity WHERE CapacityKey = 'R:10'"), "MATCHED")
                approx(self, self.allocated(world), 100)

    def tampered_run(self, world, tamper, **options):
        """Run the load up to the validation, change the facts or the dimensions, then validate."""
        if not world.initialized:
            world.init()
        options = {"reload_days": 0, "fail_on_error": False, **options}
        runner = NotebookRunner(LOAD_NOTEBOOK, world.spark)
        namespace, _ = runner.run(overrides=options, today=TODAY, stop_before=BEFORE_VALIDATION)
        for statement in tamper:
            world.con.execute(statement)
        _, exit_value = runner.run(overrides=options, today=TODAY, namespace=namespace, start_after="INSERT INTO dim_date")
        return json.loads(exit_value)

    # ---- cost that must stay visible
    def test_cost_lines_without_a_charge_date_are_reported(self):
        world = shared_capacity_world()
        world.cost(None, 10, "used", 37)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("COST_WITHOUT_CHARGE_DATE", summary["warnings"])
        check = world.checks()["COST_WITHOUT_CHARGE_DATE"]
        approx(self, check["Value"], 37)
        self.assertEqual(check["AffectedRows"], 1)

    def test_a_meter_that_cost_analysis_created_itself_is_not_allocated(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "autocreated", 42)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("UNCLASSIFIED_METER_COST", summary["warnings"])
        approx(self, self.pools(world)["OTHER"], 42)
        approx(self, self.allocated(world), 100)

    def test_a_meter_that_changes_in_the_reference_recomputes_the_whole_history(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "autocreated", 42)
        world.load(reload_days=8)
        # Cost Analysis learns the meter: the reference now says GA
        world.con.execute("UPDATE cost.meters SET State = 'GA', Name = 'Fabric Meter 777 Capacity Usage CU' WHERE MeterKey = 7")
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 0)  # day 1 is outside of the window of 8 days
        self.assertIn("changed", summary["reloadReason"])
        approx(self, self.allocated(world), 142)

    def test_a_flag_that_changes_in_the_meter_reference_recomputes_the_whole_history(self):
        world = shared_capacity_world()
        world.load(reload_days=8)
        world.con.execute("UPDATE cost.meters SET Included = 'FALSE' WHERE MeterKey = 1")
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 0)
        approx(self, self.allocated(world), 0)
        self.assertEqual(self.pools(world)["OTHER"], 100.0)

    # ---- a run that does not finish, a source that is not ready
    def test_an_interrupted_run_is_repaired_by_the_next_run(self):
        world = shared_capacity_world()
        world.consume(D2, CAP_A, WS1, "a1", 100)
        world.cost(D2, 10, "used", 50)
        world.load()
        # late consumption of day 2; the run (window of 8 days) stops after the pool facts
        world.consume(D2, CAP_A, WS2, "c1", 100)
        NotebookRunner(LOAD_NOTEBOOK, world.spark).run(overrides={"reload_days": 8}, today=TODAY, stop_before="DELETE FROM fact_item_allocation_daily")
        statuses = [r["Status"] for r in world.rows("SELECT Status FROM allocation.run_log ORDER BY RunTimestamp")]
        self.assertEqual(statuses, ["SUCCEEDED", "STARTED"])

        # twenty days later the window of 3 days would not reach day 2
        summary = world.load(reload_days=3, today=datetime.date(2026, 1, 30))
        self.assertEqual(summary["reloadFromDateKey"], 20260102)
        self.assertIn("interrupted", summary["reloadReason"])
        by_workspace = {
            r["w"]: float(r["c"])
            for r in world.rows("SELECT WorkspaceId AS w, SUM(AllocatedCost) AS c FROM allocation.fact_item_allocation_daily WHERE DateKey = 20260102 GROUP BY WorkspaceId")
        }
        self.assertEqual(by_workspace, {WS1: 25.0, WS2: 25.0})
        statuses = [r["Status"] for r in world.rows("SELECT Status FROM allocation.run_log ORDER BY RunTimestamp")]
        self.assertEqual(statuses, ["SUCCEEDED", "STARTED", "SUCCEEDED"])

    def test_a_failed_validation_is_repaired_by_the_next_run(self):
        world = shared_capacity_world()
        world.consume(D2, CAP_A, WS1, "a1", 100)
        world.cost(D2, 10, "used", 50)
        world.load()
        # the run (window of 8 days, from day 2) fails its validation
        failed = self.tampered_run(world, ["UPDATE allocation.fact_item_allocation_daily SET AllocatedCost = AllocatedCost * 2 WHERE DateKey >= 20260102"], reload_days=8)
        self.assertIn("ITEM_ALLOCATION_MATCHES_POOL_ALLOCATION", failed["failed"])
        # twenty days later the window of 3 days would not reach day 2
        summary = world.load(reload_days=3, today=datetime.date(2026, 1, 30))
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["reloadFromDateKey"], 20260102)
        approx(self, self.allocated(world), 150)

    def test_history_that_arrives_after_an_empty_first_run_is_computed(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A, "cap-a")
        world.azure_capacity(10, "cap-a")
        self.assertEqual(world.load(reload_days=8)["failed"], [])  # nothing is loaded yet
        # the history arrives later and is older than the window of 8 days (today is 2026-01-10)
        world.consume(D1, CAP_A, WS1, "a1", 10)
        world.cost(D1, 10, "used", 100)
        summary = world.load(reload_days=8)
        self.assertLessEqual(summary["reloadFromDateKey"], 20260101)  # the history is recomputed (the meters with cost changed too)
        approx(self, self.allocated(world), 100)
        self.assertEqual(world.load(reload_days=8)["reloadFromDateKey"], 20260102)  # nothing new: the window again

    def test_cost_history_that_arrives_later_is_computed(self):
        world = shared_capacity_world()  # day 1
        world.load(reload_days=8)
        world.consume(20251215, CAP_A, WS1, "a1", 10)
        world.cost(20251215, 10, "used", 80)
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 20251215)
        self.assertIn("history", summary["reloadReason"])
        approx(self, self.allocated(world), 180)

    def test_consumption_history_that_arrives_later_is_computed(self):
        world = shared_capacity_world()  # day 1
        world.load(reload_days=8)
        world.consume(20251215, CAP_A, WS1, "a1", 10)  # the metrics are older than anything seen so far, the cost is not
        summary = world.load(reload_days=8)
        self.assertEqual(summary["reloadFromDateKey"], 20251215)
        self.assertIn("history", summary["reloadReason"])

    # ---- capacity matching
    def test_two_unknown_regions_are_not_a_region_match(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A, "dup", region=None)
        world.azure_capacity(20, "dup", region_id=None, group="rg-one")
        world.azure_capacity(21, "dup", region_id="westeurope", group="rg-two")
        world.consume(D1, CAP_A, WS1, "a1", 100)
        world.cost(D1, 20, "used", 30)
        world.cost(D1, 21, "used", 70)
        summary = world.load()
        self.assertIn("AMBIGUOUS_CAPACITY_MAPPING", summary["warnings"])
        self.assertEqual(world.scalar(f"SELECT MatchStatus FROM allocation.dim_capacity WHERE CapacityKey = 'C:{CAP_A}'"), "AMBIGUOUS")
        approx(self, self.allocated(world), 0)

    def add_override(self, world, capacity_id, resource_id):
        world.init()
        world.con.execute("INSERT INTO allocation.config_capacity_map_override VALUES (?, ?, 'test')", [capacity_id, resource_id])

    def test_an_override_that_cannot_be_applied_does_not_fall_back_to_the_name(self):
        world = shared_capacity_world()  # cap-a matches the Azure resource by name
        self.add_override(world, CAP_A, "/subscriptions/none/resourcegroups/rg/providers/microsoft.fabric/capacities/typo")
        summary = world.load()
        self.assertIn("INVALID_CAPACITY_OVERRIDE", summary["warnings"])
        self.assertEqual(world.scalar(f"SELECT MatchStatus FROM allocation.dim_capacity WHERE CapacityKey = 'C:{CAP_A}'"), "OVERRIDE_INVALID")
        self.assertEqual(world.scalar("SELECT MatchStatus FROM allocation.dim_capacity WHERE CapacityKey = 'R:10'"), "FCA_ONLY")
        approx(self, self.allocated(world), 0)

    def test_an_override_to_a_resource_that_is_not_a_capacity_is_rejected(self):
        world = shared_capacity_world()
        reservation = world.azure_capacity(12, "reservation-order", resource_type="microsoft.capacity/reservationorders")
        world.cost(D1, 12, "used", 70)
        self.add_override(world, CAP_A, reservation)
        summary = world.load()
        self.assertIn("INVALID_CAPACITY_OVERRIDE", summary["warnings"])
        approx(self, self.allocated(world), 0)
        reasons = {r["CapacityKey"]: r["UnallocatedReason"] for r in world.rows("SELECT * FROM allocation.fact_cost_pool_daily WHERE PoolId = 'CAPACITY_USED'")}
        self.assertEqual(reasons["R:12"], "NON_CAPACITY_RESOURCE")

    def test_conflicting_overrides_for_one_capacity_are_rejected(self):
        world = shared_capacity_world()
        other = world.azure_capacity(11, "cap-b")
        world.cost(D1, 11, "used", 5)
        first = world.scalar("SELECT ResourceId FROM cost.resources WHERE ResourceKey = 10")
        self.add_override(world, CAP_A, first)
        world.con.execute("INSERT INTO allocation.config_capacity_map_override VALUES (?, ?, 'second row')", [CAP_A, other])
        summary = world.load()
        self.assertIn("INVALID_CAPACITY_OVERRIDE", summary["warnings"])
        self.assertEqual(world.scalar(f"SELECT MatchStatus FROM allocation.dim_capacity WHERE CapacityKey = 'C:{CAP_A}'"), "OVERRIDE_INVALID")
        approx(self, self.allocated(world), 0)

    def test_an_override_for_a_capacity_that_fuam_does_not_know_is_reported(self):
        world = shared_capacity_world()
        self.add_override(world, "DEADBEEF-0000-4000-8000-0000000000FF", world.scalar("SELECT ResourceId FROM cost.resources WHERE ResourceKey = 10"))
        summary = world.load()
        self.assertIn("INVALID_CAPACITY_OVERRIDE", summary["warnings"])
        approx(self, self.allocated(world), 100)  # the name match of cap-a is not affected

    # ---- reconciliation
    def test_offsetting_errors_in_two_currencies_are_detected(self):
        world = shared_capacity_world()
        world.fuam_capacity(CAP_B, "cap-b")
        world.azure_capacity(11, "cap-b")
        world.consume(D1, CAP_B, WS3, "t1", 10)
        world.cost(D1, 11, "used", 100, currency="USD")
        failed = self.tampered_run(world, [
            "UPDATE allocation.fact_cost_pool_daily SET EffectiveCost = EffectiveCost + 10 WHERE BillingCurrency = 'EUR' AND PoolId = 'CAPACITY_USED'",
            "UPDATE allocation.fact_cost_pool_daily SET EffectiveCost = EffectiveCost - 10 WHERE BillingCurrency = 'USD'",
        ])
        self.assertIn("POOL_TOTAL_MATCHES_SOURCE", failed["failed"])

    def test_a_small_error_is_detected_on_a_large_total(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A, "cap-a")
        world.azure_capacity(10, "cap-a")
        world.consume(D1, CAP_A, WS1, "a1", 10)
        world.cost(D1, 10, "used", 10_000_000)
        failed = self.tampered_run(world, ["UPDATE allocation.fact_cost_pool_daily SET EffectiveCost = EffectiveCost + 0.01"])
        self.assertIn("POOL_TOTAL_MATCHES_SOURCE", failed["failed"])

    def test_a_lost_cost_line_with_an_offsetting_amount_is_detected(self):
        world = shared_capacity_world()
        failed = self.tampered_run(world, ["UPDATE allocation.fact_cost_pool_daily SET LineCount = LineCount + 1 WHERE PoolId = 'CAPACITY_IDLE'"])
        self.assertIn("POOL_TOTAL_MATCHES_SOURCE", failed["failed"])

    def test_cost_without_a_resource_keeps_its_subscription(self):
        world = shared_capacity_world()
        world.subscription(2, "Subscription B")
        world.cost(D1, None, "used", 10, subscription_key=1)
        world.cost(D1, None, "used", 20, subscription_key=2)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        rows = world.rows("SELECT SubscriptionKey, SUM(EffectiveCost) AS c FROM allocation.fact_cost_pool_daily WHERE CapacityKey = 'R:-1' GROUP BY SubscriptionKey ORDER BY 1")
        self.assertEqual([(r["SubscriptionKey"], float(r["c"])) for r in rows], [(1, 10.0), (2, 20.0)])

    # ---- configuration
    def test_duplicate_workspace_mappings_do_not_mix_two_assignments(self):
        world = shared_capacity_world()
        world.init()
        world.con.execute(f"INSERT INTO allocation.config_workspace_mapping VALUES ('{WS1}', 'Finance', 'West', 'CC1', NULL), ('{WS1}', 'Sales', 'East', 'CC2', NULL)")
        summary = world.load()
        self.assertIn("DUPLICATE_WORKSPACE_MAPPING", summary["warnings"])
        row = world.rows(f"SELECT * FROM allocation.dim_workspace WHERE WorkspaceId = '{WS1}'")[0]
        self.assertIn((row["BusinessUnit"], row["Team"], row["CostCenter"]), {("Finance", "West", "CC1"), ("Sales", "East", "CC2")})

    def test_conflicting_meter_overrides_are_reported(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "storage", 5)
        world.init()
        world.con.execute("INSERT INTO allocation.config_meter_pool_override VALUES ('OneLake Storage Data Stored', 'CAPACITY_USED', 'a'), ('OneLake Storage Data Stored', 'ON_DEMAND', 'b')")
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("CONFLICTING_METER_OVERRIDE", summary["warnings"])

    # ---- shapes of the tables and statuses
    def test_the_calendar_can_be_loaded_into_a_table_of_an_older_version(self):
        world = shared_capacity_world()
        world.con.execute("CREATE SCHEMA allocation")
        world.con.execute("CREATE TABLE allocation.dim_date (DateKey INT, Date DATE, Year INT, Month INT, Day INT, YearMonth INT, YearMonthLabel STRING)")
        summary = world.load()  # the initialization adds Quarter and MonthName at the end of the table
        self.assertEqual(summary["failed"], [])
        row = world.rows("SELECT * FROM allocation.dim_date WHERE DateKey = 20260101")[0]
        self.assertEqual((row["Quarter"], row["MonthName"], row["Month"]), (1, "January", 1))

    def test_a_day_with_cost_but_nothing_allocatable_is_not_reported_as_allocated(self):
        world = shared_capacity_world()
        world.consume(D2, CAP_A, WS1, "a1", 100)
        world.cost(D2, 10, "idle", 60)  # idle capacity only: nothing the policy allocates
        world.load()
        self.assertEqual(world.scalar("SELECT CostStatus FROM allocation.fact_item_allocation_daily WHERE DateKey = 20260102"), "NO_ALLOCATABLE_COST")
        self.assertEqual(world.scalar("SELECT CostStatus FROM allocation.fact_item_allocation_daily WHERE DateKey = 20260101 AND ItemId = 'a1'"), "ALLOCATED")
        self.assertEqual(world.checks()["CONSUMPTION_WITHOUT_COST"]["Status"], "INFO")

    def test_the_currency_dimension_lists_every_currency_of_the_facts(self):
        world = shared_capacity_world()
        world.fuam_capacity(CAP_B, "cap-b")
        world.azure_capacity(11, "cap-b")
        world.consume(D1, CAP_B, WS3, "t1", 10)
        world.cost(D1, 11, "used", 100, currency="USD")
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertEqual({r["BillingCurrency"] for r in world.rows("SELECT * FROM allocation.dim_currency")}, {"EUR", "USD"})

    def test_a_capacity_billed_in_two_currencies_the_same_day_is_reported(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "used", 5, currency="USD")
        summary = world.load()
        self.assertIn("CAPACITY_BILLED_IN_SEVERAL_CURRENCIES", summary["warnings"])
        self.assertIn("MULTIPLE_BILLING_CURRENCIES", summary["warnings"])

    # ---- second review: recovery that does not rely on the run log, currencies, meters, checks
    def test_runs_that_overlap_and_crash_are_repaired_whatever_the_run_log_says(self):
        world = shared_capacity_world()
        world.consume(D2, CAP_A, WS1, "a1", 100)
        world.cost(D2, 10, "used", 50)
        world.load()
        world.consume(D2, CAP_A, WS2, "c1", 100)  # late consumption of day 2

        # run A starts, run B starts later and succeeds, then A deletes the item facts of its window and crashes:
        # the run log shows a STARTED run that is older than the last success, which the log alone cannot interpret
        run_a = NotebookRunner(LOAD_NOTEBOOK, world.spark)
        run_a.run(overrides={"reload_days": 8}, today=TODAY, stop_before="DELETE FROM dim_capacity")
        world.load(reload_days=8)
        world.con.execute("DELETE FROM allocation.fact_item_allocation_daily WHERE DateKey >= 20260102")
        statuses = [r["Status"] for r in world.rows("SELECT Status FROM allocation.run_log ORDER BY RunTimestamp")]
        self.assertEqual(statuses, ["SUCCEEDED", "STARTED", "SUCCEEDED"])

        # twenty days later the window of 3 days does not reach day 2: the comparison with the sources finds it
        summary = world.load(reload_days=3, today=datetime.date(2026, 1, 30))
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["reloadFromDateKey"], 20260102)
        approx(self, self.allocated(world), 150)

    def test_a_gap_that_is_filled_later_inside_the_published_history_is_found(self):
        world = shared_capacity_world()  # day 1
        world.consume(D3, CAP_A, WS1, "a1", 100)
        world.cost(D3, 10, "used", 10)
        world.load()
        world.consume(D2, CAP_A, WS1, "a1", 100)  # a backfill fills day 2, between two published days
        world.cost(D2, 10, "used", 20)
        summary = world.load(reload_days=3, today=datetime.date(2026, 1, 30))
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["reloadFromDateKey"], 20260102)
        approx(self, self.allocated(world), 130)

    def test_cost_without_a_billing_currency_is_kept_apart_from_every_currency(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "used", 42, currency=None)
        world.consume(D2, CAP_A, WS1, "a1", 10)  # a day without cost
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("MULTIPLE_BILLING_CURRENCIES", summary["warnings"])
        cost = {r["c"]: float(r["e"]) for r in world.rows("SELECT BillingCurrency AS c, SUM(EffectiveCost) AS e FROM allocation.fact_cost_pool_daily GROUP BY BillingCurrency")}
        self.assertEqual(cost, {"EUR": 160.0, "(unknown)": 42.0})
        allocated = {r["c"]: float(r["a"]) for r in world.rows("SELECT BillingCurrency AS c, SUM(AllocatedCost) AS a FROM allocation.fact_item_allocation_daily GROUP BY BillingCurrency")}
        self.assertEqual(allocated, {"EUR": 100.0, "(unknown)": 42.0, "(none)": 0.0})  # (none) only carries consumption without cost
        self.assertEqual({r["BillingCurrency"] for r in world.rows("SELECT * FROM allocation.dim_currency")}, {"EUR", "(unknown)", "(none)"})

    def test_a_lone_unknown_currency_is_still_reported(self):
        world = AllocationWorld()
        world.fuam_capacity(CAP_A, "cap-a")
        world.azure_capacity(10, "cap-a")
        world.consume(D1, CAP_A, WS1, "a1", 10)
        world.cost(D1, 10, "used", 5, currency=None)
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("MULTIPLE_BILLING_CURRENCIES", summary["warnings"])

    def test_an_on_demand_meter_that_still_has_its_previous_category_is_not_storage(self):
        world = shared_capacity_world()
        world.init()
        world.con.execute("UPDATE allocation.config_cost_pool_policy SET Allocatable = TRUE WHERE PoolId = 'STORAGE'")
        world.cost(D1, 10, "legacy_ondemand", 50)  # its category is still OneLake, its name says On-Demand
        world.cost(D1, 10, "storage", 20)
        world.load()
        pools = self.pools(world)
        self.assertEqual((pools["ON_DEMAND"], pools["STORAGE"]), (50.0, 20.0))
        approx(self, self.allocated(world), 120)  # the used capacity and the storage, not the On-Demand meter

    def test_cost_moved_between_two_pools_is_detected_although_the_total_is_right(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "storage", 30)
        failed = self.tampered_run(world, [
            "UPDATE allocation.fact_cost_pool_daily SET EffectiveCost = EffectiveCost + 30, BilledCost = BilledCost + 30, UnallocatedCost = UnallocatedCost + 30 WHERE PoolId = 'CAPACITY_IDLE'",
            "UPDATE allocation.fact_cost_pool_daily SET EffectiveCost = EffectiveCost - 30, BilledCost = BilledCost - 30, UnallocatedCost = UnallocatedCost - 30 WHERE PoolId = 'STORAGE'",
        ])
        self.assertEqual(failed["failed"], ["POOL_TOTAL_MATCHES_SOURCE"])

    def test_cost_shifted_between_two_items_is_detected_although_the_capacity_total_is_right(self):
        world = shared_capacity_world()
        failed = self.tampered_run(world, [
            "UPDATE allocation.fact_item_allocation_daily SET AllocatedCost = AllocatedCost + 10 WHERE ItemId = 'a1'",
            "UPDATE allocation.fact_item_allocation_daily SET AllocatedCost = AllocatedCost - 10 WHERE ItemId = 'c1'",
        ])
        self.assertEqual(failed["failed"], ["ITEM_ALLOCATION_FOLLOWS_SHARE"])

    def test_consumption_shifted_between_two_items_is_detected(self):
        world = shared_capacity_world()
        failed = self.tampered_run(world, [
            "UPDATE allocation.fact_item_allocation_daily SET ConsumptionCU = ConsumptionCU + 50 WHERE ItemId = 'a1'",
            "UPDATE allocation.fact_item_allocation_daily SET ConsumptionCU = ConsumptionCU - 50 WHERE ItemId = 'c1'",
        ])
        self.assertIn("CONSUMPTION_MATCHES_SOURCE", failed["failed"])

    def test_rounding_noise_on_a_large_total_is_not_an_error_but_a_cent_is(self):
        for noise, expected in ((0.00001, []), (0.01, ["POOL_TOTAL_MATCHES_SOURCE"])):
            with self.subTest(noise=noise):
                world = AllocationWorld()
                world.fuam_capacity(CAP_A, "cap-a")
                world.azure_capacity(10, "cap-a")
                world.consume(D1, CAP_A, WS1, "a1", 10)
                world.cost(D1, 10, "used", 100_000_000.12)
                failed = self.tampered_run(world, [
                    f"UPDATE allocation.fact_cost_pool_daily SET EffectiveCost = EffectiveCost + {noise}, AllocatedCost = AllocatedCost + {noise}",
                ])
                self.assertEqual([c for c in failed["failed"] if c == "POOL_TOTAL_MATCHES_SOURCE"], expected)

    def test_a_warning_about_the_history_does_not_disappear_when_the_window_moves(self):
        world = shared_capacity_world()
        world.cost(D1, 10, "autocreated", 1000)
        world.load(reload_days=8)
        self.assertEqual(world.checks()["UNCLASSIFIED_METER_COST"]["Status"], "WARN")
        world.load(reload_days=3, today=datetime.date(2026, 1, 30))  # the window of 3 days does not reach day 1
        check = world.checks()["UNCLASSIFIED_METER_COST"]
        self.assertEqual(check["Status"], "WARN")
        approx(self, check["Value"], 1000)

    def test_a_load_without_any_cost_is_a_warning_not_a_success(self):
        world = AllocationWorld()
        summary = world.load()
        self.assertEqual(summary["failed"], [])
        self.assertIn("NO_COST_DATA", summary["warnings"])
        world.fuam_capacity(CAP_A, "cap-a")
        world.azure_capacity(10, "cap-a")
        world.consume(D1, CAP_A, WS1, "a1", 10)
        world.cost(D1, 10, "used", 5)
        self.assertNotIn("NO_COST_DATA", world.load()["warnings"])

    def test_diagnostics_never_add_up_currencies(self):
        world = shared_capacity_world()
        world.cost(None, 10, "used", 100)
        world.cost(None, 10, "used", -100, currency="USD")  # +100 EUR and -100 USD must not read as 0
        world.fuam_capacity(CAP_B, "cap-b")
        world.azure_capacity(11, "cap-b")
        world.consume(D1, CAP_B, WS3, "t1", 10)
        world.cost(D1, 11, "used", 90, currency="USD")
        world.load()
        checks = world.checks()
        undated = checks["COST_WITHOUT_CHARGE_DATE"]
        self.assertIsNone(undated["Value"])
        self.assertEqual(undated["AffectedRows"], 2)
        self.assertIn("EUR 100.00", undated["Detail"])
        self.assertIn("USD -100.00", undated["Detail"])
        coverage = checks["ALLOCATION_COVERAGE"]
        self.assertIsNone(coverage["Value"])
        self.assertIn("EUR 62.5%", coverage["Detail"])
        self.assertIn("USD 100.0%", coverage["Detail"])

    def test_an_override_row_without_a_resource_cannot_hide_behind_a_valid_row(self):
        world = shared_capacity_world()
        self.add_override(world, CAP_A, world.scalar("SELECT ResourceId FROM cost.resources WHERE ResourceKey = 10"))
        world.con.execute("INSERT INTO allocation.config_capacity_map_override VALUES (?, NULL, 'forgotten')", [CAP_A])
        summary = world.load()
        self.assertIn("INVALID_CAPACITY_OVERRIDE", summary["warnings"])
        self.assertEqual(world.scalar(f"SELECT MatchStatus FROM allocation.dim_capacity WHERE CapacityKey = 'C:{CAP_A}'"), "OVERRIDE_INVALID")
        approx(self, self.allocated(world), 0)


class RandomizedWorldTests(unittest.TestCase):
    """Differential test: the notebook against an independent computation on many random synthetic worlds."""

    DAYS = [20260101, 20260102, 20260103, 20260104, 20260105]
    POOL_OF_KIND = {
        "used": "CAPACITY_USED", "idle": "CAPACITY_IDLE", "autoscale": "AUTOSCALE_OVERAGE", "overage": "AUTOSCALE_OVERAGE",
        "storage": "STORAGE", "ondemand": "ON_DEMAND", "pause": "PAUSE_SURCHARGE",
    }
    POOLS = ["CAPACITY_USED", "CAPACITY_IDLE", "PAUSE_SURCHARGE", "AUTOSCALE_OVERAGE", "STORAGE", "ON_DEMAND", "OTHER"]

    def setUp(self):
        if duckdb is None:
            self.skipTest("duckdb is not installed")

    def build(self, seed):
        rng = random.Random(seed)
        world = AllocationWorld()
        world.init()
        allocatable = {pool: pool == "CAPACITY_USED" or rng.random() < 0.3 for pool in self.POOLS}
        for pool, flag in allocatable.items():
            world.con.execute("UPDATE allocation.config_cost_pool_policy SET Allocatable = ? WHERE PoolId = ?", [flag, pool])

        # FUAM capacities: most have an Azure resource of the same name, some do not (trial, cost not exported)
        capacities, resource_key = {}, 100
        for index in range(rng.randint(2, 4)):
            capacity_id = f"{index + 1:08d}-0000-4000-8000-000000000001".upper()
            world.fuam_capacity(capacity_id, f"cap-{index}")
            if rng.random() < 0.75:
                resource_key += 1
                world.azure_capacity(resource_key, f"cap-{index}")
                capacities[capacity_id] = resource_key
            else:
                capacities[capacity_id] = None
        resource_key += 1
        world.azure_capacity(resource_key, "azure-only")  # billed by Azure, not monitored by FUAM
        azure_keys = [key for key in capacities.values() if key] + [resource_key]

        workspaces = [f"{index:08d}-aaaa-4aaa-8aaa-aaaaaaaaaaaa" for index in range(1, 5)]
        items = [(f"item-{index}", rng.choice(workspaces)) for index in range(8)]
        consumption = []
        for day in self.DAYS:
            for capacity_id in capacities:
                if rng.random() < 0.8:
                    for item_id, workspace_id in rng.sample(items, rng.randint(1, 4)):
                        cu = round(rng.uniform(0.5, 900), 3)
                        world.consume(day, capacity_id, workspace_id, item_id, cu)
                        consumption.append((day, capacity_id, workspace_id, item_id, cu))
        costs = []
        for day in self.DAYS:
            for key in azure_keys:
                for kind, pool in self.POOL_OF_KIND.items():
                    if rng.random() < (0.9 if kind in ("used", "idle") else 0.25):
                        amount = round(rng.uniform(1, 300), 4) * (-1 if rng.random() < 0.05 else 1)
                        world.cost(day, key, kind, amount)
                        costs.append((day, key, pool, amount))
        return world, {"allocatable": allocatable, "capacities": capacities, "consumption": consumption, "costs": costs}

    @staticmethod
    def expected(inputs):
        """Allocation per (day, workspace, item) computed directly from the inputs, without any SQL."""
        allocatable_cost, has_cost = collections.defaultdict(float), set()
        for day, key, pool, amount in inputs["costs"]:
            has_cost.add((day, key))
            if inputs["allocatable"][pool]:
                allocatable_cost[(day, key)] += amount
        capacity_day_cu = collections.defaultdict(float)
        for day, capacity_id, _workspace, _item, cu in inputs["consumption"]:
            capacity_day_cu[(day, capacity_id)] += cu
        allocation = collections.defaultdict(float)
        for day, capacity_id, workspace_id, item_id, cu in inputs["consumption"]:
            key = inputs["capacities"][capacity_id]
            if key is not None and (day, key) in has_cost:
                allocation[(day, workspace_id, item_id)] += allocatable_cost[(day, key)] * cu / capacity_day_cu[(day, capacity_id)]
        return allocation

    @staticmethod
    def snapshot(world):
        return {
            table: world.rows(f"SELECT * FROM allocation.{table} ORDER BY ALL")
            for table in ("fact_item_allocation_daily", "fact_cost_pool_daily", "dim_capacity", "dim_workspace", "dim_item", "dim_date", "dim_cost_pool")
        }

    def assert_same(self, first, second):
        self.assertEqual(first.keys(), second.keys())
        for table in first:
            self.assertEqual(len(first[table]), len(second[table]), table)
            for left, right in zip(first[table], second[table]):
                for column, value in left.items():
                    if isinstance(value, float):  # the order of a parallel SUM changes the last digits
                        self.assertAlmostEqual(value, right[column], places=9, msg=f"{table}.{column}")
                    else:
                        self.assertEqual(value, right[column], f"{table}.{column}")

    def test_the_notebook_matches_an_independent_computation_on_random_worlds(self):
        for seed in range(25):
            with self.subTest(seed=seed):
                world, inputs = self.build(seed)
                summary = world.load()
                self.assertEqual(summary["failed"], [])

                expected = self.expected(inputs)
                actual = {
                    (row["d"], row["w"], row["i"]): float(row["c"])
                    for row in world.rows(
                        "SELECT DateKey AS d, WorkspaceId AS w, ItemId AS i, SUM(AllocatedCost) AS c "
                        "FROM allocation.fact_item_allocation_daily GROUP BY DateKey, WorkspaceId, ItemId"
                    )
                }
                for key in set(expected) | set(actual):
                    self.assertAlmostEqual(actual.get(key, 0.0), expected.get(key, 0.0), places=6, msg=str(key))

                source = float(world.scalar("SELECT COALESCE(SUM(EffectiveCost), 0) FROM cost.focus_fabric"))
                pools = float(world.scalar("SELECT COALESCE(SUM(AllocatedCost + UnallocatedCost), 0) FROM allocation.fact_cost_pool_daily"))
                self.assertAlmostEqual(pools, source, places=6)
                self.assertAlmostEqual(sum(expected.values()), float(world.scalar("SELECT COALESCE(SUM(AllocatedCost), 0) FROM allocation.fact_cost_pool_daily")), places=6)

    def test_a_windowed_reload_gives_the_result_of_a_full_reload_on_random_worlds(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                world, _inputs = self.build(seed)
                world.load()
                full = self.snapshot(world)
                summary = world.load(reload_days=8)  # same data, same configuration: only the last days are recomputed
                self.assertEqual(summary["reloadFromDateKey"], 20260102)
                self.assert_same(self.snapshot(world), full)


class InitializationTests(unittest.TestCase):
    def setUp(self):
        if duckdb is None:
            self.skipTest("duckdb is not installed")

    def test_init_creates_the_tables_and_the_default_policy_once(self):
        world = AllocationWorld()
        world.init()
        tables = {r["table_name"] for r in world.rows("SELECT table_name FROM information_schema.tables WHERE table_schema = 'allocation'")}
        self.assertEqual(
            tables,
            {"config_cost_pool_policy", "config_workspace_mapping", "config_capacity_map_override", "config_meter_pool_override",
             "dim_capacity", "dim_workspace", "dim_item", "dim_cost_pool", "dim_currency", "dim_date", "fact_cost_pool_daily",
             "fact_item_allocation_daily", "validation_results", "run_log"},
        )
        policy = {r["PoolId"]: r["Allocatable"] for r in world.rows("SELECT * FROM allocation.config_cost_pool_policy")}
        self.assertEqual(policy, {"CAPACITY_USED": True, "CAPACITY_IDLE": False, "PAUSE_SURCHARGE": False, "AUTOSCALE_OVERAGE": False,
                                  "STORAGE": False, "ON_DEMAND": False, "OTHER": False})

        world.con.execute("UPDATE allocation.config_cost_pool_policy SET Allocatable = TRUE WHERE PoolId = 'CAPACITY_IDLE'")
        world.con.execute("INSERT INTO allocation.config_workspace_mapping VALUES ('w', 'BU', 'T', 'CC', NULL)")
        world.init()
        self.assertTrue(world.scalar("SELECT Allocatable FROM allocation.config_cost_pool_policy WHERE PoolId = 'CAPACITY_IDLE'"))
        self.assertEqual(world.scalar("SELECT COUNT(*) FROM allocation.config_cost_pool_policy"), 7)
        self.assertEqual(world.scalar("SELECT COUNT(*) FROM allocation.config_workspace_mapping"), 1)

    def test_init_adds_columns_that_older_versions_did_not_have(self):
        world = AllocationWorld()
        world.con.execute("CREATE SCHEMA allocation")
        world.con.execute("CREATE TABLE allocation.dim_item (ItemId STRING, ItemName STRING)")
        world.con.execute("INSERT INTO allocation.dim_item VALUES ('kept', 'Kept')")
        world.init()
        columns = [r["column_name"] for r in world.rows("SELECT column_name FROM information_schema.columns WHERE table_schema = 'allocation' AND table_name = 'dim_item'")]
        self.assertEqual(columns, ["ItemId", "ItemName", "ItemType", "WorkspaceId", "IsActive"])
        self.assertEqual(world.scalar("SELECT ItemName FROM allocation.dim_item WHERE ItemId = 'kept'"), "Kept")


class SourceContractTests(unittest.TestCase):
    """The load reads these columns of FUAM and FCA. They must exist in the real tables."""

    @staticmethod
    def fca_columns():
        tables = {}
        for path in FCA_MODEL.glob("*.tmdl"):
            text = path.read_text(encoding="utf-8")
            entity = re.search(r"entityName: (\S+)", text)
            if not entity:
                continue
            columns = set(re.findall(r"sourceColumn: (\w+)", text))
            tables[entity.group(1)] = columns
        return tables

    def test_fca_columns_exist_in_the_cost_analysis_model(self):
        real = self.fca_columns()
        expected = {"cost.resources": "resources", "cost.subscriptions": "subscriptions", "cost.meters": "meters", "cost.focus_fabric": "focus_fabric"}
        for table, entity in expected.items():
            for column in SOURCE_TABLES[table]:
                with self.subTest(table=table, column=column):
                    self.assertIn(column, real[entity])

    def test_fuam_columns_exist_in_the_admin_monitoring_table_definitions(self):
        real = {}
        for module in ("core", "admin-monitoring"):
            catalog = yaml.safe_load(
                (FUAM_DEFINITIONS / module / "table_definitions.yaml").read_text(encoding="utf-8")
            )
            real.update({table["name"]: {column["name"] for column in table["columns"]}
                         for table in catalog["tables"]})
        for table, columns in SOURCE_TABLES.items():
            schema, name = table.split(".")
            if schema == "cost":
                continue
            for column in columns:
                with self.subTest(table=table, column=column):
                    self.assertIn(column, real[name])

    def test_the_module_only_reads_the_declared_source_tables(self):
        source = self.notebook_code()
        referenced = set(re.findall(r"\b(?:FROM|JOIN)\s+((?:core|adm|cost|capacity_metrics)\.\w+)", source))
        self.assertEqual(referenced, set(SOURCE_TABLES))

    def test_the_notebooks_never_use_a_three_part_table_name(self):
        # Fabric resolves FOS_Lakehouse.<schema>.<table> in a statement, but a later statement that expands a temporary
        # view built on it fails with REQUIRES_SINGLE_PART_NAMESPACE (seen on the first run in Fabric). <schema>.<table> works
        # in both cases, so the tables of another schema are read as <schema>.<table>.
        self.assertEqual(re.findall(r"\bFOS_Lakehouse\.\w+\.\w+", self.notebook_code()), [])

    def test_the_notebooks_register_their_views_from_dataframes(self):
        # In Fabric (Spark 4.1) a temporary view created by SQL text fails as soon as it is used when its text names a
        # schema-qualified table (a base64 decoding error inside the analyzer, seen on the second run in Fabric). A view
        # registered from a DataFrame keeps the plan that was resolved once and works.
        self.assertEqual(re.findall(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:GLOBAL\s+)?TEMP(?:ORARY)?\s+VIEW", self.notebook_code(), re.IGNORECASE), [])
        self.assertGreater(self.notebook_code().count(".createOrReplaceTempView("), 0)

    @staticmethod
    def notebook_code():
        return "\n".join(
            "".join(cell["source"])
            for path in (INIT_NOTEBOOK, LOAD_NOTEBOOK)
            for cell in json.loads(path.read_text(encoding="utf-8"))["cells"]
            if cell["cell_type"] == "code"
        )


if __name__ == "__main__":
    unittest.main()
