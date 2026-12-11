# Cost Allocation methodology

This page explains how the Azure cost of Fabric capacities is allocated to workspaces and items, which data it relies on, what it assumes, and where it stops. Statuses used on this page: **Implemented** (and tested on synthetic data), **Assumed** (cannot be verified without a live tenant), **Proposed** (not implemented).

> [!IMPORTANT]
> **Allocated cost is a calculation, not an Azure bill.** The Azure cost is actual. The allocation is an estimate of who consumed the capacity that this cost paid for.

## Principles

1. **Start from the actual cost.** The amounts come from Cost Analysis (`cost.focus_fabric`, effective cost). The module never invents a price.
2. **Allocate only what has a driver.** CU consumption can explain the cost of consumed capacity. It cannot explain idle capacity, storage or surcharges, so those are *not allocated by default* and stay visible.
3. **Nothing is lost, nothing is counted twice.** Allocated plus not allocated equals the Azure cost, to the cent, for every day, capacity and cost pool. This is checked on every run.
4. **Say what is missing.** Cost without consumption data, consumption without cost, capacities that cannot be mapped and unknown meters are reported, not estimated.
5. **Configuration over code.** Policy, mapping and overrides are tables that you own and that the load never overwrites.

## Data compatibility assessment

The two modules were not built to be joined. This table is what was found when reading their notebooks, table definitions and semantic models.

| Aspect | FUAM (Admin Monitoring) | FCA (Cost Analysis) | Consequence for the allocation |
|---|---|---|---|
| Source | Fabric Capacity Metrics app, table "Metrics By Item Operation And Day" | Azure Cost Management export in FOCUS format | Independent sources with different refresh times |
| Table used | `capacity_metrics.capacity_metrics_by_item_by_operation_by_day` | `cost.focus_fabric` (+ `meters`, `resources`, `subscriptions`) | |
| Grain | day, capacity, workspace, item, item kind, operation | day, resource, meter | Allocation is **daily**, operations are added up per item |
| Amount | `TotalCUs`: CU seconds (sum of `CU (s)`) | `EffectiveCost`, `BilledCost`, `BillingCurrency` | Allocation by **share** of CU, so the unit of the metric does not matter |
| Capacity key | `CapacityId` (GUID, upper case) | `ResourceKey` (surrogate), `ResourceId` (ARM id), `ResourceName` | **No shared key**: matched by name, then region, then manual override |
| Date key | `DateKey` as a `yyyymmdd` string | `ChargePeriodStart_DateKey` as an integer | Cast to integer. Both are **assumed to be UTC days** (not verifiable) |
| History | Only from the FOS deployment (the default load covers 3 days per run, the Capacity Metrics app exposes about 14 days) | Several months, depending on the Cost Analysis load | Older cost has no consumption: it stays unallocated (`NO_CONSUMPTION`) |
| Latency | About a day | One to two days, with late adjustments | The last `reload_days` days are recomputed on every run |
| Descriptive data | Workspaces, items, Fabric domains, tags | Subscription, resource group | Business unit comes from your mapping, else from the Fabric domain |
| Coverage | Capacities visible to the Metrics app, including trial and Power BI Premium | Capacities billed by Azure (`Microsoft.Fabric/capacities`) | Capacities seen by only one side are listed in `dim_capacity` with their `MatchStatus` |

### Meaning of the cost meters

`cost.meters` flags the meters the way Cost Analysis reads them: one `Main` meter, **Compute Pool Capacity Usage CU** ("Not used CU"), is the capacity that was paid but not consumed. `Included` meters are consumed capacity units, already part of the capacity price. Meters that are not `Included` are billed on top of the capacity: storage, autoscale, overage and On-Demand. This is how the Cost Analysis measures `#AvailableCapacity`, `#ProvisionedCapacity` and `#UsedCapacity` are built, and the allocation uses the same flags.

These flags are only trusted for meters that the Cost Analysis reference really knows (state `GA` or `Preview`). When Cost Analysis meets a meter that its reference does not contain, it adds the meter itself with the state `Unknow` and an `Included` flag that it **guesses** from the billing type. The allocation does not build on a guess: the cost of such a meter goes to the pool `OTHER`, is not allocated and is reported until the reference knows the meter (update of Cost Analysis) or you classify it with `config_meter_pool_override`.

