# FOS quickstart

> **Draft — practical onboarding guide.** Validate permissions, source availability, and results in a non-production workspace before production use.

FOS is a community-driven solution accelerator, not an official Microsoft service.
This guide covers a first deployment and first data loads, not a production service commitment.

**Three separate checkpoints:** deployment creates/configures items; source loads populate tables; report readiness requires usable data and correctly bound/refreshed semantic models.
A successful deployment alone does not establish either of the latter two.

## 1. Choose modules by goal

Set `modules_to_deploy` in the common [Deploy_FOS.ipynb](../scripts/Deploy_FOS.ipynb) parameter cell:

| Your goal | Exact value | Effective scope |
|---|---|---|
| Workspace, capacity, and active-item collection only | `"core"` | Core; no `FOS_Core_SM` or reports |
| Tenant monitoring, historical metrics, and FOS reports | `"admin-monitoring"` | Core + Capacity Metrics History + Admin Monitoring |
| Analyze Azure Fabric costs | `"cost-analysis"` | Cost Analysis |
| Start with the default integrated suite | `"all"` | Core + Capacity Metrics History + Admin Monitoring + Cost Analysis + Cost Allocation |
| Allocate costs to consumption | `"cost-allocation"` | Core + Capacity Metrics History + Admin Monitoring + Cost Analysis + Cost Allocation |

`None` also selects the enabled default modules; `all` does **not** include every optional module.
Explicit selections add declared dependencies. See [modular architecture](FOS_Modular_Architecture.md).

For **Capacity Utilization RTI**, use `all` in **Actions > Deploy FOS from Repo** or select `capacity-utilization` alone to deploy only Core, Capacity Metrics History, and the RTI items. The deployment notebook does not import the RTI items.
The dedicated importer does not import schedules or historical data and does not run the updater notebook.
Review its sources, permissions, and scope before running the updater: it discovers **all accessible capacities**, not just one selected capacity.
Do not blindly schedule it or treat its deployment as a working event feed.

## 2. Prepare only the prerequisites you need

For regular modules, use a Fabric-capacity-backed target workspace and an identity allowed to create the required Fabric items.
Test on non-production capacity first. PPU/shared Pro workspaces are not a substitute for Fabric capacity.
Review the [deployment guide](../how-to/How_to_deploy_FOS.md) and [authorization guide](../media/documentation/FOS_Authorization.md) for identity and tenant-setting details.

| Module | Additional preparation |
|---|---|
| Core | Configure the API connections and permissions for its selected collection mode. Default is tenant Admin API mode. |
| Admin Monitoring | Admin API access/service-principal tenant settings; the runtime identity permissions described in the authorization guide; a working Capacity Metrics app workspace/model, appropriate workspace access, and XMLA read access. |
| Cost Analysis | A populated Azure Cost Management FOCUS export or supported FinOps hubs source, plus storage/shortcut access. Creating exports requires the relevant Cost Management permissions. |
| Cost Allocation | Both monitoring consumption and Azure Fabric cost sources, with overlapping dates and identifiable Azure Fabric capacities. |

Core optionally supports workspace API mode **only without Admin Monitoring**.
Choose the mode before the first deployment; an existing `FOS_Lakehouse` cannot simply be switched to another mode.
Cost-only deployment does not require the monitoring Admin API or Capacity Metrics app setup.
Cost Allocation inherits the prerequisites of its dependencies.

Keep credentials in authorized Fabric connections/Key Vault, not notebook source or repository files.
Do not copy development tenant IDs, resource IDs, or secrets into your environment.

## 3. Deploy the selected regular modules

1. Download/import [scripts/Deploy_FOS.ipynb](../scripts/Deploy_FOS.ipynb) into the target FOS workspace.
2. Review its parameter cell, repository/release source, target settings, and `modules_to_deploy`.
3. Run the notebook and inspect all deployment/initialization results; resolve failures before proceeding.
4. Verify the selected items, folders, and shared schema-enabled `FOS_Lakehouse` exist.
5. In **Manage connections and gateways**, configure credentials for the connections used by your selection and verify access.

Regular modules share the FOS workspace and Lakehouse; they do not each require a new workspace.
Deployment can update existing items by name. Review [updates and migration](FOS_Update_and_Migration.md) and the [update guide](../how-to/How_to_update_FOS.md) before updating a used environment.
For precomposed/air-gapped archives, module scope is composed in advance rather than reselected at runtime.

**Deployment checkpoint:** expected items and initialization jobs are present/successful, and required connections are configured.
This is not yet a source-load or report-readiness checkpoint.

## 4. Configure runtime sources

Use the [configuration guide](FOS_Configuration.md) for detailed settings; the essentials for a first load follow.

