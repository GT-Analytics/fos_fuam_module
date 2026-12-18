# Validation of the Cost Allocation module

What was tested, how, with which result, and what was **not** covered. No real tenant data was used: the test data is synthetic, and the one deployment to Fabric described below ran on empty tables.

Statuses: **Tested** (executed here, result below), **Checked** (structure verified, not executed), **Not covered** (could not be done, see [What is not covered](#what-is-not-covered)). The tests, the Spark run and the DAX run used **synthetic data only**; one deployment to a test workspace followed, see [Deployment to a test workspace](#deployment-to-a-test-workspace).

## Summary

| Layer | How | Status |
|---|---|---|
| Allocation logic (SQL of the shipped notebooks) | The notebooks are executed cell by cell on DuckDB over synthetic FUAM and FCA tables | **Tested**: 82 tests (scenarios, review findings, initialization, source contracts) |
| Independent computation | 25 seeded random worlds compared with a Python computation that uses no SQL; 10 random worlds prove that a windowed reload equals a full reload | **Tested** (2 tests) |
| Spark and Delta | The same notebooks are run on a local Spark 3.5 with Delta 3.2 (the engines of Fabric Runtime 1.3) and every output table is compared with the DuckDB run | **Tested locally**: 14 worlds on the previous version of the notebooks and 8 of them again on the final version, all identical (see [below](#spark-and-delta-run)) |
| Module integrity (files, wiring, model against tables, pipeline against notebook, DAX references and guards, documentation) | Tests on the real files | **Tested**: 17 tests |
| Shared FOS infrastructure | Existing and extended tests: schema ownership, explicit composition (`cost-allocation` includes its dependencies, including Capacity Metrics History) | **Tested** |
| Semantic model structure | TMDL folder loaded with the Tabular Object Model: 10 tables, 9 relationships, 39 measures (7 hidden helpers), 1 hierarchy | **Checked** (local step, see [below](#semantic-model-with-the-tabular-object-model)) |
| DAX evaluation | The model is loaded with the synthetic tables into a local Analysis Services engine (the one of Power BI Desktop) and the measures are evaluated in single-currency and multi-currency tenants | **Tested locally** (see [below](#dax-evaluation-on-a-local-engine)) |
| Fabric deployment | One deployment to a test workspace on an F16 capacity; the Init notebook ran and the deployed model was queried | **Tested, partly** (see [below](#deployment-to-a-test-workspace)): Load, pipelines, real data, Direct Lake on data **not covered** |
| Independent review | Two read-only reviews of the notebooks, the model, the wiring, the documentation and the tests by a second reviewer | **Done**, findings fixed (see [below](#independent-review)) |

Full suite of the repository at the time of writing: **153 tests, all passed** (`python -m unittest discover -s tests -p "test_*.py"`, Python 3.13, DuckDB 2.0.1). 99 of them belong to this module (82 + 17). `python cicd/release/compose_release.py` passes for the default release and with `--module cost-allocation`.

## How the notebooks are tested

`tests/notebook_runner.py` runs the **shipped** `notebook-content.ipynb` files, not a copy of their logic:

* A `FakeSpark` object forwards `spark.sql(...)` to DuckDB. It removes `USING DELTA` and backticks and rewrites `ADD COLUMNS (...)` to `ADD COLUMN ...`; `spark.table`, `collect`, `USE` and temporary views behave as in Spark for what the notebooks use.
* The cells run in order in one namespace. `%%configure` cells are skipped. `notebookutils.notebook.exit` ends the run and returns its JSON summary. The parameter cell can be overridden like a pipeline would do, and `date.today()` is fixed.
* The tests create the source tables (`adm`, `capacity_metrics`, `cost`) with the exact columns the load reads. Two tests verify those columns against the **real** definitions: `table_definitions.snappy.parquet` of Admin Monitoring and the Cost Analysis semantic model.

DuckDB is not Spark. To keep the SQL portable it is restricted to constructs both engines run the same way (no `QUALIFY`, `NULLIF` for divisions, `CAST(... AS STRING)`, explicit column lists, calendar rows generated in Python). Because the restriction is a belief, the same notebooks were also run on Spark and Delta and compared with DuckDB, see [Spark and Delta run](#spark-and-delta-run).

## Scenarios covered

| Behaviour | Expected result |
|---|---|
| Two workspaces share a capacity | Cost of the consumed capacity split by CU share: 40 / 60 (item level 30 / 10 / 60) |
| Idle capacity | Not allocated (`POLICY`), visible, with its informational share |
| Fully loaded policy | Idle capacity allocated too: 64 / 96, nothing left over |
| Every pool, every meter kind | Pool totals equal the source, allocated plus not allocated equals the cost |
| Billed cost against effective cost | Both kept, the allocation uses the effective cost |
| Day with cost but no consumption | Cost unallocated (`NO_CONSUMPTION`) + warning |
| Day with consumption but no cost | Items listed with 0 allocated, `NO_COST` |
| Azure capacity not monitored, trial capacity, reservation | `FCA_ONLY`, `NO_COST_SOURCE`, `NOT_A_CAPACITY`, never estimated |
| Same name for two Azure resources | `AMBIGUOUS` until an override is added; the region resolves two regions |
| Workspace moving between capacities | Cost follows the consumption day by day |
| Capacity recreated with the same name | One billing entity |
| Two billing currencies | Allocated per currency |
| Consumption without workspace | Own `(unattributed)` share |
| Identifier case and spaces differ between FUAM tables | Normalized, nothing is lost |
| Business unit | Mapping table, then Fabric domain, then `Unmapped` |
| Meter override, wrong pool id, duplicated pool in the policy, conflicting meter overrides | Applied or merged, warned, never double counted |
| Meter that Cost Analysis added itself (state "Unknow", guessed `Included` flag), meter without reference | Pool `OTHER`, not allocated, warned (`UNCLASSIFIED_METER_COST`) |
| A meter or a flag changes in the meter reference | The whole history is recomputed |
| On-Demand meter that still has the category of an older installation (its name ends with `OD On-Demand Usage CU`) | Pool `ON_DEMAND`, not storage, even when storage is allocatable |
| Cost lines without a charge date | In no fact, reported with their amount (`COST_WITHOUT_CHARGE_DATE`) |
| Negative cost lines | Allocated and warned |
| Reload twice, windowed reload | Same result as a full reload |
| First run, change of policy, mapping or overrides | Whole history recomputed |
| History that arrives after the window: first run on empty sources, a backfill, a gap between two published days that is filled later, a correction of an old day | Found by comparing every published day with its sources; recomputed from the first day that differs, nothing stays missing or stale |
| A run that is interrupted or fails its validation | Logged `STARTED` or `FAILED`; the next run reaches back to the start of that window and rebuilds it, even when its own window is much shorter |
| Two runs that overlap: one succeeds, the other deletes facts and crashes later | The next run repairs the facts (the log cannot tell, the comparison with the sources can) |
| Same name and no known region on either side | `AMBIGUOUS`, never a match by two empty regions |
| Capacity override with a row without resource (even next to a valid row), an unknown resource, a resource that is not a capacity, an unknown FUAM capacity or two different resources | Reported (`INVALID_CAPACITY_OVERRIDE`), `OVERRIDE_INVALID`, not allocated, no fallback to the name |
| Two assignments for one workspace | One complete assignment is used (never a mix of two), warned |
| Cost without a resource in two subscriptions | Kept per subscription |
| Day with cost but only in pools that the policy does not allocate | `NO_ALLOCATABLE_COST`, not `ALLOCATED` |
| Table of an older version with another column order | The calendar is loaded with a column list |
| Errors that offset each other: across currencies, between two cost pools, a lost line with an offsetting amount | `POOL_TOTAL_MATCHES_SOURCE` fails (reconciled per day, resource, subscription and currency, and again per cost pool; effective cost, billed cost and number of lines) |
| Cost shifted between two items, or CU consumption shifted between two items, with the capacity total unchanged | `ITEM_ALLOCATION_FOLLOWS_SHARE` and `CONSUMPTION_MATCHES_SOURCE` fail |
| A small error on a large total, rounding noise on a large total | A cent is an error up to totals of 1e9; the noise of a sum of doubles is not (tolerance: 0.000001 or 0.00000000001 of the amount) |
| Cost line without a billing currency | Kept under the currency `(unknown)`, never added to another currency, warned; `(none)` stays the placeholder of consumption without cost |
| Diagnostics over several currencies (cost without a date, coverage) | No amount is added up across currencies: the Value is empty and the Detail lists every currency |
| A warning about an old day (unclassified meter) after the window has moved | Still reported: warnings describe the whole published history |
| A load with no cost at all | Warned (`NO_COST_DATA`), never a silent success |
| Capacity day with cost in two currencies | Warned (`CAPACITY_BILLED_IN_SEVERAL_CURRENCIES`) |
| Currency dimension | Lists every currency of the facts |
| Failed run | Logged `FAILED`, not the reference of the next run |
| Calendar | One row per day, without gap |
| Tampered facts or dimensions | The matching ERROR checks fail and the run raises (or is reported when `fail_on_error` is false) |
| No data at all, no consumption anywhere | Reported, nothing estimated |
| Initialization | Creates the tables, seeds the policy once, never overwrites settings, adds missing columns |

## Checks of every run

The load stores these 27 checks in `allocation.validation_results` (9 ERROR, 16 WARN, 2 INFO). A failed **ERROR** check fails the run. **WARN** checks never fail it. **INFO** checks give figures.

* The ERROR checks of the facts look at the days that were recomputed. The dimension checks, the WARN checks and the INFO checks look at **everything that is published**, so that an old problem stays visible when the window moves. `WindowFromDateKey` tells what a check looked at (`0` is the whole history).
* Amounts of different billing currencies are never added up. When a check concerns several currencies its `Value` is empty and its `Detail` lists the amount of every currency.
* An amount is compared with another one with a tolerance of 0.000001 or of 0.00000000001 of the amount, whichever is larger: the order of a sum of doubles changes its last digits, a cent is still an error up to totals of 1e9.

| Check | Severity | Meaning |
|---|---|---|
| `POOL_TOTAL_MATCHES_SOURCE` | ERROR | For every day, resource, subscription and currency, the effective cost, the billed cost and the number of lines of `fact_cost_pool_daily` equal those of `cost.focus_fabric`, and for every cost pool they equal those of the classified cost lines: nothing lost, nothing counted twice, no error hidden by an offsetting one, nothing moved to another pool |
| `ALLOCATED_PLUS_UNALLOCATED_EQUALS_COST` | ERROR | On every pool row, allocated plus not allocated equals the cost |
| `ITEM_ALLOCATION_MATCHES_POOL_ALLOCATION` | ERROR | Per capacity, day and currency, the cost allocated to items equals the allocated cost of the pools |
| `SHARES_SUM_TO_ONE` | ERROR | The consumption shares of a capacity day add up to 100% |
| `ALLOCATED_NOT_ABOVE_ALLOCATABLE` | ERROR | No more cost is allocated than the policy allows |
| `CONSUMPTION_MATCHES_SOURCE` | ERROR | For every day, capacity, workspace and item, the CU consumption of `fact_item_allocation_daily` equals the capacity metrics: nothing lost, counted twice or moved to another item |
| `ITEM_ALLOCATION_FOLLOWS_SHARE` | ERROR | Every item has the share of its capacity day (its CU divided by the CU of the capacity) and receives exactly that share of the allocated cost of the pools |
| `DIMENSION_KEYS_ARE_UNIQUE` | ERROR | The relationships of the semantic model need unique dimension keys (capacity, workspace, item, cost pool, date, currency) |
| `FACT_KEYS_EXIST_IN_DIMENSIONS` | ERROR | No fact row points to a missing dimension member |
| `COST_WITHOUT_CHARGE_DATE` | WARN | Cost lines without a charge date: they are in no fact, their amount is reported here per currency |
| `INVALID_CAPACITY_OVERRIDE` | WARN | A capacity override that cannot be applied: a row without resource, an unknown resource, a resource that is not a capacity, an unknown FUAM capacity, several resources (see `Note` in `dim_capacity`) |
| `DUPLICATE_WORKSPACE_MAPPING` | WARN | A workspace has several rows in `config_workspace_mapping` (one complete row is used) |
| `CONFLICTING_METER_OVERRIDE` | WARN | A meter has several rows with different pools in `config_meter_pool_override` |
| `CAPACITY_BILLED_IN_SEVERAL_CURRENCIES` | WARN | Capacity days with cost in more than one currency (their consumption is repeated per currency) |
| `DUPLICATE_POOL_POLICY` | WARN | A pool has several rows in `config_cost_pool_policy` (merged) |
| `UNKNOWN_POOL_IN_OVERRIDE` | WARN | An override uses a pool that is not in the policy |
| `COST_OF_UNMAPPED_CAPACITIES` | WARN | Allocatable cost of Azure capacities without a FUAM capacity |
| `COST_WITHOUT_CONSUMPTION_DATA` | WARN | Allocatable cost of days without CU consumption |
| `AMBIGUOUS_CAPACITY_MAPPING` | WARN | FUAM capacities whose name matches several Azure resources |
| `UNCLASSIFIED_METER_COST` | WARN | Cost of meters in the pool `OTHER`: meters that the Cost Analysis reference does not really know (state other than GA or Preview, for example the meters that Cost Analysis adds itself), meters without reference, meters that the flags cannot classify |
| `UNATTRIBUTED_WORKSPACE_CONSUMPTION` | WARN | CU consumption that has no workspace |
| `MULTIPLE_BILLING_CURRENCIES` | WARN | More than one billing currency, or cost lines without a billing currency (kept under the currency `(unknown)`) |
| `NEGATIVE_COST_LINES` | WARN | Credits, refunds or adjustments |
| `NO_COST_DATA` | WARN | `cost.focus_fabric` has no cost line with a charge date: there is nothing to allocate (the Cost Analysis load did not run) |
| `NO_CONSUMPTION_DATA_AT_ALL` | WARN | There is cost but no consumption at all |
| `CONSUMPTION_WITHOUT_COST` | INFO | CU consumption of capacity days with no cost |
| `ALLOCATION_COVERAGE` | INFO | Share of the Azure effective cost that is allocated to items |

## DAX evaluation on a local engine

The measures were **executed** on the Analysis Services engine of Power BI Desktop, started as a private local instance. The model is a Direct Lake model and needs OneLake, so it was loaded as an **Import copy**: the TMDL folder is read with the Tabular Object Model, every table becomes a calculated table (`DATATABLE`) that holds the rows the notebooks produced on a synthetic world, and the measures, the relationships, the hierarchy and the dynamic format strings are the ones of the shipped files. DAX queries (`EVALUATE`, and `FORMAT` with the dynamic format string of the measure to see what a report shows) run on that copy. The tools are in [`tests/local_engines`](../../../tests/local_engines/README.md).

| Scenario (synthetic) | What was evaluated | Result |
|---|---|---|
| Reference tenant: one currency, two workspaces in two business units, idle capacity | Every measure without a filter, by business unit, by cost pool, with a currency slicer; every other measure (data quality, run log, consumption) | Allocated 100, Azure 160, coverage 62.5%, idle 37.5%, reconciliation 0 and `OK`. By business unit the allocated cost is shown and the Azure cost is blank (no workspace on the Azure bill); by cost pool the Azure cost is shown and the allocated cost is blank, status `Not comparable` |
| Unattributed consumption and a day without cost | Data quality measures | 16.5% unattributed, 10 CU without cost, status `Warnings`, the unattributed share is allocated to `Unmapped` |
| Three months, and a month without data between two months | Previous month, change, month to date, one month, two months that are not adjacent, one workspace | The same days one month earlier are compared; a month without data gives a blank change, never `-100%` |
| Two capacities billed in EUR and in USD | Mixed selection, currency slicer, previous month across a change of currency | Amounts of two currencies are blank together with a warning text, each currency is correct alone; the previous month is shown in its own currency (`$50.00` next to `€100.00`) and no change is computed between them |
| Used capacity billed in USD, idle capacity billed in EUR | Idle capacity % | Blank for the mixed selection (it combined the two currencies before the fix), correct for each currency |
| One cost line without a billing currency next to EUR | Mixed selection | Blank with a warning (the 42 of unknown currency were displayed as euros before the fix); `(unknown)` is shown by itself without a currency symbol |

Running the measures reproduced four defects before they were fixed and showed one more that had gone unnoticed (the previous month was formatted with the currency of the current month): see [Independent review](#independent-review). Dynamic format strings were evaluated with `FORMAT`; **Power BI itself was not run**, so how a visual applies a format string is not covered.

The Spark and DAX runs are local steps: they need Spark with Java, or Power BI Desktop, and they do not run in the repository tests.

## Spark and Delta run

The same notebooks were run on a local Spark 3.5.3 with Delta 3.2.1 (the engines of Fabric Runtime 1.3) and compared with DuckDB. For every world the source tables are created on both engines with the same rows and the two notebooks run on both; `NotebookRunner` is given the real `spark` session instead of `FakeSpark`, and the SQL of the notebooks is not rewritten. (The first version of the notebook read other schemas as `FOS_Lakehouse.<schema>.<table>` and this harness removed that prefix; the notebook now uses `<schema>.<table>`, which is identical apart from the prefix, see [Deployment to a test workspace](#deployment-to-a-test-workspace).) After every run **every table of the schema `allocation`** is compared row by row (amounts with the tolerance of the checks; timestamps and run ids are ignored), together with the JSON summary of the run. The tools are in [`tests/local_engines`](../../../tests/local_engines/README.md).

| Worlds that ran on Spark | Result |
|---|---|
| The reference world (one capacity, two workspaces, idle capacity) | Identical |
| Windowed reload: late data inside the window, a day outside of it that must not be touched | Identical |
| Change of the policy: whole history recomputed, window again afterwards | Identical |
| A correction of an old day and a gap that is filled later: found by the comparison with the sources | Identical |
| Cost line without a billing currency, consumption without cost | Identical |
| On-Demand meter with the category of an older installation | Identical |
| Diagnostics over two currencies (cost without a date, coverage) | Identical |
| A warning about an old day after the window moved | Identical |
| A capacity override with a row without resource | Identical |
| A load without any cost | Identical |
| Two random worlds (seeds 3 and 7) | Identical |

That is 14 worlds: the reference world, 11 scenario tests of `tests/test_cost_allocation_logic.py` (the table above names them by behaviour) and 2 random worlds. They ran on the version of the notebooks that created its temporary views with SQL text. After the findings of the first Fabric runs (see [Deployment to a test workspace](#deployment-to-a-test-workspace): views registered from DataFrames, recognition of a capacity by its display name) a series of **8 worlds** was run again on the final notebooks, with `tests/local_engines/spark_differential.py`, the SQL not rewritten: the reference world, 6 scenario tests (reload window, change of the policy, correction of an old day, gap filled later, cost without currency, override without resource) and one random world. Every comparison was identical (about 32 minutes). The other 6 worlds were not run again on the final version.

What this shows: the constructs that DuckDB and Spark could treat differently (the full outer joins of the reconciliations and of the comparison with the sources, the scalar subquery with `COALESCE` and a `TIMESTAMP` literal in the `WHERE` of the run log query, `UPDATE ... now()`, `GREATEST`, `ROW_NUMBER` ordered by `COALESCE`, `ALTER TABLE ... ADD COLUMNS`, temporary views, `DELETE` and `INSERT` on Delta tables) run unchanged on Spark and Delta and give the same rows.

What it does not show: the Fabric runtime itself (name resolution, as the first Fabric run showed, schema-enabled lakehouses, V-Order), volume and performance, and concurrent sessions. A local Spark takes about two minutes for one load of these tiny tables, mostly the Delta commits.

## Semantic model with the Tabular Object Model

The TMDL folder was loaded with `TmdlSerializer.DeserializeDatabaseFromFolder` of `Microsoft.AnalysisServices.Tabular` 19.112 (this check is not part of the repository test suite because it needs the .NET libraries). Result: compatibility level 1606, 10 Direct Lake tables, 9 many-to-one relationships, 39 measures (7 of them hidden helpers), 1 hierarchy. The same check passes on the existing Cost Analysis model, which proves that the loader accepts what Fabric exports. To repeat it:

```csharp
using Microsoft.AnalysisServices.Tabular;
var database = TmdlSerializer.DeserializeDatabaseFromFolder(@"src\modules\cost-allocation\Cost_Allocation_SM.SemanticModel\definition");
Console.WriteLine($"{database.Model.Tables.Count} tables, {database.Model.Relationships.Count} relationships");
```

The repository tests additionally verify that every column of the model exists in the lakehouse table with a compatible type, that the model reads every output table and no `config_*` table, that relationship columns exist and point from a fact to a dimension, that every `table[column]` and `[measure]` reference of a measure resolves, that every monetary sum is guarded against mixed currencies and against filters that cannot apply to its table, and that both fact tables are related to the currency dimension.

## Independent review

A second reviewer examined the module twice, **read-only**: the notebooks (logic and portability of the SQL to Spark), the semantic model (DAX, Direct Lake), the wiring, the documentation and the tests. Every finding that could be reproduced was first written as a **failing test**, then fixed. The second round was done on the result of the first one and looked mainly for defects that the fixes had introduced.

### First review

| Finding | Fix |
|---|---|
| Cost lines without a charge date vanished from the facts and from the reconciliation, which still passed | Reported with their amount (`COST_WITHOUT_CHARGE_DATE`) |
| A run that failed or stopped after it had deleted a window left days missing; a later run with a shorter window never rebuilt them | Runs are logged `STARTED`, then `SUCCEEDED` or `FAILED`; the next run reaches back to the start of the earliest window that did not succeed |
| A first run on empty sources became the baseline, so history that arrived later than the window stayed missing | The first day of the cost and of the consumption is recorded; a run that sees earlier history recomputes everything |
| Two unknown regions were treated as equal, which selected one of two resources of the same name | A region match needs a region |
| Overrides that name an unknown resource, a resource that is not a capacity or two resources were used or silently replaced by the name match | Validated, `OVERRIDE_INVALID`, `INVALID_CAPACITY_OVERRIDE`, never a fallback |
| Meters that Cost Analysis adds itself (state "Unknow", `Included` guessed) were allocated as consumed capacity | Only meters of state GA or Preview are trusted, the others go to `OTHER` and are reported |
| A change in the meter reference left old days with the old pool | The pool of every meter that has cost is part of the fingerprint |
| In the semantic model, currency and workspace filters could produce sums of several currencies or repeat the Azure cost for every workspace, and the reconciliation said OK when it was not comparable | Shared currency dimension, monetary measures blank when currencies are mixed or when a filter cannot apply, status `Not comparable` |
| Reconciliation compared one net total with a relative tolerance | Per day, resource, subscription and currency, absolute tolerance, effective cost, billed cost and number of lines |
| Two assignments of one workspace were mixed field by field | One complete row is used and reported |
| Cost without resource of several subscriptions was summed under one subscription | The subscription is part of the grain |
| The calendar was inserted by position into a table that an older version had created | Insert with a column list |
| A day with only idle cost was reported `ALLOCATED` | `NO_ALLOCATABLE_COST` |
| The previous-month measure fails for a selection of days that is not contiguous | Each selected day is moved back one month (`EDATE`, `TREATAS`) |
| Two documentation statements were wrong | Corrected (DAX syntax is not parsed; a time zone shift can also move cost across months) |
| CU consumption is counted once per currency for a capacity day with cost in two currencies | **Not redesigned**: an Azure resource is billed in one currency. Reported (`CAPACITY_BILLED_IN_SEVERAL_CURRENCIES`) and documented |
| Publication of the facts is not atomic: stage, validate, then swap | **Not implemented**: Delta has no transaction across tables. The failure is visible (failed pipeline, `run_log`) and the next run rebuilds the window |

One more defect was found while reasoning about the DAX against realistic data, and fixed: consumption without cost has the placeholder currency `(none)`, which would have counted as a second currency and blanked every allocated measure in a single-currency tenant.

### Second review

| Finding | Fix |
|---|---|
| Two runs that overlap: A starts, B succeeds, then A deletes facts and crashes. The next run ignored A (older than the last success) and allocations stayed missing while every check passed | Recovery no longer depends on the run log alone. Before it chooses the window the load compares **every published day** with the sources (cost lines, effective and billed cost, CU consumption, cost allocated to items against pools) and recomputes from the first day that differs |
| History that fills a gap between two published days, or a correction of an old day, was not found (only an earlier first day was) | The same comparison |
| A cost line without a billing currency became `(none)`, the placeholder of consumption without cost: 100 EUR and 42 of unknown currency were shown as 142 EUR | Own currency `(unknown)`, counted as a currency in the model, warned |
| Measures of one cost pool bypassed the currency guard: `Idle Capacity %` combined USD used cost and EUR idle cost | The currencies of the whole selection are checked before a pool is chosen |
| The previous month could be billed in another currency than the current month, and was formatted with the current one | The earlier period is shown in its own currency; no change is computed between two currencies |
| A blank amount was read as 0: `-100%` for a month without data, a difference of items against pools from a blank pool amount | A blank is never subtracted |
| An On-Demand meter that still has the category of an older installation was classified as storage | The Cost Analysis rule (name ends with `OD On-Demand Usage CU`) applies before the storage categories |
| Errors that offset each other between pools, or cost shifted between items, passed every check | Reconciliation per cost pool; two new checks (`CONSUMPTION_MATCHES_SOURCE`, `ITEM_ALLOCATION_FOLLOWS_SHARE`) |
| The absolute tolerance could fail a correct load on a large total (the order of a sum of doubles changes its last digits) | 0.000001 or 0.00000000001 of the amount |
| Warnings about old days disappeared when the window moved; a load without any cost looked green | Warnings describe the whole published history; `NO_COST_DATA` |
| Diagnostics added up the amounts of different currencies (+100 EUR and -100 USD reported 0) | Empty Value and one amount per currency in the Detail |
| A row without resource of a capacity override hid behind a valid row of the same capacity | A row without resource invalidates the override |
| No lock against two simultaneous loads | **Not implemented**: the comparison with the sources repairs what overlapping runs leave behind, and Delta may fail one of two concurrent writers. Do not run two loads at the same time |

The reviewer also noted that neither Spark nor DAX had been executed. Both were executed afterwards (see [DAX evaluation on a local engine](#dax-evaluation-on-a-local-engine) and [Spark and Delta run](#spark-and-delta-run)); the DAX run reproduced the findings about the model before they were fixed.

## What is not covered

* **Power BI and Direct Lake.** The DAX was executed on an Import copy of the model with synthetic data (see above), and format strings were evaluated with `FORMAT`. The deployed Direct Lake model was only queried on **empty tables** (see [Deployment to a test workspace](#deployment-to-a-test-workspace)). The way a visual applies a dynamic format string, row level security and the performance of the measures on real volumes were not observed. Use the [checklist](#validate-on-real-data-after-deployment).
* **The Fabric Spark runtime.** The SQL ran on Spark 3.5 with Delta 3.2 on a local machine, and `Load_Cost_Allocation` ran to the end in Fabric on the data of one small test workspace (see above). Three behaviours that the local engines do not have were found only in Fabric: three-part table names and temporary views created by SQL text fail, and the resource type of a capacity in the real data is a display name (the last one is about the data, not the engine). Volume, concurrency, the pipeline and a long history of consumption were not observed.
* **No real data.** The meaning of `TotalCUs` (billable and non-billable operations), the time zone of the two sources and the exact Azure meter names in a real export could not be verified. See the assumptions in [Methodology](Methodology.md#assumptions-and-limitations).
* **Deployment: partly covered.** The module was deployed once to a test workspace (below). The pipelines were not run, and the connections that the pipelines use need credentials that were not set up by this deployment.
* **Direct Lake behaviour and performance** at scale, including fallback to DirectQuery, were not observed.
* **The report** was checked on the test workspace; drill-through and tooltips were not exercised interactively. See [Report validation](#report-validation).

## Deployment to a test workspace

The three modules were deployed with the airgapped deployment script (`cicd/release/deploy_fos.py`, `FOS_MODULE_IDS=admin-monitoring,cost-analysis,cost-allocation`) into a **new** workspace on an F16 capacity of a test tenant. Nothing else in that tenant was changed.

| Check | Result |
|---|---|
| Items | All 74 source items of the composed release were created, the Cost Allocation items in the folders `Cost Allocation/Deployment`, `Data Load` and `Reporting`; the staging Lakehouse was removed |
| `Init_Cost_Allocation_Lakehouse_Tables` (post-deployment job) | Completed; the 15 tables of the schema `allocation` exist in the lakehouse |
| Semantic model | The placeholder SQL endpoint was replaced by the one of the workspace. DAX queries ran on the deployed model and its measures evaluated (blank values and `Not comparable` on empty tables) |
| `Init_FOS_Lakehouse_Tables` (Admin Monitoring, not part of this module) | **Failed on the first run**, completed after a one-word fix: its column check compared the schema name `admin` where the schema is `adm`. It only fails when `semantic-link-labs` (installed without a version) returns a `Schema Name` column, which version 0.19.0 does. The notebook is fixed in this repository |
| `Load_Cost_Allocation`, first run, started by hand in the Fabric notebook editor | **Failed**, `REQUIRES_SINGLE_PART_NAMESPACE ... got FOS_Lakehouse.adm`. The notebook read the source tables as `FOS_Lakehouse.<schema>.<table>`. Fabric accepts that form in a statement but not when a later statement expands a temporary view built on it. DuckDB and the local Spark run could not show it (DuckDB treats the lakehouse as a catalog; the Spark harness removed the prefix). Fixed: the notebook reads `<schema>.<table>`; a test forbids the three-part form |
| `Load_Cost_Allocation`, second run | **Failed at the same view**, now with a base64 decoding error inside the Spark 4.1 analyzer. Experiments in the workspace showed that **any temporary view created by SQL text fails when it is used if its text names a schema-qualified table**, in every form (`adm.x`, `FOS_Lakehouse.adm.x`, whatever the current schema), whereas **a view registered from a DataFrame works**, also when another view is built on it. Fixed: the 15 views of the notebook are registered from DataFrames (`spark.sql("SELECT ...").createOrReplaceTempView("v")`); a test forbids `CREATE TEMP VIEW` in the notebooks. Apart from that registration the SQL is unchanged |
| `Load_Cost_Allocation`, third run | **Completed, but allocated nothing**: all 9 ERROR checks passed and the cost reconciled, but no capacity was recognized. In the real Cost Analysis data the column `ResourceType` of an Azure capacity holds the FOCUS display name **`Fabric Capacity`**, not the ARM type `microsoft.fabric/capacities` that the notebook looked for, so every resource was `NOT_A_CAPACITY`. The tests had used the ARM type for the resources, so they could not show it. Fixed: a capacity is recognized by the display name, by the ARM type or by an ARM resource id of that provider, and the test helper now creates resources the way the real data has them (most existing scenarios failed with it before the fix) |
| `Load_Cost_Allocation`, fourth run (full reload, `reload_days = 0`) on the real data of the test workspace | **Completed**: 27 checks, none of the 9 ERROR checks failed, 2 warnings (`COST_WITHOUT_CONSUMPTION_DATA`, `COST_OF_UNMAPPED_CAPACITIES`). The pool cost reconciles with `cost.focus_fabric` exactly (803.94 USD, 1,617 lines). 3 capacities `MATCHED`, 1 `FCA_ONLY` (billed by Azure, not monitored by FUAM), 1 `NO_COST_SOURCE` (Premium Per User), 1 `NOT_A_CAPACITY` (the placeholder for cost without a resource). Only 0.67 USD is allocated: the cost history starts on 3 September (95 days) while the consumption data cover only part of that period (`COST_WITHOUT_CONSUMPTION_DATA` lists allocatable cost on days without consumption), which is the documented limit of the two sources; idle capacity (578.63) and the pause surcharge (208.71) are not allocated by the default policy |
| Semantic model on those data, after a refresh of the model | Azure cost 803.94, allocated 0.67, reconciliation difference 0 and status `OK`, currency `USD`, data quality `Warnings` (2 warnings, 0 failed), last run `SUCCEEDED`. Before the refresh the model still showed the figures of the first run: the model has to be refreshed (re-framed) to see a new load, and `Load_Cost_Allocation_E2E` only runs the notebook, so refresh the model after a load or schedule a refresh |

The notebook in the service had been edited by hand before these runs: `NO_COST_CURRENCY` was `"EUR"` instead of `"(none)"`. `(none)` is the placeholder of consumption without cost: it is not a currency, the semantic model leaves it out when it counts currencies, and the tests rely on it. `"EUR"` would add a second currency to a tenant billed in USD and blank the amounts of an unfiltered report. The deployed notebook was brought back in line with this repository.

Not done: I did not run the pipelines. The consumption data of this workspace cover only part of the cost period.

## Report validation

`Cost_Allocation_Report` was built, published into `Cost Allocation / Reporting` of the test workspace (bound to the existing `Cost_Allocation_SM`: no second model, no second report) and checked as follows.

| Check | Result |
|---|---|
| Structure | `pbir validate --all` passes: 9 pages, 177 visuals, schema versions of the repository's reports, every field reference resolved against the TMDL of the model |
| Repository tests | Four tests (`tests/test_cost_allocation_module.py`): the report is bound to the `fos_id` of the model and complete; every field of every visual exists in the model or among the report measures (no hidden column); the report measures only use objects of the model; no visual combines a workspace or item field with an Azure cost measure, or a cost pool field with an allocated measure. Each one was shown to fail when the report is broken on purpose |
| Report measures | The 14 measures were evaluated on the **deployed Direct Lake model** with `DEFINE MEASURE`, unfiltered and by capacity: 95 days with cost, 1,617 billing lines (the figure of the load reconciliation), billed minus effective 0, 6.3% of the days with cost have consumption data, 7 days with consumption, fully loaded cost per CU-hour 2.21, 35 workspaces, 0% mapped. One defect found and fixed: `Mapped Workspaces %` returned blank instead of 0% when nothing is mapped |
| Rendering | Every page was rendered by the Power BI service (the report embedded in a local page with a user token, in a headless browser) because *Export report to image* is disabled in the tenant; that setting was not changed |
| Values | The figures shown equal the DAX results: effective cost 803.94, idle 578.63 (97.7%), pause surcharge 208.71 (monthly 6.86, 33.68, 165.35, 2.81), allocated 0.67 (0.1% of the cost), not allocated by reason 790.20 / 11.55 / 1.53, cost by capacity 766.35 / 34.98 / 2.32 / 0.29, 25.2 CU-hours, 26 workspaces, 108 items, idle share by capacity 99.5% / 97.8% / 95.0%, billed capacity that matches a monitored one 768.96 against 34.98 that does not |

Defects found by looking at the rendered pages, all fixed: titles and text boxes clipped, with a scrollbar (the box was smaller than its text); the *Between* date slicer collapsed to an icon in a short box; the page navigator listed the hidden drill-through pages; the two capacities `fskucapacity1` and `fskucapacityfcc` were both shortened to `fskucapa...`; CU-hours were drawn on the cost axis of the combo chart instead of a secondary axis; the reconciliation difference showed `($0.00)` (floating-point noise); a card in the header painted a white box over the dark band; a donut chart with six slices of very unequal size was unreadable (replaced by a ranked bar chart); the *Back* button showed nothing; the tooltip page showed two of its four figures.

Not covered:

* **Drill-through and tooltips were not exercised.** The two drill-through pages and the tooltip page exist, the service imported and rendered them, and their definitions use the structures that Power BI writes for these features (the tooltip type is `ReportPage`; the preview catalog of `pbir`, the validator used here, does not list that value and flags it as a warning). The right-click menu and the hover did not open in the headless browser, so the way a selected capacity or workspace filters the target page was not observed. Check it once in the service.
* **One tenant, one small dataset**: a single billing currency (the multi-currency behaviour of the measures is covered by the model checks, not by this report), a single subscription, all workspaces `Unmapped`. The business unit views are therefore a single bar, and the accountability matrix without business units was not seen with real mappings.
* Performance on a long history, row level security, Power BI Desktop, the mobile layout (none is defined) and the *Export* and *Subscribe* features.

## Validate on real data after deployment

1. **Reconciliation.** The run must succeed with no failed ERROR check. Then compare with the Cost Analysis source for a closed month:

   ```sql
   SELECT SUM(EffectiveCost) AS cost_analysis
   FROM cost.focus_fabric
   WHERE ChargePeriodStart_DateKey BETWEEN 20260101 AND 20260131;   -- choose a closed month

   SELECT SUM(EffectiveCost) AS pools, SUM(AllocatedCost) AS allocated, SUM(UnallocatedCost) AS not_allocated
   FROM allocation.fact_cost_pool_daily
   WHERE DateKey BETWEEN 20260101 AND 20260131;
   ```

   `cost_analysis` and `pools` must be equal.
2. **Capacity mapping.** `SELECT * FROM allocation.dim_capacity WHERE MatchStatus <> 'MATCHED'`: every capacity that should be allocated must be `MATCHED`.
3. **One capacity day by hand.** Pick a capacity and a day. Compare the `TotalCUs` of the Capacity Metrics app (or of `capacity_metrics_by_item_by_operation_by_day`) with `ConsumptionCU`, and check that `AllocatedCost` of the items adds up to the cost of the consumed capacity of that day.
4. **Coverage.** `Allocation Coverage %` should be close to the consumed-capacity share of the bill (`Used Capacity Cost` / `Azure Effective Cost`). A large gap is explained by `UnallocatedReason`.
5. **Semantic model.** In a DAX query view run `EVALUATE ROW("Azure", [Azure Effective Cost], "Allocated", [Azure Cost Allocated to Items], "Not allocated", [Azure Cost Not Allocated], "Difference", [Reconciliation Difference], "Status", [Reconciliation Status])` and compare with step 1. Check with the performance analyzer that queries stay in Direct Lake mode.
6. **Units.** Check that `Consumption CU-hours` is plausible against the Capacity Metrics app: the module assumes `TotalCUs` is in CU seconds.