## Method

For a capacity `k`, a day `d` and a billing currency `c`:

1. **Classify** each cost line of the day into one cost pool (below).
2. **Allocatable cost** `A(d,k,c)` is the sum of the effective cost of the pools that `config_cost_pool_policy` marks as allocatable. By default only `CAPACITY_USED`.
3. **Consumption share** of an item `i`: `share(d,k,i) = CU(d,k,i) / Σj CU(d,k,j)`, where `CU` is the sum of `TotalCUs` of all operations of the item that day. The shares of a capacity day add up to 1.
4. **Allocated cost** of the item: `A(d,k,c) × share(d,k,i)`.
5. **Workspace, team and business unit** allocations are sums of their items. They are views of the same facts, never a second computation.
6. **Not allocated** cost keeps its reason: `POLICY` (the pool is not allocatable), `NO_CONSUMPTION` (no CU consumption that day), `UNMAPPED_CAPACITY` (Azure capacity with no FUAM capacity) or `NON_CAPACITY_RESOURCE` (for example a reservation).
7. **Reconcile.** For every day, resource, subscription and currency, and again for every cost pool, the effective cost, the billed cost and the number of lines of the facts must equal those of the source. The CU consumption of every item must equal the capacity metrics, every item must have exactly its share, and the allocated cost of the items must equal the allocated cost of the pools (see the checks in [Validation](Validation.md#checks-of-every-run)). Amounts of different currencies are never added up.

### Cost pools

Every cost line goes to exactly one pool. The first rule that matches wins.

| Order | Rule | Pool | Allocated by default |
|---|---|---|---|
| 0 | Row of `config_meter_pool_override` for the meter | the pool you chose | per policy |
| 1 | `BillingType = 'Capacity Pause/Delete Surcharge'` | `PAUSE_SURCHARGE` | No |
| 2 | Meter that the reference data does not really know (state other than `GA` or `Preview`, for example a meter that Cost Analysis added itself) or no meter | `OTHER` | No |
| 3 | Meter flagged `Main` (compute pool, available capacity) | `CAPACITY_IDLE` | No |
| 4 | Meter flagged `Included` | `CAPACITY_USED` | **Yes** |
| 5 | Capacity overage meter, or a meter whose name contains "autoscale" | `AUTOSCALE_OVERAGE` | No |
| 6 | Meter category starting with `On-Demand`, or a meter name that ends with `OD On-Demand Usage CU` (the rule of Cost Analysis: the categories of older installations are only renamed by the next run of `01_Load_Meters`) | `ON_DEMAND` | No |
| 7 | Meter category OneLake, BCDR or Mirroring (storage billed outside of the capacity price) | `STORAGE` | No |
| 8 | Anything else | `OTHER` | No |

Change the policy by setting `Allocatable` in `config_cost_pool_policy`, and move a meter with `config_meter_pool_override`. A change of the policy, of the override of a meter that has cost, or of the pool that the reference data gives to such a meter, triggers a full recomputation on the next run.

### Billing currency

Cost is allocated per billing currency. A cost line that has no billing currency is kept under the currency `(unknown)`, which is a currency of its own: it is never added to another currency and is reported (`MULTIPLE_BILLING_CURRENCIES`). The consumption of a capacity day that has no cost carries no amount; it has the placeholder currency `(none)`, which the semantic model does not count as a currency.

### Capacity matching

* The Fabric display name of an Azure capacity is the name of the Azure resource, so FUAM capacities are matched to Azure resources of type `Microsoft.Fabric/capacities` by **name** (ignoring case and spaces).
* When several resources have the same name, the **region** decides. An unknown region never matches (two empty regions are not a match). If the region does not decide, the capacity is `AMBIGUOUS` and is **not** allocated until you add a row to `config_capacity_map_override`.
* `config_capacity_map_override` always wins, **when it can be applied**. An override is rejected, reported (`INVALID_CAPACITY_OVERRIDE`) and **never replaced by the name match** when one of its rows has no resource, when its resource does not exist, is not a Fabric capacity, when the FUAM capacity does not exist, or when the capacity has several rows with different resources. The capacity is then `OVERRIDE_INVALID` and not allocated; `Note` in `dim_capacity` tells why.
* The billing entity of the model is the Azure resource (`R:<ResourceKey>`). A FUAM capacity without Azure resource (trial, Power BI Premium, Embedded, not exported) is its own entity (`C:<CapacityId>`) with no cost to allocate.

## Worked example

Synthetic data of the test suite. One capacity, one day, two workspaces, three items.

| Azure cost lines (EUR) | Pool | Amount |
|---|---|---|
| Power BI Usage CU | `CAPACITY_USED` | 100.00 |
| Compute Pool Capacity Usage CU | `CAPACITY_IDLE` | 60.00 |

| Item | Workspace | CU (s) | Share | Allocated cost | Idle share (information) |
|---|---|---|---|---|---|
| Finance notebook | Finance | 300 | 30% | 30.00 | 18.00 |
| Finance model | Finance | 100 | 10% | 10.00 | 6.00 |
| Sales warehouse | Sales | 600 | 60% | 60.00 | 36.00 |
| **Finance** | | 400 | 40% | **40.00** | 24.00 |
| **Sales** | | 600 | 60% | **60.00** | 36.00 |

Azure effective cost 160.00 = allocated 100.00 + not allocated 60.00 (idle capacity, reason `POLICY`).

With `CAPACITY_IDLE` set to allocatable (fully loaded): Finance 64.00, Sales 96.00, not allocated 0.00.

## Methods compared

| Method | Idea | Strengths | Weaknesses | Status |
|---|---|---|---|---|
| **A. Proportional to consumed CU** (default) | Spread the cost of the consumed capacity by CU share per capacity and day | Simple to explain, reconciles exactly, uses only verifiable data, independent of the metric unit, idle capacity stays visible | Ignores that workloads can have different prices; day granularity | **Implemented, default** |
| **B. Fully loaded** | A, and the idle capacity is spread by the same shares | All the capacity cost lands on consumers (chargeback) | Consumers pay for headroom that others reserved; idle capacity becomes invisible | **Implemented**: set `CAPACITY_IDLE` to allocatable |
| **C. Capacity ownership** | Charge each capacity to the business unit of its workspaces | No modelling | Wrong for shared capacities | Equivalent to B on dedicated capacities, otherwise not implemented |
| **D. Workload-aware** | Spread each workload meter (Power BI, Spark, Data Warehouse, ...) over the items of that workload | More precise when workloads differ in price | Needs a maintained mapping from item kind to meter category | **Proposed** |

Method A is the default because it is the only one that can be explained in one sentence, verified against the bill, and built on data that was checked. B is one switch away when the organisation wants full chargeback.

## Edge cases

| Situation | Behaviour |
|---|---|
| Cost on a day without consumption data | Stays unallocated (`NO_CONSUMPTION`), warning `COST_WITHOUT_CONSUMPTION_DATA` |
| Consumption on a day without cost (not exported yet, trial capacity) or whose cost is only in pools that the policy does not allocate | Items are listed with `AllocatedCost = 0` and `CostStatus` `NO_COST`, `UNMAPPED_CAPACITY` or `NO_ALLOCATABLE_COST`, information `CONSUMPTION_WITHOUT_COST` |
| Azure capacity that FUAM does not monitor | `MatchStatus = FCA_ONLY`, cost not allocated (`UNMAPPED_CAPACITY`), warning |
| Azure resource that is not a capacity (reservation, ...) | `NOT_A_CAPACITY`, cost not allocated (`NON_CAPACITY_RESOURCE`). A resource is a Fabric capacity when its `ResourceType` is the FOCUS display name `Fabric Capacity` (what the Cost Analysis data holds), or the ARM type `microsoft.fabric/capacities`, or when its resource id is an ARM id of that provider |
| Capacity deleted and created again with the same name | One billing entity, several FUAM ids (`FuamCapacityCount`) |
| Workspace moved from one capacity to another | The cost follows the consumption day by day |
| Consumption the metrics cannot attribute to a workspace | Workspace `(unattributed)`, so it never inflates the share of known workspaces; warning |
| Deleted item | Shown as `(deleted or unknown item)` |
| Several billing currencies | Allocated per currency, warning, amounts must not be added up |
| Cost line without a billing currency | Kept under the currency `(unknown)`, never added to another currency, warning |
| Negative cost lines (credits, adjustments) | Allocated like any other line, warning |
| Unknown meter, meter that Cost Analysis added itself | Pool `OTHER`, not allocated, warning |
| Policy, meter classification, override or capacity mapping changed | The next run recomputes the **whole history** (fingerprint kept in `run_log`) |
| First run, or sources that were empty at the last successful run | The whole history is computed |
| History that arrives after the window (an export of an older period, a gap that is filled, a correction or a deletion in the sources) | Found by comparing **every published day** with its sources before the window is chosen; recomputed from the first day that differs |
| A run that was interrupted or failed | The next run reaches back to the start of that run's window, so that no day stays half written |
| Two runs at the same time, one of them crashes | Not supported. The next run repairs the facts, because the comparison with the sources does not depend on `run_log` |
| Cost lines without a charge date | In no fact (they belong to no day); amount and count reported per currency (`COST_WITHOUT_CHARGE_DATE`) |
| Same data loaded twice | Same result (the load is idempotent) |

## Assumptions and limitations

* **Capacity matching by name** can fail when a capacity is renamed in Fabric but not in Azure, or when names collide across subscriptions. It is reported, never guessed. *Assumed*: names of Azure resources and Fabric capacities are the same.
* **Share of CU is not a price.** Items are charged the same price per CU second whatever the workload. *Implemented limitation.*
* **Billable and non-billable CU.** `TotalCUs` is the CU of the Capacity Metrics app. Whether non-billable operations are included could not be determined from the FUAM notebooks, so they would take part of the cost. *Assumed*: negligible.
* **Time zone.** Cost days and consumption days are assumed to be UTC. A shift moves cost between neighbouring days, and between two months at the first and the last day of a month.
* **Smoothing and bursting.** Fabric smooths consumption over time, the allocation attributes by day of operation. Day values are noisy, month values converge.
* **History.** Consumption exists only from the FOS deployment. FUAM loads 3 days per run by default and the Capacity Metrics app keeps about 14 days: a gap in the FUAM loads is a gap in the allocation.
* **Business units are current-state.** Mapping, domain and name changes are applied to the whole history, there is no versioned assignment.
* **Several currencies.** Amounts are allocated per currency and never added up; the semantic model shows no total across currencies, and a cost line without a currency is a currency of its own (`(unknown)`). An Azure resource is billed in one currency. If a capacity day has cost in two, its consumption is repeated for each currency (CU consumption is then counted twice): this is reported (`CAPACITY_BILLED_IN_SEVERAL_CURRENCIES`) and not corrected.
* **The facts are published table by table.** Delta has no transaction across tables, so a run that fails can leave a window half rebuilt until the next run. The run is logged and the pipeline fails; the next run repairs the facts, whatever its own length, because it compares every published day with its sources.
* **Not allocated by default:** idle capacity, pause surcharge, autoscale and overage, storage, On-Demand and unknown meters have no CU driver in the metrics.
* **Fabric was not used to test the module.** The DAX ran on an Import copy of the model and the SQL on a local Spark (see [Validation](Validation.md)); Direct Lake and the Fabric runtime were not observed.

## Proposed improvements (not implemented)

* **Storage by item size.** `capacity_metrics_item_size_by_day` (`ItemSize` per item and day) exists in Admin Monitoring and could drive the `STORAGE` pool. The unit of `ItemSize` and the relation to the OneLake meters must be verified on real data first.
* **Workload-aware allocation (method D)** with a configurable mapping from item kind to meter category.
* **Versioned business unit assignment** (valid from / to) to keep history stable when workspaces move.
* **CSV-driven mapping**: read `Files/cost_allocation/workspace_mapping.csv` so that business users maintain the mapping without Spark.
* **Autoscale and overage** attributed to the days and items that were throttled, when the metrics allow it.
* **A report** on top of the semantic model ([blueprint](Architecture.md#report-blueprint-proposed)).
