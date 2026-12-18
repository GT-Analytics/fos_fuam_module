# Add a FOS Module

FOS modules are developed independently and synchronized into isolated paths in the release repository. Every module uses the same file schemas and differs only by its module directory.

## Required structure

Replace `<module-id>` with a stable lowercase identifier:

```text
cicd/modules/<module-id>/
  item_src_config.yaml
config/modules/<module-id>/
  module.yaml
  deployment_config.yaml
  deployment_order.json
data/modules/<module-id>/
  current_<module>_version.json
  ...
src/modules/<module-id>/
  <Fabric item folders>
docs/modules/<module-id>/
  ...
```

The release repository owns these shared files:

```text
cicd/release/
config/release.yaml
scripts/Deploy_FOS.ipynb
```

Module development repositories also contain the shared exporter:

```text
cicd/export_module.py
```

## Release configuration

Add the module to `config/release.yaml`:

```yaml
modules:
  - id: <module-id>
    enabled: true
    order: 20
```

Declare module metadata and dependencies in `config/modules/<module-id>/module.yaml`:

```yaml
schema_version: 1
id: <module-id>
display_name: Example Module
version: 1.0.0
dependencies:
  - admin-monitoring
```

### Optional modules

Set `enabled: false` in `config/release.yaml` for a module that must not be part of the default release. An optional module is not deployed by `all`, and it is deployed when it is selected explicitly (`modules_to_deploy`, the `module_id` of the deployment workflows) together with its `dependencies`. `config/release.yaml` is owned by the release repository: when you publish an optional module, add its entry there as well, otherwise the composition fails with "Module payloads are not declared in config/release.yaml".

`cost-allocation` is an example: it reads the tables of `admin-monitoring` and `cost-analysis`, writes only to its own schema and is documented in [docs/modules/cost-allocation](../docs/modules/cost-allocation/README.md).

`core` deploys Workspaces, Capacities, and Active Items and initializes only their Lakehouse tables. `admin-monitoring` includes `core` as a dependency, initializes the remaining tables, and keeps `Load_FOS_Data_E2E` and the existing reports. Item names and IDs are unchanged so the orchestrator can still call the Core pipelines.

## Workspace folders

`deployment_config.yaml` supports folders at any supported Fabric folder depth. The module must be the first-level folder, with functional folders nested below it:

```yaml
folders:
  - name: Example Module
    folders:
      - name: Deployment
        items:
          - Init_Example.Notebook
      - name: Reporting
        items:
          - Example_SM.SemanticModel
          - Example_Report.Report
      - name: Operations
        folders:
          - name: Daily
            items:
              - Load_Example.DataPipeline
```

Each folder may contain both `items` and child `folders`. Folder names must be unique among siblings, but the same name can be reused beneath different module roots.

## Lakehouse schemas

FOS creates Lakehouses with schema support enabled. Current schema ownership is:

- Core inventory, supporting tables and inventory history use `core`.
- Admin Monitoring tables use `adm`, except metrics tables. The reserved `admin` name is not used as a schema.
- Admin Monitoring tables whose names contain `metrics` use `capacity_metrics`.
- Admin Monitoring transient tables use `staging` in `FOS_Lakehouse`.
- Admin Monitoring deployment metadata uses `config` in `FOS_Lakehouse`.
- Cost Analysis tables use `cost` in `FOS_Lakehouse`.
- Cost Allocation tables use `allocation` in `FOS_Lakehouse`.
- Direct Lake semantic model partitions declare the corresponding schema name.

For declarative initialization, add `data/modules/<id>/table_definitions.yaml` and an initializer calling the staged `fos_table_definitions.py` runtime with its module ID. Declare its schemas in `deployment_config.yaml`. Composition includes only selected catalogs and rejects duplicate ownership. An optional `cicd/modules/<id>/table_src_config.yaml` enables the read-only extraction action without changing its code. See [Manage table definitions](How_to_manage_table_definitions.md).

