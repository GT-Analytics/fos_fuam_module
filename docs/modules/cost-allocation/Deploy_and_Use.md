# Deploy and use Cost Allocation

How to enable the optional module, configure it, run it, read the results and remove it. For the logic behind the numbers see [Methodology](Methodology.md).

> [!IMPORTANT]
> Allocated cost is a calculation, not an Azure bill. Label it "allocated" everywhere you show it.

## Before you start

* Capacity Metrics History (`capacity-utilization-history`) has loaded `capacity_metrics.capacity_metrics_by_item_by_operation_by_day` in the shared, schema-enabled `FOS_Lakehouse`. The source is daily Capacity Metrics app history by item and operation. Allocation reads `DateKey` (a yyyyMMdd key castable to integer), `CapacityId`, `WorkspaceId`, `ItemId`, `ItemKind` and additive `TotalCUs` in CU seconds. Real-Time Intelligence Capacity Utilization events are not a substitute for this table.
* Admin Monitoring has loaded `adm.capacities`, `adm.workspaces`, `adm.active_items`, `adm.domains_flatten` and `adm.workspace_tags`.
* Cost Analysis has loaded `cost.focus_fabric`, `cost.meters`, `cost.resources` and `cost.subscriptions`. `cost.focus_fabric` must be nonempty to allocate Azure costs.
* The capacities you want to allocate are Azure `Microsoft.Fabric/capacities` resources (F SKUs) that Admin Monitoring can see.

The source tables must exist before the load runs. If tables exist but rows are missing, the load reports what is missing (`NO_CONSUMPTION_DATA_AT_ALL`, `COST_WITHOUT_CONSUMPTION_DATA`, ...) instead of allocating.

## 1. Enable the module

`all` selects the modules enabled in `config/release.yaml`. To deploy Cost Allocation when it is disabled there, select it explicitly.

**From the Deploy_FOS notebook.** Set `modules_to_deploy` in the parameter cell:

| Value | Deploys |
|---|---|
| `"cost-allocation"` | Cost Allocation plus Capacity Metrics History, Admin Monitoring, Cost Analysis and Core (existing items are updated in place) |

**From the GitHub workflows.** *Create or Update Feature Branch* and *Deploy FOS from Repo* have a `cost-allocation` scope.

**Control default inclusion.** Set `enabled: true` for `cost-allocation` in `config/release.yaml` to include it in `all`; set `enabled: false` to require explicit selection.

The deployment runs `Init_Cost_Allocation_Lakehouse_Tables` as a post-deployment job. It creates the `allocation` schema in `FOS_Lakehouse`, the tables and the default cost pool policy. Running it again is safe: tables are kept, missing columns are added, your settings are not touched.

The deployment replaces the placeholder connection of `Cost_Allocation_SM` with the SQL endpoint of `FOS_Lakehouse`, like for the other FOS semantic models.

A definitions-only import does not initialize the `allocation` tables or refresh the Direct Lake model. Do not treat item creation or a definition read-back as proof the report is ready; initialization, SQL endpoint metadata sync and model refresh are separate operations.

## 2. First run

Run `Load_Cost_Allocation_E2E` once with the defaults (`reload_days = 45`). The first run computes the **whole available history**, whatever `reload_days` is.

Look at the result in the pipeline output, or in `allocation.validation_results`:

