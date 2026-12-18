# FOS configuration reference

> **Draft — target review required.** This reference follows the current checked-out source,
> including the modular Core implementation. Exported identifiers and development settings
> are not production recommendations. Review every target before deployment or scheduling.

Start with [Quickstart](FOS_Quickstart.md), [Operations](FOS_Operations.md),
[Update and Migration](FOS_Update_and_Migration.md), and [Modular Architecture](FOS_Modular_Architecture.md).

## Deployment selection and source

Source: [deployment notebook](../scripts/Deploy_FOS.ipynb),
[release manifest](../config/release.yaml), and [composer](../cicd/release/compose_release.py).

| Notebook parameter | Actual default | Meaning |
|---|---|---|
| `modules_to_deploy` | `None` | `None` or `"all"` selects enabled modules; comma-separated IDs or a list selects explicitly, including required dependencies. |
| `core_api_mode` | `"admin"` | `"admin"` or `"workspace"`; independent of module selection. |
| `local_deployment_lakehouse` | `None` | Download and compose normally; otherwise read precomposed archives from a named Lakehouse in the current workspace. |
| `current_branch` | `None` | With `git_repository_full_name`, rewrites matching raw GitHub references inside deployed definitions. |
| `git_repository_full_name` | `None` | Repository owner/name for that rewrite; not a download-source selector. |

Currently enabled modules are `core`, `admin-monitoring`, `cost-analysis`, and `capacity-utilization`.
`cost-allocation` is opt-in and adds Admin Monitoring and Cost Analysis dependencies.
Do not assume `"all"` includes disabled modules.

Safe direct-notebook example (review the target and permissions first):

```python
modules_to_deploy = "core"
core_api_mode = "workspace"
local_deployment_lakehouse = None
```

For staged deployment, the Lakehouse must contain `Files/deployment_files/src.zip`,
`config.zip`, and `data.zip`, with archive entries rooted at `src/`, `config/`, and
`data/` respectively. Module selection happens **before** packaging: a nonempty
selection other than `"all"` is rejected alongside `local_deployment_lakehouse`.
The notebook rejects a mode that differs from a recorded precomposed archive mode.

Direct downloads currently use `GT-Analytics/fos_release`, branch `main`, assigned
inside the download cell. Setting `current_branch` alone does not change this.
When both rewrite parameters are set, matching raw-content URLs are rewritten to
that repository's `refs/heads/<branch>` URLs; otherwise the download-source values
are used. This is branch-oriented rewriting, not a general tag/SHA source override.
Review staged notebook references as well as payload provenance.

## GitHub Actions / composition

Source: [Deploy FOS from Repo workflow](../.github/workflows/deploy-fos-from-repo.yml)
and [runner deployment script](../cicd/release/deploy_fos.py).

| Surface | Current behavior |
|---|---|
| Manual workflow `module_id` | Choice of module or `all`; defaults to `all`. Select `capacity-utilization` for Utilization plus Core. |
| Reusable workflow `module_ids` | Comma-separated selection; preferred over compatibility `module_id`. Empty input falls back to `all`. |
| `FOS_MODULE_IDS` | Composer/runner selection; empty means enabled modules. Runner also accepts legacy `FOS_MODULE_ID` as fallback. |
| `core_api_mode` / `FOS_CORE_API_MODE` | Workflow input becomes environment setting; default `admin`. Composer validates the two supported modes. |
| Reusable workflow `ref` | Checkout branch, tag, or commit SHA; defaults to the triggering ref. Distinct from notebook URL rewriting. |
| `cicd/release/repo_config.yaml` | Central `workspace` for deployment and all module item/table exports; `capacity`, `admin_group`; runner staging Lakehouse key `deploy_lakehouse` defaults to `LH_Temp`. Configure the workspace once here, not in module source configs. |

The runner composes selected modules before staging and passes the mode to the
deployment notebook. The notebook's direct-selection helper sets or clears
`FOS_MODULE_IDS`; do not rely on an inherited environment value instead of its parameter.
All selections, including `all`, recursively include declared dependencies even
when those dependencies are disabled by default. Capacity Utilization includes Core.
If the Actions dropdown lacks `capacity-utilization`, verify the repository and
workflow branch, publish the updated workflow to the default branch, and reopen
**Run workflow**; changing only module payload files does not update the dropdown.
Workflow credentials are secret-store inputs, not values to paste into configuration
examples, notebooks, logs, or this reference.

## Core API mode and generated parameters

Source: [Core mode generator](../cicd/release/core_mode.py),
[collection-mode guard](../data/modules/core/fos_core_workspace.py), and
[Core pipeline exports](../src/modules/core).

`admin` retains the administrative API exports. `workspace` generates pipelines
using Fabric workspace/item APIs and the same general Fabric API connection; inventory is
limited to what the connection identity can access. Admin Monitoring requires
`admin`, so composition rejects `workspace` with it, including through dependencies.

