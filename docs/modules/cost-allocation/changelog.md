# Cost Allocation changelog

## 2026.11.1

First version of the optional Cost Allocation module.

### New

* Allocation of the Azure cost of Fabric capacities (Cost Analysis) to items, workspaces, teams and business units in proportion to their CU consumption (Admin Monitoring), per day, capacity and billing currency.
* Seven cost pools with a policy table: only the consumed capacity is allocated by default, idle capacity, pause surcharge, autoscale and overage, storage, On-Demand and unclassified cost stay visible as not allocated, with their reason. Meters that Cost Analysis does not really know are not allocated on a guess.
* Capacity matching by name, region and manual override; an override that cannot be applied is reported and never replaced by the name. Settings tables for the pool policy, workspace to business unit mapping, capacity overrides and meter overrides.
* Reload window with automatic recomputation of the whole history on the first run, when the policy, the meter classification, the overrides or the capacity mapping change, and when earlier history arrives. A run that did not finish is repaired by the next one. Run log.
* 24 validation checks (7 ERROR, 15 WARN, 2 INFO) that reconcile the result with the Azure cost per day, resource, subscription and currency.
* Direct Lake semantic model `Cost_Allocation_SM` with allocated cost, Azure cost, reconciliation and data quality measures. Amounts are never added up across currencies, and a measure is blank where a filter cannot apply to its table.
* Report `Cost_Allocation_Report` on the model: executive overview, cost allocation and accountability, capacity efficiency, billing and cost pools, optimization opportunities, data integration and observability, with drill-through (capacity, workspace) and a tooltip page. It keeps billed cost, calculated allocation and technical consumption apart and states what the model does not contain. See [Report](Report.md).
* Pipeline `Load_Cost_Allocation_E2E` and notebooks `Init_Cost_Allocation_Lakehouse_Tables` and `Load_Cost_Allocation`.

### Notes

* The module is optional (`enabled: false` in `config/release.yaml`) and depends on Admin Monitoring and Cost Analysis.
* Validated offline on synthetic data. Not yet run on a Fabric Spark runtime or on real data, and the DAX was not executed: see [Validation](Validation.md).
