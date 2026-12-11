# Cost Allocation architecture

How the module is built, which alternatives were evaluated, and what each table and measure is for. See [Methodology](Methodology.md) for the allocation logic itself.

## Architecture options evaluated

| # | Option | Verdict | Reason |
|---|---|---|---|
| 1 | SQL views over the FUAM and FCA tables, computed at query time | Rejected | Direct Lake does not read views and falls back to DirectQuery. No stored result to audit or reconcile. Capacity matching and checks do not fit in views. |
| 2 | Composite semantic model, allocation in DAX | Rejected | The two models have no shared key. Not reconcilable, expensive at query time, impossible to test outside of Power BI. |
| 3 | **Materialized Delta tables written by a notebook, Direct Lake semantic model on top** | **Chosen** | The result is stored, auditable and reconciled on every run. The logic is plain SQL that can be executed in tests. Direct Lake reads the tables without a copy. |
| 4 | Warehouse with stored procedures | Rejected | Adds an item type that FOS does not use, for no gain at this volume. |
| 5 | Dataflow Gen2 or pipeline copy activities | Rejected | Harder to review and test than SQL in a notebook. |
| 6 | Extend the existing FOS or FCA notebooks | Rejected | Breaks the independence of the module. The Cost Analysis module is synchronized from upstream and must not carry local logic. |

The chosen design is **curated Delta tables plus a Direct Lake model**. Views were not added: nothing needs them.

## Design rules

* **Independent.** The module reads `adm`, `capacity_metrics` and `cost` and writes only to `allocation`. A test checks that the notebooks never write to another schema. Installing the module changes no existing item of Admin Monitoring or Cost Analysis.
* **Optional.** `enabled: false` in `config/release.yaml`: it is not part of `all`. Selecting it adds its two dependencies.
* **Same conventions as FOS.** Module folders, deterministic item ids (`uuid3(NAMESPACE_DNS, "FOS" + name)`), schema-enabled `FOS_Lakehouse`, schema created by the initialization notebook, post-deployment job, tables of other schemas read as `<schema>.<table>` (never `FOS_Lakehouse.<schema>.<table>`), temporary views registered from DataFrames (`spark.sql("SELECT ...").createOrReplaceTempView(...)`, never `CREATE TEMP VIEW` with SQL text): in Fabric (Spark 4.1) a text view that names a schema-qualified table fails as soon as it is used, Direct Lake partitions with `schemaName`.
* **Nothing hard-coded.** No tenant, capacity, workspace or customer identifier in the notebooks, pipeline or model. Business assignments live in `config_*` tables.
* **Safe to rerun.** The initialization never overwrites settings, the load is idempotent.

## Items

| Item | Type | Folder in the workspace |
|---|---|---|
| `Init_Cost_Allocation_Lakehouse_Tables` | Notebook | Cost Allocation / Deployment |
| `Load_Cost_Allocation` | Notebook | Cost Allocation / Data Load |
| `Load_Cost_Allocation_E2E` | Data pipeline | Cost Allocation / Data Load |
| `Cost_Allocation_SM` | Semantic model (Direct Lake) | Cost Allocation / Reporting |

Files: `src/modules/cost-allocation/`, `config/modules/cost-allocation/` (module, deployment order and configuration), `cicd/modules/cost-allocation/item_src_config.yaml` (exporter), `data/modules/cost-allocation/current_cost_allocation_version.json`.

## Load flow

```mermaid
flowchart TD
    A[Capacities: FUAM ids to Azure resources, overrides] --> B[Reload window: fingerprint, source history, unfinished runs]
    B --> L1[run_log: STARTED]
    L1 --> C[dim_capacity, dim_workspace, dim_item]
    C --> D[Consumption of the window, cost lines classified into pools]
    D --> E[fact_cost_pool_daily]
    D --> F[fact_item_allocation_daily]
    E --> G[dim_cost_pool, dim_currency, dim_date]
    F --> G
    G --> H[27 validation checks]
    H --> I[run_log: SUCCEEDED or FAILED, exit summary]
```

