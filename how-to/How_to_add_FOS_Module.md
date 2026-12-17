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

- Admin Monitoring tables use `adm`, except metrics tables. The reserved `admin` name is not used as a schema.
- Admin Monitoring tables whose names contain `metrics` use `capacity_metrics`.
- Admin Monitoring transient tables use `staging` in `FOS_Lakehouse`.
- Admin Monitoring deployment metadata uses `config` in `FOS_Lakehouse`.
- Cost Analysis tables use `cost` in `FOS_Lakehouse`.
- Cost Allocation tables use `allocation` in `FOS_Lakehouse`.
- Direct Lake semantic model partitions declare the corresponding schema name.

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

Refresh a module's exported Fabric items with:

```powershell
python cicd/export_module.py --module <module-id>
```

### Capacity Utilization

On `feature/fos_v_0_9`, **Actions > Update FOS Resources > Run workflow > capacity-utilization** reads `fpm-capacity-events` from `FOS#fos_v_0_9`. It discovers the items in all subfolders and any databases attached to the discovered eventhouses. Item IDs and types distinguish items with the same display name. The export writes the full inventory to `config/modules/capacity-utilization/inventory.json` and the raw definitions to `src/modules/capacity-utilization/<type>/<item-id>/`.

The workflow previews by default: it validates the export without committing. To review definitions yourself, run `python cicd\export_module.py --module capacity-utilization` locally with Fabric CLI authenticated to the source tenant. Review the files for embedded credentials and tenant-specific settings before selecting **publish_definitions** in the workflow. The module is export-only, not deployable: data, connections, and cross-workspace bindings are not migrated by this update.

The [deployment order](../config/modules/capacity-utilization/deployment_order.json) is maintained separately from the export inventory. It records the dependency sequence for future deployment; it does not enable the module or rebind the raw definitions to a target workspace.

`current_fos_version.json` is module release metadata and is not copied into the temporary deployment payload. Other data filenames must be unique across modules unless their contents are identical.

## Validation

Run validation before publishing:

```powershell
python -m unittest discover -s tests -p 'test_*.py'
python cicd/release/compose_release.py --output "$env:TEMP/fos-release"
```

Composition fails for duplicate item names, invalid FOS IDs, missing dependencies, conflicting shared-resource ownership, inconsistent global configuration, or undeclared module payloads.

## Feature branch deployment

Run the **Create or Update Feature Branch** workflow with a feature name and choose a deployment scope:

```text
admin-monitoring
cost-analysis
cost-allocation
all
```

- If `feature/<name>` does not exist, it is created from `main`.
- If it exists, current `main` is merged into the feature branch and its existing commits are preserved.
- The selected module is passed directly to deployment; other enabled modules in `config/release.yaml` are not deployed. The dependencies of the selected module are added.
- `all` deploys every enabled module to the branch workspace. Optional modules (`enabled: false`, for example `cost-allocation`) are not part of `all`.
- The same deployment script runs for creation and update, so existing Fabric items in the feature workspace are updated in place.

The standalone **Deploy FOS from Repo** workflow uses the same dropdown. Reusable workflow callers may still provide a comma-separated `module_ids` value programmatically.