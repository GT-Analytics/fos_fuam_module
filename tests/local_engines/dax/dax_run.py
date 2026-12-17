"""Run DAX and MDX scenarios of the cost-allocation semantic model on a local Analysis Services engine.

Optional local step (see tests/local_engines/README.md), not part of the repository tests. Every scenario builds a
synthetic world with the helpers of tests/test_cost_allocation_logic.py (DuckDB), runs the shipped notebooks, exports
the allocation tables to JSON and lets dax_check evaluate the queries on an Import copy of the shipped model.

    python tests/local_engines/dax/dax_run.py                  # every scenario
    python tests/local_engines/dax/dax_run.py two_currencies   # one scenario

The engine must be running (start_engine.ps1) and dax_check must be built (dotnet build -c Release).
The port is DAX_ENGINE_PORT (default 52731).
"""

import datetime
import decimal
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO))

import tests.test_cost_allocation_logic as T  # noqa: E402

PORT = int(os.environ.get("DAX_ENGINE_PORT", "52731"))
DEFINITION = REPO / "src" / "modules" / "cost-allocation" / "Cost_Allocation_SM.SemanticModel" / "definition"
EXE = HERE / "bin" / "Release" / "net8.0" / ("dax_check.exe" if os.name == "nt" else "dax_check")
DATA = HERE / "data"
ENTITIES = [
    "dim_date", "dim_capacity", "dim_workspace", "dim_item", "dim_cost_pool", "dim_currency",
    "fact_cost_pool_daily", "fact_item_allocation_daily", "validation_results", "run_log",
]


def jsonable(value):
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def dump(world, path):
    data = {}
    for entity in ENTITIES:
        cursor = world.con.execute(f"SELECT * FROM allocation.{entity}")
        data[entity] = {
            "columns": [d[0] for d in cursor.description],
            "rows": [[jsonable(v) for v in row] for row in cursor.fetchall()],
        }
    Path(path).write_text(json.dumps(data), encoding="utf-8")