* **Dimensions** are rebuilt completely on every run.
* **Facts** are recomputed from `from_key` onwards (`DELETE` then `INSERT` by `DateKey`). `from_key` is the first day of the last `reload_days` days. It is further back, or `0` (the whole history), when:
  * `reload_days` is `0`, or it is the **first successful run**: the whole history;
  * the **configuration fingerprint** differs from the last successful run: the whole history. The fingerprint covers the cost pool policy, the pool of every meter that has cost (state and flags of the Cost Analysis reference, and the overrides) and the resolved capacity mapping;
  * **the published facts no longer match their sources** for a day before the window: from the first such day. Before it chooses the window, the load compares every published day with `cost.focus_fabric` (number of lines, effective and billed cost) and with the capacity metrics (items and CU), and the cost allocated to items with the allocated cost of the pools. History that arrives late, a gap that is filled later, a correction or a deletion in the sources, and what a crashed or an overlapping run left half written are found this way. The comparison does not use `run_log`;
  * an **earlier run did not finish** (below): from the start of its window.
* **A run that did not finish** is repaired by the next one. `run_log` has one row per run: `STARTED` when it begins, then `SUCCEEDED` or `FAILED` (a validation check of severity ERROR failed, the pipeline fails when `fail_on_error` is true). A run that stops without updating its row stays `STARTED`. The next run reaches back to the start of the earliest `STARTED` or `FAILED` window after the last success, even when its own window is shorter. Only `SUCCEEDED` runs are the reference of the fingerprint. Do not run two loads at the same time: the comparison with the sources repairs what two overlapping runs leave behind, but there is no lock and Delta may fail one of two concurrent writers.
* **Publication is not atomic across tables** (Delta has no transaction across tables): between a failed run and the next successful one, the model can show a window that is partly rebuilt.

## Tables of the `allocation` schema

### Settings (yours, never overwritten by the load)

| Table | Columns | Use |
|---|---|---|
| `config_cost_pool_policy` | `PoolId`, `PoolName`, `Allocatable`, `AllocationBasis`, `SortOrder`, `Description` | Which pools are allocated. Seeded once with seven pools. |
| `config_workspace_mapping` | `WorkspaceId`, `BusinessUnit`, `Team`, `CostCenter`, `Comment` | Business unit, team and cost center of a workspace. One row per workspace. |
| `config_capacity_map_override` | `CapacityId`, `ResourceId`, `Comment` | Forces the Azure resource of a FUAM capacity. The resource must be a Fabric capacity; one row per capacity. |
| `config_meter_pool_override` | `MeterName`, `PoolId`, `Comment` | Moves a meter to another pool. One row per meter. |

### Dimensions (rebuilt by every load)

| Table | Key | Content |
|---|---|---|
| `dim_capacity` | `CapacityKey` | Billing entity: `R:<ResourceKey>` for an Azure resource, `C:<CapacityId>` for a FUAM capacity without Azure cost. `MatchStatus`, `MatchMethod`, `Note`, SKU, region, subscription. |
| `dim_workspace` | `WorkspaceId` | Name, type, domain, sub domain, tag, `BusinessUnit`, `Team`, `CostCenter`, `MappingSource`, `IsKnown`. Includes `(unattributed)`. |
| `dim_item` | `ItemId` | Name, type, workspace, `IsActive`. Includes `(unknown)`. |
| `dim_cost_pool` | `PoolId` | The policy as the load used it, plus any pool seen in the facts that the policy does not know (`IsConfigured = false`). |
| `dim_currency` | `BillingCurrency` | The currencies of the facts. `(unknown)` is the currency of cost lines that have no billing currency; `(none)` is the placeholder of consumption that has no cost (it carries no amount and is not counted as a currency by the model). |
| `dim_date` | `DateKey` | One row per day from the first to the last day of the facts, without gap. |

