# Capacity Utilization

Capacity Utilization has two independent deployment paths. The historical collector reads the Microsoft Fabric Capacity Metrics app semantic model through SemPy and writes Delta tables; the native Real-Time Intelligence (RTI) importer wires Fabric capacity events to Eventhouse and a Real-Time dashboard. Neither replaces the other's data source.

| Deployment ID | How to deploy | Dependencies |
|---|---|---|
| `capacity-utilization-history` | Standard FOS notebook deployment | Core and a schema-enabled `FOS_Lakehouse` |
| `capacity-utilization` | Standalone `cicd.release.deploy_capacity_utilization` runner | Fabric workspace on an active capacity with access to capacity events |

## Historical Capacity Metrics

The standard import places these items in **Capacity Utilization / Capacity Metrics**:

- `FOS_Capacity_Utilization_Config` (variable library)
- `01_Transfer_CapacityMetricData_Timepoints_Unit`, `02_Transfer_CapacityMetricData_ItemKind_Unit`, `03_Transfer_CapacityMetricData_ItemOperation_Unit` (notebooks)
- `Load_Capacity_Metrics_E2E` (pipeline)

Set both `metric_workspace` (workspace ID) and `metric_dataset` (semantic model ID) in the active configuration of `FOS_Capacity_Utilization_Config`. The execution identity needs access to query that model and write to `FOS_Lakehouse`. If both values are blank, the notebooks fall back to the existing `FOS_Admin_Monitoring_Config` values for upgrades. A partially configured pair is rejected rather than mixing values from different libraries. Set both values explicitly for standalone deployments.

The existing Admin Monitoring `Load_FOS_Data_E2E` invokes the same loader after the workspaces and capacities activities. Do not add a schedule to the historical pipeline where Admin Monitoring already invokes it: both invocations would write to the same staging and target tables. Standalone import installs no collector schedule. On its first run, the pipeline's Timepoints notebook creates the `capacity_metrics` schema if the Admin initializer has not already created it; let the pipeline run the three notebooks in order.

The move changes ownership and folder placement, not data. The notebooks stay attached to `FOS_Lakehouse`. The `capacity_metrics` schema and these tables remain in place:

- `capacity_metrics_by_timepoint` (also maintains `adm.calendar_timepoints`)
- `capacity_metrics_by_item_kind_by_day`
- `capacity_metrics_by_item_by_operation_by_day` (also read by Cost Allocation)

Admin semantic models, reports, and the Admin compatibility initializer stay in Admin Monitoring. No report/model rebinding or history copy is required.

### Upgrade `FOS#fos_20261217` in place

1. Verify the workspace name and ID (`bfcf2988-8432-4ada-85c2-7ed4032e1ce2`). Confirm that the pipeline and each notebook resolve uniquely; record their current item IDs.
2. Move the four existing items into `Capacity Utilization / Capacity Metrics` using Fabric's **Move** action. Do not rename or recreate them. Leave the existing Admin parent pipeline, its schedule, and `FOS_Lakehouse` in place.
3. Before any run, confirm the moved items retain their IDs and the Admin activity still points to the same pipeline ID. Confirm the pipeline still points to the same three notebook IDs. If a collision exists at the destination, resolve ownership before moving anything; do not activate a second loader.
4. Use the standard notebook import for the portable definitions and the new variable library. Keep the existing Admin metric settings until both values have been set and verified in the new library. Moving existing items does not update their definitions; do not export the old notebook configuration cells over the portable versions. After importing and verifying the definitions, `python cicd/export_module.py --module capacity-utilization-history` captures the historical items; the Admin export only references the loader.

## Native RTI

Validate the checked-in Fabric definitions locally with `python -m cicd.release.deploy_capacity_utilization --validate`. The runner places the following items in the **Capacity Utilization** folder, separate from the historical **Capacity Metrics** subfolder. On redeployment it moves any misplaced items without recreating them; the KQL database follows its Eventhouse.

1. `FOS_Eventhouse`
2. `Capacity_Utilization` (the runner normalizes the KQL database name `Capacity Utilization`; the database is attached to `FOS_Eventhouse`)
3. `CapacityEvents_Eventstream`
4. `Capacity Events Update Eventstream` (notebook)
5. `Capacity Events Update Eventstream` (pipeline)
6. `Capacity Monitoring` (Real-Time dashboard)

The runner binds the event sources to the target workspace's capacity, the Eventstream to the target KQL database, the pipeline to the target notebook, and the dashboard to the target query endpoint. It does not import schedules. Publishing an Eventstream can start ingestion independently of pipeline schedules; use `--validate` rather than a live RTI import when ingestion is not authorized.