**Authentication warning:** selecting only Core does not reduce authentication
scope or grant/revoke permissions. Review REST connection credentials, notebook
execution identity, API permissions, and accessible workspaces separately.
An API mode is not a security boundary or an authorization setting.

Core and Admin Monitoring share `fos pbi-service-api general` (base
`https://api.powerbi.com/v1.0/myorg`) and `fos fabric-service-api general` (base
`https://api.fabric.microsoft.com/v1`). Admin activities include `admin/` in the
relative URL; workspace-mode Core needs only the Fabric connection and uses
non-admin relative paths. Token audiences are unchanged. Configure each
connection identity with the permissions needed by the selected endpoints.

| Pipeline surface | Actual default / requirement |
|---|---|
| Exported Core pipelines in `admin` | `display_data`: Boolean `false`. |
| `Load_FOS_Core_E2E` | Workspace-root Core orchestrator; forwards `display_data` to all three loaders. |
| Generated workspace pipelines | `display_data`: Boolean `false`. |
| Workspace `Load_Capacities_E2E` | Additional `include_capacity_details`: Boolean `false`; optional capacity-detail API call. |
| Generated `Load_Core_Workspace_Items_Page` | Internal `workspaces` array and `raw_directory` string have no defaults; parent supplies them. |

The generator passes `core_api_mode="workspace"`, raw paths and run IDs to transfer
notebooks; these are not additional user-facing parameters on every pipeline.
Initialization records mode in `FOS_Lakehouse.config.core_collection_mode`.
Changing mode on an initialized Lakehouse is rejected. Workspace initialization
also rejects nonempty pre-existing Core inventory without a matching mode marker.
Use a separate target for a different mode; do not delete the marker to bypass this.

## Admin Monitoring: library versus run parameters

Source: [VariableLibrary definition](../src/modules/admin-monitoring/FOS_Admin_Monitoring_Config.VariableLibrary/variables.json)
and [Admin Monitoring source](../src/modules/admin-monitoring).
Configure the deployed **`FOS_Admin_Monitoring_Config`** library in the target.
These settings are not parameters on `Load_FOS_Data_E2E`.

| Library variable(s) | Type / actual default or target action |
|---|---|
| `metric_workspace`, `metric_dataset` | Strings: set `<capacity-metrics-workspace-id>` and `<capacity-metrics-model-id>`; target review required. No exported IDs reproduced here. |
| `has_tenant_domains` | Boolean `true`; review against tenant setup. |
| `extract_powerbi_artifacts_only` | Boolean `false`; review intended inventory scope. |
| `use_keyvault` | Boolean `false`; inventory notebook can use Key Vault-backed service-principal authentication when enabled. |
| `keyvault_name` | String `<key-vault-name>`; target review required. |
| `keyvault_sp_tenant_secret_name`, `keyvault_sp_clientId_secret_name` | Strings `<tenant-id-secret-name>`, `<client-id-secret-name>`: **secret names**, not tenant/client values. |
| `keyvault_sp_secret_secret_name`, `keyvault_sp_enterprise_object_id_secret_name` | Strings `<client-secret-name>`, `<enterprise-object-id-secret-name>`: **secret names**, never secret contents. |
| `activity_anonymize_tables`, `activity_anonymize_files` | Booleans `false`, `false`: activity-table hashing and raw activity-file deletion controls. |
| `activity_anonymize_after_days` | Integer `0`: threshold used by activity anonymization; review privacy requirements before loading. |

Pipeline defaults are separate and may differ between parent and standalone runs:

| Pipeline | Actual parameters and defaults |
|---|---|
| `Load_FOS_Data_E2E` | `metric_days_in_scope=2`, `activity_days_in_scope=2`, `display_data=false`, `om_top_n_semantic_models_per_capacity=0`. |
| `Load_Activities_E2E` | `fromDateDayAgo=28`, `display_data=false`; parent passes its `activity_days_in_scope`. |
| `Load_Capacity_Metrics_E2E` | `metric_days_in_scope=2`, `display_data=true`; parent passes both settings explicitly. |
| `Load_Optimization_Module_E2E` | `display_data=false`, string `top_n_semantic_models_per_capacity="5"`; parent passes its top-N value instead. |
| Other Admin collection pipelines | `display_data=false`; consult the selected pipeline definition. |
| `Maintenance_for_FOS` | String `vacuum_number_of_days="14"`; assess retention needs before changing. |

Optimization additionally exposes string pipeline parameters `keyvault_name`,
`keyvault_sp_tenantId_secret_name`, `keyvault_sp_clientId_secret_name`,
`keyvault_sp_secret_secret_name`, and `keyvault_sp_ent_app_object_id_secret_name`.
These are a **separate pipeline contract**, not the library variable spellings.
Review their target-specific defaults explicitly; the parent does not forward these
Key Vault settings. Do not copy exported development vault or secret-name settings.

## Cost modules