### Facts and results

| Table | Grain | Content |
|---|---|---|
| `fact_cost_pool_daily` | day, resource, subscription, currency, cost pool | `EffectiveCost`, `BilledCost`, `AllocatedCost`, `UnallocatedCost`, `UnallocatedReason`, `LineCount` |
| `fact_item_allocation_daily` | day, capacity, workspace, item, currency | `ConsumptionCU`, `ConsumptionShare`, `AllocatedCost`, `IdleShareCost`, `CostStatus` |
| `validation_results` | check | `CheckName`, `Severity`, `Status`, `Value`, `AffectedRows`, `Detail` of the last run; `WindowFromDateKey` tells what the check looked at (`0` is the whole history) |
| `run_log` | run | `RunId`, start and end, `Status`, reload window and reason, configuration fingerprint, first day of the cost and of the consumption at the time of the run, number of failed and warning checks |

Amounts are `DOUBLE`. Currencies are never mixed: every fact row has its `BillingCurrency`.

## Semantic model `Cost_Allocation_SM`

Direct Lake model over the SQL endpoint of `FOS_Lakehouse`, schema `allocation`, compatibility level 1606.

```mermaid
flowchart LR
    calendar --> item_allocation_daily
    capacity --> item_allocation_daily
    workspace --> item_allocation_daily
    item --> item_allocation_daily
    currency --> item_allocation_daily
    calendar --> cost_pool_daily
    capacity --> cost_pool_daily
    cost_pool --> cost_pool_daily
    currency --> cost_pool_daily
```

| Model table | Lakehouse table | Role |
|---|---|---|
| `calendar` | `dim_date` | Date table (marked as time) |
| `capacity` | `dim_capacity` | Billing entity |
| `workspace` | `dim_workspace` | Workspace with business unit and team (hierarchy *Business hierarchy*) |
| `item` | `dim_item` | Item |
| `cost_pool` | `dim_cost_pool` | Cost pool, sorted by `SortOrder` |
| `currency` | `dim_currency` | Billing currency: filters both fact tables |
| `item_allocation_daily` | `fact_item_allocation_daily` | Allocated cost and consumption |
| `cost_pool_daily` | `fact_cost_pool_daily` | Azure cost per pool with the allocated and not allocated part |
| `validation_results`, `run_log` | same | Data quality and freshness |

All relationships are many-to-one, single direction, from the facts to the dimensions. The two fact tables share `calendar`, `capacity` and `currency`. Only the item fact is related to `workspace` and `item`, only the pool fact to `cost_pool`.

**Design choices**

* The model reads only outputs, never the `config_*` tables.
* Amount columns are hidden: users work with measures, whose names say what they are: `Allocated Cost` (calculated) against `Azure Effective Cost` (actual). Every allocated measure carries a description, and `Allocation Notice` gives the text for a page footer.
* Relationships rely on referential integrity because two ERROR checks guarantee unique dimension keys and facts without orphan keys.
* **A measure never shows a number that would mislead.** The Azure cost has no workspace or item and the allocated cost has no cost pool, so a measure is **blank** when a filter that cannot apply to its table is active (hidden helpers `Azure Context Is Valid` and `Allocation Context Is Valid`): a matrix by workspace shows allocated cost but no Azure cost, instead of the same Azure total on every row. Monetary measures are also blank when the selection mixes several billing currencies, or mixes a currency with cost that has no currency (`Currency Warning` tells why); filter or split by `currency[BillingCurrency]`. The measures that choose one cost pool (`Used Capacity Cost`, `Idle Capacity Cost`, `Idle Capacity %`) check the currencies of the whole selection first.
* The currency symbol of a measure follows the single billing currency in context; otherwise it falls back to a plain number.
* `Item vs Pool Allocation Difference` and `Reconciliation Difference` are blank when the selection cannot be reconciled, and a blank amount is never read as 0; `Reconciliation Status` then reads **Not comparable** instead of OK.
* Time intelligence works for any selection of days: `Allocated Cost Previous Month` moves each selected day back one month, it does not need contiguous dates. It is shown in the billing currency of that earlier period, and `Allocated Cost MoM %` is only computed between two periods that have cost in the same currency.
* The connection is `Sql.Database("<FOS_LAKEHOUSE_SQL_ENDPOINT>...", "0000...")`. The deployment replaces it with the endpoint of the lakehouse of the target workspace, like for the other FOS models.

