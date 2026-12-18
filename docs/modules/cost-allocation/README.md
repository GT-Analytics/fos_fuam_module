# Fabric Cost Allocation (optional module)

Allocates the **actual Azure cost of your Fabric capacities** (from the [Fabric Cost Analysis](../cost-analysis/README.md) module) to **workspaces, items, teams and business units** in proportion to their **CU consumption** (from Capacity Metrics History).

> [!IMPORTANT]
> **Allocated cost is a calculation, not an Azure bill.** The Azure cost of a capacity is a fact. The part of it that is attributed to a workspace is an estimate that follows a documented methodology ([Methodology](Methodology.md)). Everything the module cannot allocate with CU consumption (idle capacity, storage, autoscale, pause surcharges, days without consumption data, capacities it cannot map) stays visible as **not allocated**, and a set of checks proves that no cost is lost or counted twice. Never present an allocated figure as an invoice or as the cost the Azure bill shows for a workspace.

The module is **optional**. It reads tables produced by Admin Monitoring, Capacity Metrics History and Cost Analysis, and writes only to its own `allocation` schema.

## What you get

| Item | Purpose |
|---|---|
| `Init_Cost_Allocation_Lakehouse_Tables` (notebook) | Creates the `allocation` schema and tables in `FOS_Lakehouse` after each deployment. Safe to run again, never overwrites your settings. |
| `Load_Cost_Allocation` (notebook) | Classifies the Azure cost into cost pools, allocates it to items and workspaces, reconciles and validates the result. |
| `Load_Cost_Allocation_E2E` (pipeline) | Runs the notebook with parameters (`reload_days`, `display_data`, `fail_on_error`). Schedule it after the Capacity Metrics History, Admin Monitoring and Cost Analysis loads. |
| `Cost_Allocation_SM` (semantic model) | Direct Lake model over the `allocation` tables with the measures for allocated cost, Azure cost, reconciliation and data quality. |
| `allocation` tables | `config_*` (your settings), `dim_*`, `fact_*`, `validation_results`, `run_log`. See the [data dictionary](Architecture.md#tables-of-the-allocation-schema). |

## What it answers

* How much of our Fabric spend is consumed by each business unit, team, workspace and item, per day, month and capacity?
* How much of the capacity we pay for is idle, and what would a fully loaded allocation look like?
* Which part of the Azure cost cannot be attributed (and why), and is the allocation complete and consistent?

## How it works

```mermaid
flowchart LR
    subgraph FUAM[Admin Monitoring]
        D[adm.capacities / workspaces / active_items / domains / tags]
    end
    subgraph HISTORY[Capacity Metrics History]
        M[capacity_metrics_by_item_by_operation_by_day]
    end
    subgraph FCA[Cost Analysis]
        F[cost.focus_fabric + meters + resources]
    end
    M --> L
    D --> L
    F --> L
    C[(config_* tables<br/>policy, mapping, overrides)] --> L
    L{{Load_Cost_Allocation}} --> A[(allocation.dim_* / fact_* /<br/>validation_results / run_log)]
    A --> SM[Cost_Allocation_SM<br/>Direct Lake]
```

1. Every Azure cost line is classified into a **cost pool** (consumed capacity, idle capacity, pause surcharge, autoscale and overage, storage, On-Demand, other).
2. The pools that the policy marks as *allocatable* (by default only the **consumed capacity**) are spread over the items of the same capacity and day in proportion to their CU (s).
3. The business unit and team of a workspace come from your mapping table, otherwise from the Fabric domain of the workspace.
4. Everything else is reported as not allocated with its reason, and 24 checks reconcile the result with the source cost.

## Requirements

* **Capacity Metrics History** (`capacity-utilization-history`) deployed and loaded into `capacity_metrics.capacity_metrics_by_item_by_operation_by_day`. The separate Real-Time Intelligence Eventstream/Eventhouse does not produce this Delta table.
* **Admin Monitoring** deployed and loaded for `adm.capacities`, `adm.workspaces`, `adm.active_items`, `adm.domains_flatten` and `adm.workspace_tags`.
* **Cost Analysis** deployed and loaded for the Azure cost of the Fabric capacities (`cost.focus_fabric`).
* All three sources in the same schema-enabled `FOS_Lakehouse` as the allocation notebooks (the standard FOS deployment).
* The capacities you want to allocate are billed through Azure `Microsoft.Fabric/capacities` resources (F SKUs) and are visible in Admin Monitoring.

## Enable and use

1. **Deploy** the module: select `cost-allocation` to include it and its dependencies. If it is disabled in `config/release.yaml`, `all` does not select it.
2. **Check the capacity mapping** in `allocation.dim_capacity` (`MatchStatus`) and add overrides where needed.
3. **Map workspaces** to business units and teams in `allocation.config_workspace_mapping` (optional: the Fabric domain is used otherwise).
4. **Review the cost pool policy** in `allocation.config_cost_pool_policy` (optional).
5. **Run** `Load_Cost_Allocation_E2E`, then **schedule** it daily after the other FOS loads.
6. **Read** the results in `Cost_Allocation_SM`, starting with the reconciliation and data quality measures.

Details, commands and troubleshooting: [Deploy and use](Deploy_and_Use.md).

## Status of the capabilities

| Capability | Status |
|---|---|
| Cost pool classification, CU-share allocation to items, workspaces and business units | **Implemented and tested** on synthetic data (shipped notebooks executed on DuckDB, [Validation](Validation.md)) |
| Capacity matching by name, region and manual override | **Implemented and tested** |
| Reload window; automatic full recomputation when the policy, the meter classification, the overrides or the capacity mapping change, or when earlier history arrives; repair of a run that did not finish | **Implemented and tested** |
| 24 validation checks, run log | **Implemented and tested** |
| Independent review of the notebooks, the model, the wiring, the documentation and the tests | **Done**, findings fixed and covered by tests ([Validation](Validation.md#independent-review)) |
| Direct Lake semantic model | **Implemented.** TMDL loaded with the Tabular Object Model, references checked by tests. The DAX was **not executed** (no Power BI engine available), see [Validation](Validation.md#what-is-not-covered) |
| Execution on a Fabric Spark runtime | **Not executed** (no live Fabric). The SQL is restricted to a subset that Spark SQL and DuckDB share |
| Report on top of the semantic model | **Implemented**: `Cost_Allocation_Report`, 6 pages, 2 drill-through pages and a tooltip page ([Report](Report.md)). Checked on the deployed test workspace; drill-through and tooltips were not exercised interactively, see [Validation](Validation.md#report-validation) |
| Workload-aware allocation, storage allocation by item size, history of business unit assignments, CSV-driven mapping | **Proposed** ([improvements](Methodology.md#proposed-improvements-not-implemented)) |

## Documentation

* [Methodology](Methodology.md): data compatibility, formulas, cost pools, edge cases, assumptions and limitations
* [Architecture](Architecture.md): options evaluated, data model, semantic model, orchestration, report
* [Report](Report.md): pages, data sources, report-level measures, assumptions and limitations of the report
* [Deploy and use](Deploy_and_Use.md): enable, configure, operate, troubleshoot, remove
* [Validation](Validation.md): what was tested and how, what is not covered, checks to run on real data
* [Changelog](changelog.md)