| Module / surface | Actual source default | Recommendation / required setup |
|---|---|---|
| Cost Analysis `Load Cost_Analysis E2E` | Integer `FromMonth=-6`, `ToMonth=0`. | For routine daily loads, the module guide recommends `-1`, `0` to revisit previous-month corrections; this is **not** the exported default. |
| Cost Analysis `Load Reservations` | Integer `FromMonth=-6`, `ToMonth=0`. | Review the required reservation history separately. |
| Cost Analysis shortcut | Loader reads `Files/focuscost` on `FOS_Lakehouse`. | Create the Files shortcut named **`focuscost`** there; review storage access and export hierarchy. |
| Cost Allocation `Load_Cost_Allocation_E2E` | Integer `reload_days=45`, Boolean `display_data=false`, Boolean `fail_on_error=true`. | Schedule after consumption and cost loads; `reload_days=0` requests full history. First load and detected changes can expand the window. |

Source: [Cost Analysis pipeline](../src/modules/cost-analysis/Load%20Cost_Analysis%20E2E.DataPipeline/pipeline-content.json),
[FOCUS loader](../src/modules/cost-analysis/01_Load_Focus.Notebook/notebook-content.ipynb),
[Cost Analysis guide](modules/cost-analysis/Deploy.md), [module bindings](../config/modules/cost-analysis/deployment_config.yaml), and
[Cost Allocation pipeline](../src/modules/cost-allocation/Load_Cost_Allocation_E2E.DataPipeline/pipeline-content.json).
Older standalone deployment steps in the Cost Analysis guide are not the modular deployment contract.

Cost Allocation configuration lives in Delta tables:
`allocation.config_capacity_map_override`, `allocation.config_workspace_mapping`,
`allocation.config_cost_pool_policy`, and `allocation.config_meter_pool_override`.
Edit via Spark against `FOS_Lakehouse`, not the read-only SQL analytics endpoint.
See [Deploy and Use](modules/cost-allocation/Deploy_and_Use.md) for columns, policy
examples, prerequisites and validation. Allocated cost is a calculation, not a bill.

## Capacity Utilization: real-time bindings

Include `capacity-utilization` in `modules_to_deploy` in [Deploy_FOS.ipynb](../scripts/Deploy_FOS.ipynb).
The target workspace must be on a Fabric capacity, and the deployment identity needs
capacity admin access to configure its capacity event sources.
The notebook binds the initial Eventstream to that capacity and rebinds database,
dashboard and pipeline references. It also replaces the updater notebook's default
and known Lakehouse bindings with the target workspace's `FOS_Lakehouse` on both
creation and update, preserving other notebook dependencies. The target Lakehouse
must already exist (Core deploys it); a missing or ambiguous match stops the import.
Raw exports retain source IDs, so rerun deployment from a release containing this
binding fix to repair an existing notebook attachment; re-exporting alone will not
repair it. It imports six items; schedules are not imported
or changed. Review existing matching items before importing: definitions can be updated.
New and existing Utilization items are placed in the **Capacity Utilization** folder.
The KQL database moves with its parent Eventhouse rather than being moved separately.
Export validation accepts both the original ID-based dashboard binding and the
named `manual-kusto` binding written by deployment, so deployed items can be
exported again. The database reference must still match the selected database;
unrelated dashboard and saved-query database references are rejected.

The [capacity update notebook](../src/modules/capacity-utilization/Capacity%20Events%20Update%20Eventstream.Notebook/)
subsequently discovers capacities using its execution identity and updates the
Eventstream. Review that identity and capacity-admin scope before running/scheduling;
the imported initial capacity binding is not a permanent manual capacity allowlist.
The updater connects both overview and operation sources by their actual source
names, refreshing names from the current capacity name/SKU while preserving source
IDs. Export/import failures stop the notebook rather than being suppressed. After
import, it exports the definition again and verifies the sources and default-stream
connections; a mismatch fails the run instead of reporting success.

If a capacity is listed but its source does not connect, check the source's runtime
error, not just the exported definition. Verify the executing identity has the
Fabric capacity admin role (Azure resource IAM access alone is not that role).
[Capacity operation events do not support cross-region subscriptions](https://learn.microsoft.com/en-us/fabric/real-time-hub/explore-fabric-capacity-operation-events):
the Eventstream must be in the same region as the source capacity. The updater
does not currently filter capacities by region.

## Capture and update checklist

- Record source ref, selected modules, Core mode, target names and staging settings.
- Capture deployed library settings, pipeline defaults/run overrides, connection
  identities, shortcut targets and allocation configuration in access-controlled storage.
- Record schedules separately; never capture secret contents in documentation or logs.
- Before updating, compare captured configuration with incoming definitions and
  review [Update and Migration](FOS_Update_and_Migration.md); do not assume all settings survive.
- After deployment, recheck effective values, bindings, identities and schedules,
  then validate scoped collection and data freshness using [Operations](FOS_Operations.md).