### Measures

| Display folder | Measures |
|---|---|
| Allocated cost (calculated) | `Allocated Cost`, `Idle Share Cost`, `Fully Loaded Cost`, `Allocated Cost % of Total`, `Allocated Cost MTD`, `Allocated Cost Previous Month`, `Allocated Cost MoM %`, `Allocated Cost per CU-hour`, `Allocation Notice` |
| Consumption | `Consumption CU (s)`, `Consumption CU-hours`, `Active Workspaces`, `Active Items` |
| Azure cost (actual) | `Azure Effective Cost`, `Azure Billed Cost`, `Used Capacity Cost`, `Idle Capacity Cost`, `Idle Capacity %` |
| Reconciliation | `Azure Cost Allocated to Items`, `Azure Cost Not Allocated`, `Allocation Coverage %`, `Reconciliation Difference`, `Item vs Pool Allocation Difference`, `Reconciliation Status` |
| Data quality | `Failed Checks`, `Warning Checks`, `Data Quality Status`, `Last Successful Load`, `Last Run Status`, `Consumption CU (s) without Cost`, `Unattributed Consumption %`, `Currency Warning` |

`Fully Loaded Cost` is `Allocated Cost + Idle Share Cost`: what a selection would cost if the idle capacity were spread by the same shares. `Idle Share Cost` is informational and is zero when the policy already allocates idle capacity.

## Orchestration

`Load_Cost_Allocation_E2E` has one activity (the notebook) and three parameters:

| Parameter | Default | Meaning |
|---|---|---|
| `reload_days` | 45 | Days recomputed on every run. `0` recomputes the whole history. Older days whose published result no longer matches their sources are recomputed as well. |
| `display_data` | false | Display the validation results in the notebook output. |
| `fail_on_error` | true | Fail the run when an ERROR check fails. |

Schedule it **once a day after** `Load_FOS_Data_E2E` (capacity metrics) and `Load Cost_Analysis E2E`. The pipeline does not call the other pipelines: the modules stay independent. Direct Lake picks the new data up when the model setting *Keep your Direct Lake data up to date* is on (the default); otherwise refresh the model after the load.

## Report blueprint (proposed)

Not shipped: a report definition that was never imported into Power BI could break the deployment of the module, and the measures were only evaluated on a local engine. A report built on the model could contain these pages. Put `[Allocation Notice]` in the footer of each page.

1. **Overview**: cards for Azure Effective Cost, Allocated Cost, Allocation Coverage %, Idle Capacity %, Reconciliation Status; allocated cost by month; allocated cost by business unit.
2. **Business units and workspaces**: matrix on *Business hierarchy* with Allocated Cost, % of total, MoM %, CU-hours, cost per CU-hour; slicers for month, capacity and business unit.
3. **Items**: table of the top items by allocated cost with item type, workspace and CU-hours.
4. **Capacities**: Azure Effective Cost, Used Capacity Cost, Idle Capacity Cost, Idle Capacity %, Allocated Cost and `MatchStatus` per capacity.
5. **Reconciliation and data quality**: cost by pool (`cost_pool[PoolName]`) with allocated and not allocated cost, `UnallocatedReason`, the table of `validation_results`, `Last Successful Load`, `Currency Warning`.

## Removal

Delete the four items of the *Cost Allocation* folder and drop the `allocation` schema (see [Deploy and use](Deploy_and_Use.md#remove-the-module)). Nothing else depends on them.
