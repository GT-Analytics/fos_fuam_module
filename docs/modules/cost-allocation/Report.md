# Cost Allocation report

`Cost_Allocation_Report` is the report of the module. It is stored in `src/modules/cost-allocation/Cost_Allocation_Report.Report` (PBIR format), deployed in the folder **Cost Allocation / Reporting** next to `Cost_Allocation_SM`, and bound to that model (a live connection, no model of its own).

Its goal is to show what the module is for: **the cost of Azure, the consumption of Fabric and the inventory become useful together**. Every page answers one business question and keeps three kinds of numbers apart by color, repeated in the footer of each page:

| Color | Kind of number | Example |
|---|---|---|
| Teal | **Billed**: actual Azure cost (effective or billed view) | Azure effective cost |
| Violet | **Allocated**: a calculation, not an Azure bill | Allocated cost, fully loaded cost |
| Blue | **Technical consumption** (CU) | CU-hours, active items |
| Amber / coral | **Investigation opportunity** or surcharge | Idle capacity, pause surcharge |

## Pages

| Page | Question | Content |
|---|---|---|
| Executive overview | How much do we spend, where does it come from, how much can we attribute? | Effective cost, idle cost and share, pause surcharge, allocated cost and coverage; daily cost by cost pool; cost by capacity and by pool; top workspaces; why cost is not allocated; costliest days |
| Cost allocation | Who or what should the cost be attributed to? | Allocated against not allocated by pool; workspaces as a treemap; business units; the accountability matrix (workspace, business unit, team, cost center, CU-hours, allocated, idle share, fully loaded); share of workspaces mapped to a business unit |
| Capacity efficiency | Do we use the capacity we pay for? | CU-hours, workspaces, items, allocated and fully loaded cost per CU-hour; paid (used + idle) against consumed capacity per day; idle share by capacity; consumption by item type, workspace and item |
| Billing & cost pools | How is the bill composed, does it reconcile? | Billed against effective cost, billing lines, reconciliation; monthly pool mix; cost pool policy; capacity × pool matrix; capacity billing detail with SKU, state and match status |
| Optimization | Where should we look first? | Idle cost, pause surcharge, cost without consumption data, cost of unmapped capacities, consumption without cost; days with the most idle cost; suggested investigation steps |
| Data integration | What does the combination add? | Three sources and their combination; billing + consumption, billing + inventory and billing + consumption + inventory; data-quality checks and load history of the last run; what is not in this model yet |
| Capacity detail, Workspace detail | Hidden **drill-through** pages | Right-click a capacity or a workspace on a page and choose *Drill through* |
| Tooltip: capacity | Hidden **tooltip** page | Shown when pointing at a capacity bar (overview, efficiency, optimization) |

The date range, capacity and billing currency slicers are the same on every page (synchronized). The *Data coverage* box shows the date range of the billing data and of the consumption data in the current selection.

## Data sources actually in the model

The report shows what `Cost_Allocation_SM` contains and nothing else:

* **Azure billing** from Cost Analysis, classified by cost pool (the meters are only used to classify the pools).
* **Capacity metrics** (CU consumption per item and day) from Admin Monitoring.
* **Inventory and configuration**: capacities, workspaces, items, workspace to business unit mapping, pool policy, run log and validation results.

**Not in this model**: unit prices and meter-level cost, reservations and their usage, commitment discounts, quotas and regions. They are modelled in `Cost_Analysis_Core_SM` (Cost Analysis) and are not joined to this model; Azure Monitor utilization logs are not ingested by FOS. The report therefore does not show meter prices, reservation coverage or any quantified saving, and the *Billing* and *Optimization* pages are written as such: `Azure billed cost - Azure effective cost` is a live indicator that stays at 0 until reservations or savings plans are amortized in the data.

## Rules the layout follows

The model refuses some combinations on purpose (see [Methodology](Methodology.md)): an Azure cost measure is blank when a workspace or an item is filtered (the Azure cost has no workspace), and an allocated or consumption measure is blank when a cost pool is filtered. The report respects this:

* the slicers use only the dimensions both facts share (date, capacity, currency);
* no visual puts a workspace or item field next to an Azure cost measure, or a cost pool field next to an allocated measure (a test checks it);
* clicking a bar does not cross-filter the visuals of the other family (interactions are switched off between them).

## Report-level measures

The report adds 14 measures in `definition/reportExtensions.json` (display folder *Report measures*). They count, divide, build text or return a color: **none re-defines an amount**, so the amounts and their dynamic currency format come from the semantic model, and the model is unchanged.

| Measure (table) | Purpose |
|---|---|
| `Days with Cost` (`cost_pool_daily`) | Days that have Azure cost in the selection |
| `Billing Lines` (`cost_pool_daily`) | Cost lines behind the selection (1,617 in the test workspace, the same figure as the load reconciliation) |
| `Billed minus Effective Cost` (`cost_pool_daily`) | Cash view minus effective view; not zero once reservations or savings plans are amortized |
| `Cost Days with Consumption %` (`cost_pool_daily`) | Share of the days with cost that also have consumption data: the coverage of the allocation |
| `Data Coverage` (`cost_pool_daily`) | Text: date range of the billing data and of the consumption data in the selection |
| `Reconciliation Difference Rounded` (`cost_pool_daily`) | The model measure rounded to the cent, so that floating-point noise does not show as `(0.00)` |
| `Reconciliation Color`, `Check Status Color`, `Data Quality Color`, `Run Status Color` | Formatting helpers (hex color by status) |
| `Days with Consumption` (`item_allocation_daily`) | Days that have consumption data |
| `Fully Loaded Cost per CU-hour` (`item_allocation_daily`) | Allocated cost plus the share of idle capacity, per CU-hour consumed (billing currency, without symbol) |
| `Workspaces in Inventory` (`workspace`) | Workspaces of the FUAM inventory |
| `Mapped Workspaces %` (`workspace`) | Share of workspaces with a business unit other than `Unmapped` (0% until the mapping is filled) |

A test checks that every measure only uses columns and measures that exist in the model, and that every field of every visual exists in the model or in this list.

## Assumptions and limitations

* **Allocated cost is a calculation.** The consumption data of the test workspace cover 7 days (30 November to 11 December) of the 95 days with cost, so the allocated cost is small compared with the bill (0.67 of 803.94 USD) and the idle capacity and the pause surcharge are not allocated by the default policy. The report shows this gap (*Data coverage*, *Cost Days with Consumption %*, *Why is cost not allocated?*) instead of hiding it.
* **Business units**: all workspaces are `Unmapped` until `config_workspace_mapping` is filled or Fabric domains are assigned. The accountability views then show a single business unit, and *Mapped Workspaces %* is 0%.
* **Investigation, not savings.** Idle cost and the pause surcharge are spend that can be investigated; without unit price or reservation data in the model no saving is quantified. The suggested steps contain no amount.
* **Fully loaded cost per CU-hour** has no currency symbol (a report-level measure cannot use the dynamic format of the model). The billing currency is the one of the slicer.
* The top-N lists (top workspaces, items, days) are visual filters with fixed sizes (5 to 12 rows); the tables scroll.
* The report is stored as PBIR and was generated and checked with scripts. Edit it in Power BI Desktop or in the Fabric web editor; keep the report-level measures when you do.

## Validation

See [Validation](Validation.md#report-validation): schema validation of the report, evaluation of the 14 measures on the deployed model, the values shown by the rendered pages compared with DAX queries, and what could not be exercised.