* No ERROR check may fail. If one does, the run fails and the cause is in the notebook output.
* Read the WARN checks. They tell what could not be allocated ([troubleshooting](#troubleshooting)).
* **Refresh `Cost_Allocation_SM`** (Direct Lake needs to be re-framed to see the tables the load wrote; `Load_Cost_Allocation_E2E` only runs the notebook, it does not refresh the model). A report that still shows the figures of the previous load, or no data after the first run, needs this refresh.

## 3. Configure (optional but recommended)

The `config_*` tables are Delta tables. The SQL analytics endpoint is read-only, so edit them from a **notebook attached to `FOS_Lakehouse`** (Spark). Changes are picked up by the next run. A change of the policy, of the meter overrides or of the capacity mapping makes the next run recompute the whole history by itself.

### Check the capacity mapping

```sql
SELECT CapacityKey, CapacityName, MatchStatus, MatchMethod, Note
FROM allocation.dim_capacity
WHERE MatchStatus <> 'MATCHED';
```

`MatchStatus` is `MATCHED`, `FCA_ONLY` (Azure cost without FUAM capacity), `NO_COST_SOURCE` (FUAM capacity without Azure resource, for example a trial capacity), `AMBIGUOUS` (several Azure resources have the name), `OVERRIDE_INVALID` (the override of the capacity cannot be applied, see `Note`) or `NOT_A_CAPACITY` (another resource). To force a match, add **one row per capacity**; the resource must be an Azure Fabric capacity of the cost data. While a row exists for a capacity, the name match is not used for it:

```python
spark.sql("""
INSERT INTO allocation.config_capacity_map_override (CapacityId, ResourceId, Comment)
VALUES ('<FUAM capacity id>', '<Azure resource id of the capacity>', 'renamed in Fabric')
""")
```

### Map workspaces to business units

Without mapping, the business unit and team come from the Fabric domain and sub domain of the workspace, otherwise `Unmapped`.

```python
spark.sql("""
INSERT INTO allocation.config_workspace_mapping (WorkspaceId, BusinessUnit, Team, CostCenter, Comment)
VALUES ('<workspace id>', 'Finance', 'Controlling', 'CC-100', NULL)
""")
```

For many workspaces, upload a CSV (columns `WorkspaceId,BusinessUnit,Team,CostCenter,Comment`, in this order) to the Files section of the lakehouse and load it:

```python
df = spark.read.option("header", True).csv("Files/cost_allocation/workspace_mapping.csv")
df.write.mode("overwrite").insertInto("allocation.config_workspace_mapping")
```

### Review the cost pool policy

The default allocates only the consumed capacity. To allocate the idle capacity too (fully loaded allocation):

```python
spark.sql("UPDATE allocation.config_cost_pool_policy SET Allocatable = TRUE WHERE PoolId = 'CAPACITY_IDLE'")
```

Pools: `CAPACITY_USED`, `CAPACITY_IDLE`, `PAUSE_SURCHARGE`, `AUTOSCALE_OVERAGE`, `STORAGE`, `ON_DEMAND`, `OTHER`. Keep one row per pool.

### Move a meter to another pool

```python
spark.sql("""
INSERT INTO allocation.config_meter_pool_override (MeterName, PoolId, Comment)
VALUES ('<meter name as in cost.meters>', 'CAPACITY_USED', 'chargeback this meter as well')
""")
```

## 4. Schedule

Schedule `Load_Cost_Allocation_E2E` once a day, **after** `Load_Capacity_Metrics_E2E`, the Admin Monitoring inventory load and the Cost Analysis load. Parameters:

| Parameter | Default | Use |
|---|---|---|
| `reload_days` | 45 | Days recomputed on each run. Older days whose published result no longer matches their sources are recomputed as well, so a correction or a backfill of older cost does not need a manual reload. `0` recomputes the whole history (it is rarely needed). |
| `display_data` | false | Show the validation results in the notebook output. |
| `fail_on_error` | true | Fail the pipeline when an ERROR check fails. Set to false only to investigate. |

The Capacity Metrics app keeps about 14 days and Capacity Metrics History loads 3 days per run by default. If the history load misses days, the corresponding cost stays unallocated.

Do not run two loads at the same time, and do not schedule the pipeline while the FUAM or the Cost Analysis load is still running: the result of a run is only as complete as the data it reads. A run that is cancelled or fails is repaired by the next one, and so is what two overlapping runs left behind (the next run compares every published day with its sources).

## 5. Read the results

Open `Cost_Allocation_Report` (folder *Cost Allocation / Reporting*, see [Report](Report.md)), or build your own report on `Cost_Allocation_SM`, or use *Explore*. The report is a live connection to the model: refresh the model after a load to see new data. Start with the *Data integration* page, which shows the checks and the load history:

* `Reconciliation Status` must be OK, `Reconciliation Difference` 0.
* `Data Quality Status` should be OK; Warnings tell what is not allocated.
* `Last Successful Load` tells how fresh the data is.

Plain SQL on the SQL analytics endpoint works as well:

```sql
-- what is allocated and what is not (every unit of Azure cost is in one of the two)
SELECT BillingCurrency, SUM(EffectiveCost) AS AzureEffectiveCost,
       SUM(AllocatedCost) AS Allocated, SUM(UnallocatedCost) AS NotAllocated
FROM allocation.fact_cost_pool_daily
GROUP BY BillingCurrency;

-- allocated cost by month and business unit (a calculation, not an Azure bill)
SELECT d.YearMonth, w.BusinessUnit, f.BillingCurrency, SUM(f.AllocatedCost) AS AllocatedCost
FROM allocation.fact_item_allocation_daily f
JOIN allocation.dim_workspace w ON w.WorkspaceId = f.WorkspaceId
JOIN allocation.dim_date d ON d.DateKey = f.DateKey
GROUP BY d.YearMonth, w.BusinessUnit, f.BillingCurrency
ORDER BY d.YearMonth, w.BusinessUnit;
```

## Troubleshooting

All checks are listed in [Validation](Validation.md#checks-of-every-run). The ones you will meet first:

| Symptom | Check | What to do |
|---|---|---|
| Part of the Azure cost is not allocated, reason `UNMAPPED_CAPACITY` | `COST_OF_UNMAPPED_CAPACITIES` | The Azure capacity has no FUAM capacity of the same name: it is not monitored, or it was renamed. Check `dim_capacity`, add an override. |
| A FUAM capacity is `AMBIGUOUS` | `AMBIGUOUS_CAPACITY_MAPPING` | Several Azure resources have its name. Add a row to `config_capacity_map_override`. |
| A FUAM capacity is `OVERRIDE_INVALID` | `INVALID_CAPACITY_OVERRIDE` | `Note` in `dim_capacity` tells why: a row has no resource, the resource does not exist, is not a Fabric capacity, the FUAM capacity does not exist, or the capacity has two different resources. Fix or remove the row. The name match is not used as long as an override exists. |
| Cost stays unallocated with reason `NO_CONSUMPTION` | `COST_WITHOUT_CONSUMPTION_DATA` | No capacity metrics for those days: before FOS was deployed, or the history load did not run. Check `Load_Capacity_Metrics_E2E`. |
| Everything is unallocated | `NO_CONSUMPTION_DATA_AT_ALL` | The capacity metrics table is empty. Configure and run `Load_Capacity_Metrics_E2E` first. |
| The load succeeded but there is nothing in the facts | `NO_COST_DATA` | `cost.focus_fabric` has no cost line with a charge date: run the Cost Analysis load first. |
| Cost in the `OTHER` pool | `UNCLASSIFIED_METER_COST` | Meter that the Cost Analysis reference does not really know (its state is not GA or Preview, typically a new meter that Cost Analysis added itself), or without reference. Update Cost Analysis (new `Meters.csv`) or use `config_meter_pool_override`. |
| Cost lines are missing in the facts | `COST_WITHOUT_CHARGE_DATE` | Lines of `cost.focus_fabric` without a charge date belong to no day. Check the Cost Analysis load. |
| Cost under the currency `(unknown)` | `MULTIPLE_BILLING_CURRENCIES` | Cost lines have no billing currency in `cost.focus_fabric`. They are kept apart and never added to another currency. Check the Cost Analysis load. |
| Business unit `Unmapped` | none | Add the workspace to `config_workspace_mapping`, or assign the workspace to a Fabric domain. |
| A workspace has the wrong business unit | `DUPLICATE_WORKSPACE_MAPPING` | The workspace has several rows. Keep one. |
| The run fails with "Cost allocation validation failed" | any ERROR check | Open `validation_results`. An ERROR means that numbers cannot be trusted (or that the semantic model keys are broken). Do not report them until it is understood. The next run rebuilds the window that failed. |
| A run was cancelled or crashed | none | Its row in `run_log` stays `STARTED`. Run the pipeline again: it reaches back to the start of that run's window. Do not run two loads at the same time. |
| The run recomputed more than `reload_days` | none | Expected on the first run, when the policy, a meter classification, an override or the capacity mapping changed, and when older cost or consumption changed in the sources or was never published. `ReloadReason` in `run_log` tells which. |
| A measure is blank in the report | none | By design where the number would mislead: the selection mixes billing currencies (filter or split by currency), or a workspace or item filter is applied to a measure of the Azure cost, or a cost pool filter to an allocated measure. |

## Remove the module

1. Delete the items of the *Cost Allocation* folder (report, semantic model, pipeline and the two notebooks), or run `fab rm` on them.
2. In a notebook attached to `FOS_Lakehouse`: `DROP SCHEMA IF EXISTS allocation CASCADE`.
3. If you deploy `all`, set `enabled: false` for `cost-allocation` in `config/release.yaml`. If you deploy an explicit list, omit `cost-allocation` from it.

The allocation load does not write to Admin Monitoring, Capacity Metrics History or Cost Analysis tables, so nothing else needs to be removed.

## For maintainers

* **Publish:** *Sync to FOS Release Repo* with module `cost-allocation` copies only the allocation payload (`config`, `data`, `src` and `docs/modules/cost-allocation`), not its dependencies or the release-owned `config/release.yaml`. Publish it alongside compatible Core, Capacity Metrics History, Admin Monitoring and Cost Analysis payloads. In the release manifest, declare the history module before Admin Monitoring and Cost Allocation, and put Cost Allocation after its dependencies. Check `compose_release.py --module cost-allocation` on the release repository before deploying.
* **Validate:** `python -m unittest discover -s tests -p "test_*.py"` and `python cicd/release/compose_release.py --module cost-allocation --output <folder>`. The tests need `pyyaml` and `duckdb` (`pandas` and `pyarrow` for the check of the FUAM table definitions).
* **Edit the logic:** the SQL lives in the notebooks. Keep it within the subset that both Spark SQL and DuckDB run, and extend `tests/test_cost_allocation_logic.py` with a scenario.
* **Export from a workspace:** `update-resources` with module `cost-allocation` replaces the files of the module with the items of the development workspace (set in `cicd/modules/cost-allocation/item_src_config.yaml`). The semantic model then contains the real SQL endpoint instead of the placeholder; the deployment replaces whatever it finds.