When introducing module-specific schemas later, migrate the tables first and then update the corresponding notebook table names, relative Delta paths, pipeline datasets, and semantic model partition `schemaName` values together.

Existing non-schema Lakehouses can't currently be converted in place by Fabric. Deployment validates `properties.defaultSchema` and stops with a migration error if an existing Lakehouse isn't schema-enabled. Create replacement schema-enabled Lakehouses and migrate existing data before updating such a workspace.

## Deterministic IDs

All modules use the overarching FOS namespace. IDs must be generated from the Fabric item name only:

```python
uuid.uuid3(uuid.NAMESPACE_DNS, "FOS" + item_name)
```

The module ID must not be included in UUID generation. Fabric item names must therefore be unique across enabled modules.

## Synchronization

Set `MODULE_ID` in both module sync workflows. Synchronization replaces only these paths in the destination repository:

```text
config/modules/<module-id>
data/modules/<module-id>
src/modules/<module-id>
docs/modules/<module-id>  # optional
```

The exporter and `item_src_config.yaml` remain development-only and are not synchronized. Other modules and release-owned files are not modified.

Apply the initial Core split as one coordinated release-repository change: copy both the `core` and `admin-monitoring` payloads and add `core` to the release branch's `config/release.yaml`. The single-module sync workflows do not publish both payloads in one run. Deploy the split to the development workspace before re-exporting either module.

Core's optional workspace API mode also needs the release-owned
`cicd/release/core_mode.py`, the updated composer, deployment notebook and deployment
workflow. Publish these together with the Core payload. The composer generates
workspace-mode pipelines (including the item-page child pipeline); the checked-in
pipeline exports remain the default admin implementations. Core's shared
normalization helper is shipped in `data/modules/core/fos_core_workspace.py` and
staged in the Lakehouse by the deployment notebook.

Refresh a module's exported Fabric items with:

```powershell
python cicd/export_module.py --module <module-id>
```

### Capacity Utilization

All module exports use the single `workspace` in [repo_config.yaml](../cicd/release/repo_config.yaml). Module `item_src_config.yaml` files select items, connections, references, or a source folder; they do not configure a separate workspace.

**Actions > Update FOS Resources > Run workflow > capacity-utilization** exports only the `items` listed in [item_src_config.yaml](../cicd/modules/capacity-utilization/item_src_config.yaml) from that central workspace. It does not search for a folder or automatically include other items attached to an Eventhouse. Edit the list to control what lands in the repository; use exact `<display-name>.<type>` names, including the deployed database name `Capacity_Utilization.KQLDatabase`. Items may be at the workspace root or in any folder.

The `export_format: raw` setting preserves the definitions and original reference IDs required by Utilization's deployment handler. Like other modules, it uses Fabric CLI `fab export` to write definitions to `src/modules/capacity-utilization/<display-name>.<type>/`, including notebooks as `notebook-content.ipynb`. It records selected item IDs and paths in `config/modules/capacity-utilization/inventory.json` and regenerates `deployment_order.json` in configured list order. Keep the six supported Utilization item types in dependency order: Eventhouse, KQLDatabase, Eventstream, Notebook, DataPipeline, KQLDashboard. Changing that contract requires updating the deployment handler as well. Items can share a display name if their types differ. Missing or ambiguous selections and failed exports stop without replacing the existing snapshot. Existing Git-source `.py` notebook snapshots remain deployable until the next export replaces them with `.ipynb`.

The workflow validates the export and automatically commits and pushes changed definitions to the selected branch, like other modules. It does not deploy them. Publish changes to the central workspace or module exporter configuration on the branch selected in **Run workflow** before running the export; the workflow only commits `src/modules/<module-id>/` and `config/modules/<module-id>/`, not `cicd/`. Before running it after source changes that could introduce credentials, review a local export with `python cicd\export_module.py --module capacity-utilization` using Fabric CLI authenticated to the source tenant. Keep embedded credentials out of source definitions; tenant-specific identifiers are not secrets.