def run(name, world, queries):
    DATA.mkdir(exist_ok=True)
    data_path = DATA / f"{name}.json"
    queries_path = DATA / f"{name}.queries.json"
    dump(world, data_path)
    queries_path.write_text(json.dumps(queries), encoding="utf-8")
    print(f"##### {name}", flush=True)
    result = subprocess.run(
        [str(EXE), str(PORT), str(DEFINITION), str(data_path), str(queries_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    print(result.stdout.strip())
    if result.stderr.strip():
        print("STDERR:", result.stderr.strip()[:800])
    print(flush=True)
    return result.returncode


ALL_MEASURES = (
    'ROW("Allocated", [Allocated Cost], "AzureEffective", [Azure Effective Cost], "AzureBilled", [Azure Billed Cost], '
    '"AllocatedToItems", [Azure Cost Allocated to Items], "NotAllocated", [Azure Cost Not Allocated], '
    '"Coverage", [Allocation Coverage %], "Used", [Used Capacity Cost], "Idle", [Idle Capacity Cost], '
    '"IdlePct", [Idle Capacity %], "ReconDiff", [Reconciliation Difference], "ItemVsPool", [Item vs Pool Allocation Difference], '
    '"Status", [Reconciliation Status], "CU", [Consumption CU (s)], "CurrencyWarning", [Currency Warning], '
    '"Prev", [Allocated Cost Previous Month], "MoM", [Allocated Cost MoM %], "MTD", [Allocated Cost MTD])'
)


def q(name, dax=None, mdx=None):
    item = {"name": name}
    if dax:
        item["dax"] = dax
    if mdx:
        item["mdx"] = mdx
    return item


def _format_expressions():
    """measure name -> the formatStringDefinition expression of the shipped TMDL files (one line)."""
    expressions = {}
    for path in sorted((DEFINITION / "tables").glob("*.tmdl")):
        measure = None
        lines = path.read_text(encoding="utf-8").splitlines()
        index = 0
        while index < len(lines):
            line = lines[index]
            if line.startswith("\tmeasure "):
                header = line[len("\tmeasure "):]
                measure = header.split(" =")[0].strip().strip("'")
            if line.strip() == "formatStringDefinition =":
                block = []
                index += 1
                while index < len(lines) and lines[index].startswith("\t\t\t\t"):
                    block.append(lines[index].strip())
                    index += 1
                expressions[measure] = " ".join(block)
                continue
            index += 1
    return expressions


FORMATS = _format_expressions()


def fmt(measure):
    """DAX that shows the measure the way a report formats it (dynamic format string of the shipped model)."""
    expression = FORMATS.get(measure)
    if expression is None:
        return f'IF(ISBLANK([{measure}]), "(blank)", FORMAT([{measure}], "#,0.00"))'
    return f'IF(ISBLANK([{measure}]), "(blank)", FORMAT([{measure}], {expression}))'


EXTRA_MEASURES = (
    'ROW("FailedChecks", [Failed Checks], "WarningChecks", [Warning Checks], "DataQuality", [Data Quality Status], '
    '"LastLoad", [Last Successful Load], "LastStatus", [Last Run Status], "ActiveWorkspaces", [Active Workspaces], "ActiveItems", [Active Items], '
    '"CUHours", [Consumption CU-hours], "CUNoCost", [Consumption CU (s) without Cost], "UnattributedPct", [Unattributed Consumption %], '
    '"FullyLoaded", [Fully Loaded Cost], "IdleShare", [Idle Share Cost], "PctOfTotal", [Allocated Cost % of Total], "PerCUhour", [Allocated Cost per CU-hour], '
    '"Notice", [Allocation Notice])'
)


def standard_queries():
    return [
        q("all measures, no filter", "EVALUATE " + ALL_MEASURES),
        q("other measures (data quality, run log, consumption)", "EVALUATE " + EXTRA_MEASURES),
        q("by business unit (allocated and azure side by side)",
          'EVALUATE SUMMARIZECOLUMNS(workspace[BusinessUnit], "Allocated", [Allocated Cost], "Azure", [Azure Effective Cost], "CU", [Consumption CU (s)])'),
        q("by cost pool (allocated and azure side by side)",
          'EVALUATE SUMMARIZECOLUMNS(cost_pool[PoolName], "Allocated", [Allocated Cost], "Azure", [Azure Effective Cost], "Recon", [Reconciliation Status], "Used", [Used Capacity Cost], "Idle", [Idle Capacity Cost])'),
        q("currency slicer EUR", 'EVALUATE CALCULATETABLE(' + ALL_MEASURES + ', currency[BillingCurrency] = "EUR")'),
        q("currency slicer USD", 'EVALUATE CALCULATETABLE(' + ALL_MEASURES + ', currency[BillingCurrency] = "USD")'),
        q("as displayed: by business unit",
          'EVALUATE SUMMARIZECOLUMNS(workspace[BusinessUnit], "Allocated", ' + fmt("Allocated Cost") + ', "Azure", ' + fmt("Azure Effective Cost")
          + ', "PerCUh", ' + fmt("Allocated Cost per CU-hour") + ')'),
        q("as displayed: by currency",
          'EVALUATE SUMMARIZECOLUMNS(currency[BillingCurrency], "Allocated", ' + fmt("Allocated Cost") + ', "Azure", ' + fmt("Azure Effective Cost")
          + ', "Used", ' + fmt("Used Capacity Cost") + ', "Idle", ' + fmt("Idle Capacity Cost") + ', "Reconciliation", ' + fmt("Reconciliation Difference") + ')'),
    ]


def month_queries():
    months = lambda *ym: "TREATAS({" + ", ".join(str(m) for m in ym) + "}, 'calendar'[YearMonth])"
    row = 'ROW("Cur", [Allocated Cost], "Prev", [Allocated Cost Previous Month], "MoM", [Allocated Cost MoM %], "MTD", [Allocated Cost MTD], "Currency", [Allocation Currency])'
    shown = ('ROW("Cur", ' + fmt("Allocated Cost") + ', "Prev", ' + fmt("Allocated Cost Previous Month") + ', "MoM", ' + fmt("Allocated Cost MoM %") + ')')
    return [
        q("month 2026-02", f"EVALUATE CALCULATETABLE({row}, {months(202602)})"),
        q("month 2026-03", f"EVALUATE CALCULATETABLE({row}, {months(202603)})"),
        q("two non adjacent months 2026-01 and 2026-03", f"EVALUATE CALCULATETABLE({row}, {months(202601, 202603)})"),
        q("one workspace, month 2026-03",
          f"EVALUATE CALCULATETABLE({row}, {months(202603)}, workspace[WorkspaceId] = \"{T.WS1}\")"),
        q("one workspace, month 2026-03, as displayed",
          f"EVALUATE CALCULATETABLE({shown}, {months(202603)}, workspace[WorkspaceId] = \"{T.WS1}\")"),
        q("by month (matrix)",
          'EVALUATE SUMMARIZECOLUMNS(\'calendar\'[YearMonthLabel], "Allocated", [Allocated Cost], "Prev", [Allocated Cost Previous Month], "MoM", [Allocated Cost MoM %], "MTD", [Allocated Cost MTD])'),
        q("by month, as displayed",
          'EVALUATE SUMMARIZECOLUMNS(\'calendar\'[YearMonthLabel], "Allocated", ' + fmt("Allocated Cost") + ', "Prev", ' + fmt("Allocated Cost Previous Month")
          + ', "MoM", ' + fmt("Allocated Cost MoM %") + ')'),
    ]


def with_units(world):
    world.init()
    world.con.execute("INSERT INTO allocation.config_workspace_mapping VALUES (?, ?, ?, ?, ?)", [T.WS1, "Finance BU", "Team F", "CC1", None])
    world.con.execute("INSERT INTO allocation.config_workspace_mapping VALUES (?, ?, ?, ?, ?)", [T.WS2, "Sales BU", "Team S", "CC2", None])
    return world


def world_reference():
    world = with_units(T.shared_capacity_world())
    world.load()
    return world


def world_months(days_by_month):
    """One capacity, two workspaces; days_by_month = [(date_key, used cost)]. Consumption splits 1:2 between WS1 and WS2."""
    world = with_units(T.AllocationWorld())
    world.fuam_capacity(T.CAP_A, "cap-a")
    world.azure_capacity(10, "cap-a")
    world.subscription(1, "Subscription A")
    world.workspace(T.WS1, "Finance")
    world.workspace(T.WS2, "Sales")
    world.item("a1", "Finance notebook", T.WS1)
    world.item("c1", "Sales warehouse", T.WS2, "Warehouse")
    for date_key, cost in days_by_month:
        world.consume(date_key, T.CAP_A, T.WS1, "a1", 100)
        world.consume(date_key, T.CAP_A, T.WS2, "c1", 200)
        world.cost(date_key, 10, "used", cost)
        world.cost(date_key, 10, "idle", cost / 2)
    world.load()
    return world


def world_two_currencies():
    """cap-a is billed in EUR, cap-b in USD: both used by WS1 (EUR in February, USD in March) and WS2 (both in January)."""
    world = with_units(T.AllocationWorld())
    world.fuam_capacity(T.CAP_A, "cap-a")
    world.fuam_capacity(T.CAP_B, "cap-b")
    world.azure_capacity(10, "cap-a")
    world.azure_capacity(11, "cap-b")
    world.subscription(1, "Subscription A")
    world.workspace(T.WS1, "Finance")
    world.workspace(T.WS2, "Sales")
    world.item("a1", "Finance notebook", T.WS1)
    world.item("c1", "Sales warehouse", T.WS2, "Warehouse")
    world.consume(20260115, T.CAP_A, T.WS2, "c1", 100)
    world.cost(20260115, 10, "used", 100, currency="EUR")
    world.cost(20260115, 10, "idle", 40, currency="EUR")
    world.consume(20260215, T.CAP_A, T.WS1, "a1", 100)
    world.cost(20260215, 10, "used", 100, currency="EUR")
    world.cost(20260215, 10, "idle", 40, currency="EUR")
    world.consume(20260315, T.CAP_B, T.WS1, "a1", 100)
    world.cost(20260315, 11, "used", 50, currency="USD")
    world.cost(20260315, 11, "idle", 20, currency="USD")
    world.load()
    return world


def world_used_usd_idle_eur():
    """The consumed capacity is billed in USD (cap-a) and the idle capacity in EUR (cap-b)."""
    world = with_units(T.AllocationWorld())
    world.fuam_capacity(T.CAP_A, "cap-a")
    world.fuam_capacity(T.CAP_B, "cap-b")
    world.azure_capacity(10, "cap-a")
    world.azure_capacity(11, "cap-b")
    world.subscription(1, "Subscription A")
    world.workspace(T.WS1, "Finance")
    world.item("a1", "Finance notebook", T.WS1)
    world.consume(T.D1, T.CAP_A, T.WS1, "a1", 100)
    world.consume(T.D1, T.CAP_B, T.WS1, "a1", 100)
    world.cost(T.D1, 10, "used", 100, currency="USD")
    world.cost(T.D1, 11, "idle", 60, currency="EUR")
    world.load()
    return world


def world_unknown_currency():
    world = with_units(T.shared_capacity_world())
    world.cost(T.D1, 10, "used", 42, currency=None)
    world.load()
    return world


def world_unattributed_and_no_cost():
    """Consumption that has no workspace (200 CU on day 1) and a day without any cost (10 CU on day 2)."""
    world = with_units(T.shared_capacity_world())
    world.consume(T.D1, T.CAP_A, None, "x1", 200)
    world.consume(T.D2, T.CAP_A, T.WS1, "a1", 10)
    world.load()
    return world


SCENARIOS = {
    "reference": lambda: (world_reference(), standard_queries()),
    "unattributed": lambda: (world_unattributed_and_no_cost(), standard_queries()),
    "months_full": lambda: (world_months([(20260115, 100), (20260215, 200), (20260315, 300), (20260316, 30)]), month_queries()),
    "months_gap": lambda: (world_months([(20260115, 100), (20260315, 300)]), month_queries()),
    "two_currencies": lambda: (world_two_currencies(), standard_queries() + month_queries()),
    "used_usd_idle_eur": lambda: (world_used_usd_idle_eur(), standard_queries()),
    "unknown_currency": lambda: (world_unknown_currency(), standard_queries()),
}


if __name__ == "__main__":
    status = 0
    for scenario in sys.argv[1:] or list(SCENARIOS):
        world, queries = SCENARIOS[scenario]()
        status |= run(scenario, world, queries)
    sys.exit(status)