### Core and Admin Monitoring

For Core, verify the selected mode's API connections and the identity's source access.
For Admin Monitoring, open **`FOS_Admin_Monitoring_Config`** (Variable Library) and review target values:

- `metric_workspace` and `metric_dataset`: the intended Capacity Metrics app workspace and semantic model.
- `has_tenant_domains` and `extract_powerbi_artifacts_only`: match the desired inventory scope.
- `use_keyvault` and the Key Vault/secret-name settings: use your authorized configuration; secret-name values are **names**, not secret contents.
- `activity_anonymize_*`: agree the activity-data privacy settings before collecting data.

Exported Variable Library values are development placeholders, not production defaults to accept blindly.
Some older deployment instructions describe these settings as pipeline parameters; use the current Variable Library and deployed definitions.
Confirm the effective runtime identity can access the Metrics app; successful API authentication alone is insufficient.

### Cost Analysis

Create a **Files shortcut named `focuscost`** in **`FOS_Lakehouse`**, pointing to the populated FOCUS source hierarchy.
Check the source files are readable before loading.
Use the [Cost Analysis source-export and shortcut guidance](modules/cost-analysis/Deploy.md) for source preparation and optional sources.
That upstream page also describes a standalone installer/separate workspace: **do not redeploy its standalone installer for this integrated module**.
Reservations and quotas are inactive by default; enable them only after their separate permissions and sources are configured.
See the [Cost Analysis module overview](modules/cost-analysis/README.md).

## 5. Perform the first loads in dependency order

### A. Load monitoring or Core

With Admin Monitoring deployed, run **`Load_FOS_Data_E2E`**:

The parent runs `Load_Core_E2E` first, then `Load_Admin_Monitoring_E2E` and `Load_Capacity_Metrics_E2E` in parallel. For an Admin-only rerun, use `Load_Admin_Monitoring_E2E` after verifying that Core data is current.

| Parameter | First-load choice | Current default / subsequent daily choice |
|---|---|---|
| `metric_days_in_scope` | Up to `14`, subject to source availability | `2` |
| `activity_days_in_scope` | `28`, subject to source availability | `2` |
| `display_data` | `false` unless investigating | `false` |
| `om_top_n_semantic_models_per_capacity` | Leave `0` unless intentionally configuring this feature | `0` |

These are bounded source extraction windows, not a promise of unlimited historical recovery.
Inspect child activities and notebook outputs: the orchestrator contains **Completed** dependencies, so a green parent status alone is not proof every source loaded.

For **Core-only**, run `Core` → `Load_Core_E2E`. It refreshes the workspace, capacity, and active item inventories.
Do not run it alongside `Load_FOS_Data_E2E`, which already invokes the Core loaders.

### B. Load costs

After the shortcut is ready, run **`Load Cost_Analysis E2E`**.
Its default month offsets are `FromMonth = -6`, `ToMonth = 0`; choose a range covered by your exports.
A subsequent daily choice is `FromMonth = -1`, `ToMonth = 0` to revisit recent costs.
Confirm **`cost.focus_fabric`** contains the expected Fabric costs and dates.

### C. Allocate only after both sources succeed

Confirm **`capacity_metrics.capacity_metrics_by_item_by_operation_by_day`** and **`cost.focus_fabric`** are populated with sufficient overlapping dates.
Then run **`Load_Cost_Allocation_E2E`** with `reload_days = 45`, `fail_on_error = true`.
The first allocation load computes all available input history, irrespective of the rolling reload window.
Read ERROR and WARN checks in **`allocation.validation_results`**, then explicitly refresh **`Cost_Allocation_SM`**.
The allocation pipeline runs the notebook only; it does not refresh this model.
See [Deploy and use Cost Allocation](modules/cost-allocation/Deploy_and_Use.md) for mappings and [validation](modules/cost-allocation/Validation.md).

## 6. Verify readiness and move to daily operation

- **Source-load checkpoint:** child runs succeeded; expected tables contain the intended scope/dates; investigate empty inputs and warnings rather than relying on pipeline color.
- **Report-readiness checkpoint:** check model bindings/access, refresh the relevant semantic models as required, then verify expected dates and figures in each selected report. Do not assume every model refresh is automatic.
- For allocation, check reconciliation and unallocated-cost reasons; allocated cost is a calculation, **not an Azure bill**.
- Core-only intentionally has no reporting model/report to validate.

Only after these checks, configure your own schedules/dependencies and monitoring; deployment is not an automatic daily scheduler.
Avoid overlapping runs. Run allocation after **successful** monitoring and cost loads, then refresh its model.
Continue with the [operations guide](FOS_Operations.md) for daily checks, recovery, ownership, and updates.
