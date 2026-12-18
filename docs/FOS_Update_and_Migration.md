# FOS update and migration runbook — DRAFT

Use this checklist for an existing installation, not as a first-deployment guide.
**DRAFT:** implementation constraints below are verified against this repository; operator steps are recommendations that must be rehearsed for your environment.
No live Fabric update or migration was performed to validate this runbook.

Related guides: [Quickstart](FOS_Quickstart.md), [Operations](FOS_Operations.md), [Configuration](FOS_Configuration.md),
[modular architecture](FOS_Modular_Architecture.md), and the [existing update guide](../how-to/How_to_update_FOS.md).
The Configuration guide may still be pending in this documentation draft.

## 1. Establish scope and a recovery boundary

**Verified constraints**

- Regular FOS updates overwrite provided item definitions by name; custom edits to those definitions need a separate copy.
- Selection recursively includes dependencies. Selecting `cost-allocation` also deploys/updates `core`, `admin-monitoring`, and `cost-analysis`.
- `all` selects enabled modules, not every optional module. Unselected modules are not uninstalled.
- Dependencies select deployment payloads; they do not schedule source loads.
- See [selection rules](FOS_Modular_Architecture.md#selection-rules) and [update scope](../how-to/How_to_update_FOS.md#1a-scope-of-the-update).

**Recommended preflight — do not deploy until complete**

- [ ] Record the source release/ref, current deployed versions, target workspace/capacity IDs, and intended effective module set.
- [ ] Review the release differences, dependency expansion, changed tables, initialization jobs, and model bindings.
- [ ] Identify the deployment user/item owner and connection owners. Prefer the original deployment user as the existing update guide recommends; verify permissions and credential access.
- [ ] Choose a tested recovery approach and acceptance owner before changing anything.
- [ ] Rehearse the same release, scope, and configuration against a representative non-production target.
- [ ] Identify downstream consumers and agree the interruption/cutover window; do not assume a fixed deployment duration.

## 2. Capture configuration and back up separately

**Verified constraints:** reimported definitions can restore exported defaults, including pipeline parameters.
The [existing update guide](../how-to/How_to_update_FOS.md#3-update-pipeline-parameters) explicitly requires restoring `Load_FOS_Data_E2E` parameters.
Its statement that updates leave collected data unaffected is not a guarantee for schema migration, initialization, or subsequent collection/transformation runs.

**Recommended capture**

- [ ] Export/version workspace item definitions and save custom notebooks, pipelines, reports, and semantic models separately.
- [ ] Capture VariableLibrary values and active value sets, where used; record how protected values will be restored without putting secrets in source control.
- [ ] Record connection IDs, endpoint/audience settings, authentication identity, credential owner, and required access.
- [ ] Capture all pipeline/notebook parameter values and enabled/disabled optional activities, including source-specific settings.
- [ ] Record schedules, time zones, enabled states, trigger ownership, and upstream/downstream refresh order.
- [ ] Record semantic model Lakehouse/SQL endpoint bindings, partition schemas, report/model bindings, credentials, and refresh settings.
- [ ] Export operator-maintained allocation policy, workspace mapping, capacity overrides, and meter overrides if allocation is installed.
- [ ] Record current table inventory, schemas, row counts, source freshness, retained date ranges, and reconciliation results as comparison evidence.
- [ ] Back up retained Delta/table data and other required files using an environment-approved, tested restore procedure.
- [ ] Verify backup access and a representative restore; item definitions/Git and metadata exports are **not data backups**.

Keep the capture outside the items being overwritten. Do not rely on renamed items alone as a data recovery plan.

## 3. Pause safely

These are **recommended operator steps**, not automatic deployment behavior.

- [ ] Pause affected collection, transformation, allocation, maintenance, and model-refresh schedules; record each prior state.
- [ ] Wait for active parent and child runs to finish, or use the environment's approved cancellation procedure and inspect partial writes.
- [ ] Check for manual runs and external triggers; prevent overlapping writers during update and validation.
- [ ] Keep schedules paused through configuration restoration and acceptance testing.

Do not delete unrelated items or disable every workspace process indiscriminately.

## 4. Check migration blockers before updating

### Core split: publish a coherent release

**Verified:** Core now owns Workspaces, Capacities, Active Items, their initialization, and shared Lakehouse deployment.
Admin Monitoring retains `Load_FOS_Data_E2E`, the remaining initialization, and existing reports.
The split preserves item names/IDs so the orchestrator can reference the Core pipelines.

- [ ] Confirm both `core` and `admin-monitoring` have matching `config`, `src`, and `data` payloads in the selected release.
- [ ] Confirm release registration includes Core and Admin Monitoring declares its dependency; do not apply only half the split.
- [ ] For workspace API mode, also include the matching composer, `core_mode.py`, deployment notebook, and workflow.

Single-module sync does not publish both payloads together. See [synchronization](../how-to/How_to_add_FOS_Module.md#synchronization).

### Existing Lakehouse must be schema-enabled

**Verified:** deployment checks `properties.defaultSchema` and rejects an existing non-schema Lakehouse.
Fabric cannot convert that legacy Lakehouse in place. The deployment does not provide a generic safe turnkey historical-data migration.

| Retained legacy content | Current destination in schema-enabled `FOS_Lakehouse` |
|---|---|
| Core/persistent monitoring tables other than metrics | `adm` (`admin` is reserved) |
| Monitoring tables with `metrics` in the name | `capacity_metrics` |
| Intermediate staging tables | `staging` |
| Deployment/table-definition metadata | `config` |
| Cost Analysis tables formerly in `dbo` | `cost` |
| Cost Allocation configuration and results, if installed | `allocation` |

`FOS_Staging_Lakehouse`, `FOS_Config_Lakehouse`, and `FOS_Backup_Lakehouse` are no longer deployed.
`01_FOS_Lakehouse_Backup` is removed; `Maintenance_for_FOS` performs optimization, not backups.
See [Lakehouse schema migration](../how-to/How_to_update_FOS.md#lakehouse-schema-migration) and [schema contracts](../how-to/How_to_add_FOS_Module.md#lakehouse-schemas).

- [ ] If legacy storage is non-schema, stop the normal in-place update and provision a separate schema-enabled target.
- [ ] Develop and test the environment-specific data migration and cutover, including types, names, history, metadata, access, and bindings.
- [ ] Migrate and verify retained data before updating the migrated target; keep the original recoverable until acceptance.
- [ ] Coordinate notebook table references/Delta paths, pipeline datasets, and Direct Lake partition schemas with the data move.

Do not remove legacy Lakehouses merely because the new release no longer deploys them. No destructive migration recipe is prescribed here.

### Collection API mode is an invariant

**Verified:** Core defaults to `core_api_mode = "admin"`; Admin Monitoring requires admin mode.
The [Core helper](../data/modules/core/fos_core_workspace.py) records the mode in `config.core_collection_mode` and rejects a different mode on an initialized Lakehouse.
Workspace mode also rejects non-empty legacy Core inventory without a compatible marker.

- [ ] Confirm the existing marker/inventory and selected payload use the same mode; do not remove or edit the marker to bypass validation.
- [ ] For a mode change, plan a separate workspace/Lakehouse target and tested data handling rather than toggling the existing installation.
- [ ] Recheck identity visibility and required connections; a reduced visible inventory is not proof of source deletion.

## 5. Deploy the reviewed payload and restore runtime settings

### Core schema and table catalog migration

Core inventory and history now belong to `core`, not `adm`. Before deploying updated writers to an existing installation, stop collection and move these tables from `adm` to `core` using Fabric Lakehouse Explorer:
`active_items`, `active_items_history`, `capacities`, `capacities_history`, `capacity_regions`, `capacity_users`, `workspace_tags`, `workspaces`, and `workspaces_history`.
Record row counts, column schemas, Delta identities and history before the move and verify them afterward. Spark cross-schema `ALTER TABLE ... RENAME TO` is not supported; do not replace the move with a destructive drop/recreate.
Leave `staging`, `config`, and Admin Monitoring tables in their existing schemas. Initializers stop if a legacy Core table would otherwise be shadowed by a new empty `core` table.

The versioned table source is now module-owned YAML, not Parquet. Publish the Core and Admin Monitoring catalogs together with the updated composer, deployment notebook, shared table runtime, initializers, dependent readers and Direct Lake bindings as one coordinated release. Single-module payload publishing alone does not publish shared deployment tooling. See [Manage table definitions](../how-to/How_to_manage_table_definitions.md).

- [ ] Use the supported regular deployment notebook/workflow with the reviewed release and effective scope; follow the [update steps](../how-to/How_to_update_FOS.md#2-download-and-run-notebook).
- [ ] For precomposed archives, verify `config`, `src`, and `data` belong to one release; scope is selected during composition, not reselected by the notebook.
- [ ] Review deployment and initialization output for failures before running collection.
- [ ] Compare and reapply captured settings deliberately, adapting changed settings rather than blindly importing obsolete definitions.
- [ ] Verify connection access, optional child activities, parameters, VariableLibrary values, schedules, model bindings, and owners again; leave schedules paused.

### Updating Capacity Utilization

Include `capacity-utilization` in `modules_to_deploy` in [Deploy_FOS.ipynb](../scripts/Deploy_FOS.ipynb).
The notebook's [RTI deployment handler](../cicd/release/deploy_capacity_utilization.py) matches existing items by type/name and calls `updateDefinition`, otherwise creates them.
It recognizes the exported or sanitized KQL database name, checks its parent Eventhouse, and updates its definition; new databases use `Capacity_Utilization`.
It rebinds Eventstream capacity/database, notebook pipeline references, dashboard, and saved KQL tab references.
It imports no historical data or pipeline schedules, does not change existing schedules, and does not run the updater notebook.

- [ ] Preserve custom RTI definitions and validate database/schema changes before import; definition replacement is not a historical-data backup or preservation guarantee.
- [ ] Inspect existing schedules separately. Do **not** schedule the exported updater for a target-capacity-only setup: it discovers all accessible capacities when run.
- [ ] Verify target capacity event permissions, event flow, KQL database, and dashboard after import; do not confuse this path with historical Capacity Metrics.

## 6. Go/no-go acceptance before resuming

These are **recommended checks**; deployment success alone is not acceptance.

- [ ] Expected schemas/tables exist for selected modules; Core includes `core.workspaces`, `core.capacities`, and `core.active_items`.
- [ ] Retained history, representative row counts, keys, types, and date ranges match the approved baseline/migration expectation.
- [ ] Restore source access and perform controlled loads in dependency order: Core/monitoring and costs before allocation, as applicable.
- [ ] Inspect child activity/notebook outcomes and optional branch states, not just the parent pipeline result; verify source freshness and coverage.
- [ ] Verify SQL endpoint/table visibility, Direct Lake partition schemas, model connections, refresh/re-framing, and report readiness with representative filters.
- [ ] If allocation is installed, check `allocation.run_log`, `validation_results`, mappings, and both fact tables; require no unresolved ERROR checks.
- [ ] Reconcile costs at comparable day/resource/subscription/currency and pool scope; explain unallocated cost, missing consumption, unmapped capacities, and other warnings.
- [ ] Treat blank/“Not comparable” reconciliation as inconclusive, not zero; do not combine currencies. See [allocation architecture](modules/cost-allocation/Architecture.md#facts-and-results).
- [ ] Record accepted warnings, evidence, and owner sign-off; resume only previously enabled schedules in dependency order and observe their first runs.

For ongoing checks, use [Operations](FOS_Operations.md); for initial-load sequencing, use [Quickstart](FOS_Quickstart.md).

## 7. If acceptance fails

Keep affected schedules paused, preserve logs/run IDs and current state, and determine whether failure concerns definitions, configuration, source access, or data.
Restoring an older deployment notebook or item definitions does **not** undo schema changes, initialization, merges, or data writes.
An older release may not support the new schemas or collection mode; do not deploy it blindly over the failed target.
Use only the rehearsed, compatible definition/configuration restore or separately tested data restore/cutback procedure.
Re-run acceptance before resuming. Unresolved environment-specific work includes legacy data migration, backup/restore mechanics, identity transfer, and downstream cutover.