After publishing the definitions, include `capacity-utilization` in `modules_to_deploy` in [Deploy_FOS.ipynb](../scripts/Deploy_FOS.ipynb), or select it in **Deploy FOS from Repo** to run the same notebook from Actions. Deployment follows the [deployment order](../config/modules/capacity-utilization/deployment_order.json) and binds the Eventstream to the target workspace's capacity and KQL database. It rebinds the pipeline, dashboard and saved KQL tab to target items. A new database is created as `Capacity_Utilization` to satisfy the API's naming rules. It does not import historical data or pipeline schedules, change existing schedules, or run the updater notebook. Do not schedule the exported updater if you only want the target capacity: it discovers all accessible capacities when run.

The deployment identity needs permission to create or update items in the target workspace and subscribe to the target capacity's events.

`current_fos_version.json` is module release metadata and is not copied into the temporary deployment payload. Other data filenames must be unique across modules unless their contents are identical.

## Validation

Run validation before publishing:

```powershell
python -m unittest discover -s tests -p 'test_*.py'
python cicd/release/compose_release.py --output "$env:TEMP/fos-release"
```

For workspace-mode Core, also run:

```powershell
python -m unittest tests.test_core_workspace
python cicd\release\compose_release.py --module core --core-api-mode workspace --output "$env:TEMP\fos-core-workspace"
$env:FOS_TEST_SPARK = "1" # Optional: requires an installed local PySpark/Java runtime
python -m unittest tests.test_core_workspace.WorkspaceNormalizationTests
```

Composition fails for duplicate item names, invalid FOS IDs, missing dependencies, conflicting shared-resource ownership, inconsistent global configuration, or undeclared module payloads.

## Feature branch deployment

Before using either deployment workflow, configure **Settings → Secrets and variables → Actions** in each calling repository:

| Actions setting | Name | Value |
| --- | --- | --- |
| Repository variable | `FOS_PROJECT_BASE_NAME` | Feature workspace prefix, e.g. `FOS`. Use letters, numbers, spaces, underscores, or hyphens. |
| Repository variable | `FABRIC_CAPACITY_NAME` | Name of the Fabric capacity accessible to the deployment identity. |
| Repository variable | `ENTRA_OBJECT_ID` | Object ID (GUID) of the Entra group that should have workspace Admin access. |
| Repository secrets | `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `AZURE_TENANT_ID` | Credentials for the service principal in the same tenant as the capacity and group. |

Set these before adopting the updated workflows: there is no fallback to the old YAML keys. The project prefix is only required by **Create or Update Feature Branch**. The central `workspace` remains in [`cicd/release/repo_config.yaml`](../cicd/release/repo_config.yaml) on the checked-out ref and is used for deployment and all module exports, including table metadata. A feature run updates it once to `<prefix>#<feature>`; it does not rewrite module source configs.

The deployment identity needs access to the named capacity, permission to create workspaces, and Admin access on any existing target workspace. Deployment stops if the workspace is on a different capacity or the admin group cannot be configured. Changing `FABRIC_CAPACITY_NAME` does not move an existing workspace. Changing the prefix does not rename any workspaces, but rerunning feature-branch setup will point that branch at the newly derived name.

Run the **Create or Update Feature Branch** workflow with a feature name and choose a deployment scope:

```text
core
admin-monitoring
cost-analysis
cost-allocation
capacity-utilization
all
```

- If `feature/<name>` does not exist, it is created from `main`.
- If it exists, current `main` is merged into the feature branch and its existing commits are preserved.
- The selected module is passed directly to deployment with its dependencies. For example, `capacity-utilization` deploys Core and Capacity Utilization, but not Admin Monitoring.
- `all` deploys every enabled module to the branch workspace. Optional modules (`enabled: false`, for example `cost-allocation`) are not part of `all`.
- The same deployment script runs for creation and update, so existing Fabric items in the feature workspace are updated in place.

The standalone **Deploy FOS from Repo** workflow uses the same dropdown. Reusable workflow callers may still provide a comma-separated `module_ids` value programmatically.