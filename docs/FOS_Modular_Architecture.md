# FOS modular architecture

FOS (Fabric Observability Suite) is a set of independently maintained modules, assembled into a selected deployment for a Fabric workspace. Modules separate responsibilities and release payloads; they do **not** require a separate workspace or Lakehouse per module.

This page describes the module contracts and deployment architecture in this repository. For collection pipelines, notebooks, and reports, see the [Fabric runtime architecture](../media/documentation/FOS_Architecture.md). For implementation steps, see [Add a FOS module](../how-to/How_to_add_FOS_Module.md).

For a first deployment and initial data load, start with the [Quickstart](FOS_Quickstart.md). For scheduling, health checks, and recovery procedures, use the [operations handbook](FOS_Operations.md).

## 1. Modules and dependencies

| Module ID | Responsibility | Default deployment | Declared dependencies |
|---|---|---|---|
| `core` | Collect Workspaces, Capacities, and Active Items; initialize their tables and provide the shared `FOS_Lakehouse`. | Included | None |
| `capacity-utilization-history` | Historical Capacity Metrics pipeline, notebooks, configuration, and Lakehouse tables. | Included | `core` |
| `admin-monitoring` | Tenant-wide monitoring, activities, inventory, settings, maintenance, and existing FOS models and reports. `Load_Admin_Monitoring_E2E` owns the Admin collection steps; `Load_FOS_Data_E2E` invokes the module pipelines. | Included | `core`, `capacity-utilization-history` |
| `cost-analysis` | Load and analyze Azure cost data, reservations, and quotas, with its own semantic model and report. | Included | None |
| `cost-allocation` | Combine monitoring consumption and cost data into persisted allocation results, with its own semantic model and report. | Included | `admin-monitoring`, `capacity-utilization-history`, `cost-analysis` |
| `capacity-utilization` | Import the Real-Time Intelligence items: Eventstream, Eventhouse/KQL database, dashboard, and updater items. | Included by the GitHub workflow; not imported by the deployment notebook | None for the RTI importer |

The source of truth is [release.yaml](../config/release.yaml) for inclusion and order, and each module's [manifest](../config/modules/) for dependencies and shared-resource declarations.

```mermaid
flowchart TB
    subgraph Standard["Default release: all"]
        direction LR
        Core["core<br/>Workspaces, Capacities, Active Items"]
        History["capacity-utilization-history<br/>Historical Capacity Metrics"]
        Admin["admin-monitoring<br/>Tenant monitoring and reports"]
        Cost["cost-analysis<br/>Azure costs, reservations, quotas"]
        Allocation["cost-allocation<br/>Allocation and reporting"]
        Core -->|required by| History
        Core -->|required by| Admin
        History -->|required by| Admin
        History -->|required by| Allocation
    end
    RTI["capacity-utilization<br/>Separate RTI import in GitHub Actions"]
    Admin -->|required by| Allocation
    Cost -->|required by| Allocation
    classDef standard fill:#CFE4FA,stroke:#0078D4,color:#000000
    classDef optional fill:#E8DAEF,stroke:#5C2D91,color:#000000
    class Core,History,Admin,Cost,Allocation standard
    class RTI optional
```

Arrows mean **declared deployment dependency**, not data flow. The real-time event path does not replace the historical Capacity Metrics tables used by Admin Monitoring and Cost Allocation.

### Selection rules

- `all` (or `modules_to_deploy = None` in the deployment notebook) selects modules with `enabled: true`. It does not mean every directory in the repository.
- Explicit module selection recursively adds its declared dependencies, including dependencies that are not enabled by default.
- Modules are processed by the `order` value in the release configuration, then by ID. Keep dependencies earlier than their consumers; the composer does not perform a topological sort.
- `shared_resources.uses` documents resource usage. It does **not** automatically select the module listed as its provider.
- Selecting modules defines what is deployed or updated. It is not a request to uninstall unselected modules or start their scheduled data loads.

Examples for the [deployment notebook](../scripts/Deploy_FOS.ipynb):

| `modules_to_deploy` | Effective module scope |
|---|---|
| `"core"` | Core only; no Admin Monitoring orchestrator or reports |
| `"admin-monitoring"` | Core + Capacity Metrics History + Admin Monitoring |
| `"cost-analysis"` | Cost Analysis only, using the common Lakehouse name |
| `"cost-allocation"` | Core + Capacity Metrics History + Admin Monitoring + Cost Analysis + Cost Allocation |
| `"all"` | Core + Capacity Metrics History + Admin Monitoring + Cost Analysis + Cost Allocation |

Select `all` in **Actions > Deploy FOS from Repo** to also import the RTI items, or select `capacity-utilization` on its own to deploy Core, Capacity Metrics History, and RTI. The RTI items use a [dedicated importer](../cicd/release/deploy_capacity_utilization.py). It does not import historical data or pipeline schedules and does not run the updater notebook.

## 2. A module is a contract, not just a pipeline

Each regular module has isolated repository paths:

```text
config/modules/<module-id>/
  module.yaml                 # Identity, version, dependencies, shared resources
  deployment_config.yaml      # Connections, folders, schemas, model bindings, init jobs
  deployment_order.json       # Ordered item names and deterministic FOS IDs
src/modules/<module-id>/      # Exported Fabric item definitions
data/modules/<module-id>/     # Initialization assets and module version metadata
docs/modules/<module-id>/     # Module-specific documentation, where supplied
cicd/modules/<module-id>/
  item_src_config.yaml        # Development workspace and export selection
```

Module development and the assembled release have different ownership:

| Module-owned | Release-owned |
|---|---|
| Module payload under `config`, `src`, `data`, and optional `docs` | Module selection and order in `config/release.yaml` |
| Development export selection under `cicd/modules/<module-id>` | Shared composition/deployment tooling under `cicd/release` |
| Module collection, transformation, initialization, and reporting items | Shared deployment notebook `scripts/Deploy_FOS.ipynb` |

Module synchronization replaces only that module's payload paths. The exporter and its source-workspace configuration remain development-only. A new module must also be registered in the release repository; synchronizing a payload does not register it automatically.

### Stable references across modules

All modules use the same deterministic ID convention:

```python
uuid.uuid3(uuid.NAMESPACE_DNS, "FOS" + item_name)
```

Here, `item_name` is the full deployment name, for example `Load_Items_E2E.DataPipeline`. The module ID is deliberately **not** part of the namespace. Source item names must therefore be unique across composed modules.

For cross-module references, use `reference_items` in the development export configuration. For example, [Admin Monitoring's export configuration](../cicd/modules/admin-monitoring/item_src_config.yaml) references `Load_Core_E2E` and `Load_Capacity_Metrics_E2E`. The exporter rewrites their source IDs to FOS IDs without copying those pipelines into Admin Monitoring or adding them to its deployment order.

This keeps `Load_FOS_Data_E2E` working after the Core split while Core remains the only owner of those pipeline definitions.

## 3. From development to deployment

```mermaid
flowchart TB
    Dev["Module development workspace<br/>Fabric items"]
    Export["Export module<br/>item_src_config.yaml + export_module.py"]
    Payload["Module payload<br/>config / src / data / docs"]
    Sync["Module-scoped synchronization<br/>Preserve other modules and release-owned files"]
    Release["Release repository<br/>Module payloads + release.yaml"]
    Select["Select modules<br/>Defaults or explicit IDs + dependencies"]
    Compose["compose_release.py<br/>Validate, merge, prepare Core API mode"]
    Flat["Composed deployment payload<br/>config / src / data"]
    Deploy["Deploy_FOS.ipynb<br/>Direct download or precomposed archives"]
    Workspace["Target Fabric workspace<br/>Items, folders, connections, schemas, initialization"]
    Import["Dedicated Capacity Utilization RTI importer<br/>GitHub workflow: all or capacity-utilization"]
    Dev --> Export --> Payload --> Sync --> Release
    Release --> Select --> Compose --> Flat --> Deploy --> Workspace
    Release -.-> Import --> Workspace
    classDef repository fill:#CFE4FA,stroke:#0078D4,color:#000000
    classDef processing fill:#DFF6DD,stroke:#107C10,color:#000000
    classDef runtime fill:#E8DAEF,stroke:#5C2D91,color:#000000
    class Payload,Release,Flat repository
    class Export,Sync,Select,Compose,Deploy,Import processing
    class Dev,Workspace runtime
```

The [composer](../cicd/release/compose_release.py) turns module directories into the flat payload expected by the common deployment notebook:

1. Resolve the requested module set and declared dependencies.
2. Read manifests, deployment configurations, and deployment orders.
3. Validate module contracts, deterministic IDs, source item ownership, folder references, and compatible shared configuration.
4. Merge connections, Lakehouse schemas, model bindings, workspace folders, and post-deployment jobs. Identical shared deployment entries are deduplicated; conflicting definitions fail composition.
5. Copy source definitions and initialization assets into the deployment payload. Module `current_*_version.json` files stay release metadata and are not copied as initialization data.
6. Prepare the selected Core API mode when Core is included.

**Direct notebook deployment** downloads and composes the release for `modules_to_deploy`. **GitHub Actions deployment** composes first, packages `src.zip`, `config.zip`, and `data.zip`, then uploads them for the same deployment notebook. An air-gapped payload is also composed in advance; its scope is not reselected by the notebook.

The composer validates and packages definitions. Actual item creation, rebinding, schema setup, and configured initialization jobs happen during deployment. A successful deployment does not mean historical source data has already been collected.

## 4. Shared storage, separate responsibilities

Regular modules use a shared, schema-enabled **FOS_Lakehouse**, rather than deploying one Lakehouse per module:

| Schema | Responsibility |
|---|---|
| `adm` | Core entities and persistent Admin Monitoring data other than metrics |
| `capacity_metrics` | Historical Capacity Metrics tables from Admin Monitoring |
| `staging` | Transient monitoring processing tables |
| `config` | Deployment metadata, including table definitions |
| `cost` | Cost Analysis data |
| `allocation` | Cost Allocation configuration and computed results |

Core declares `shared_resources.provides` for `FOS_Lakehouse.Lakehouse`; Admin Monitoring, Cost Analysis, and Cost Allocation declare usage. Cost Analysis has no Core dependency and includes the shared Lakehouse deployment entry, allowing standalone deployment. When combined, matching entries resolve to the same Lakehouse rather than creating copies.

Workspace folders provide a second boundary: **Core**, **Admin Monitoring**, **Cost Analysis**, and **Cost Allocation**, each with functional subfolders. Folder organization does not imply separate storage or independent copies of shared entities.

At runtime:

- Pipelines orchestrate source extraction and notebook execution; notebooks transform and persist Delta tables.
- `Load_FOS_Data_E2E` calls `Load_Core_E2E` once. When Core completes, `Load_Admin_Monitoring_E2E` and `Load_Capacity_Metrics_E2E` run in parallel. The optional Optimization call waits for both and is inactive by default. Cost Analysis, Cost Allocation, and the RTI updater remain separate.
- Cost Allocation reads monitoring and cost schemas, but writes only to `allocation`. Its inputs must be loaded before allocation runs.
- Module semantic models bind to the corresponding Lakehouse tables using Direct Lake; reports remain module-owned.
- Capacity Utilization owns both the historical `capacity_metrics` ingestion in the Lakehouse and the separate RTI Eventstream and Eventhouse/KQL path.

Deployment dependencies are **not a cross-module runtime scheduler**. Configure collection credentials, source-specific parameters, load order, and schedules after deploying the selected modules.

### Core API scope

Core defaults to `core_api_mode = "admin"` for tenant-wide collection. The composer also supports `"workspace"` for workspace-scoped collection. Admin Monitoring requires `"admin"` and composition rejects a workspace-mode deployment that includes it. Choosing a smaller module set does not automatically change the authentication scope.

The Core initialization records the collection mode in the Lakehouse. Changing that mode on an existing initialized Lakehouse is rejected; plan a separate target and data migration instead of treating the mode as a runtime toggle.

Existing non-schema Lakehouses cannot be converted in place by this deployment. Migrate to a schema-enabled Lakehouse before updating an older installation; see the [module development guide](../how-to/How_to_add_FOS_Module.md#lakehouse-schemas).

## 5. Extending FOS safely

1. Choose a stable module ID and unique Fabric item names.
2. Declare dependencies explicitly; declare shared resource usage separately.
3. Keep source definitions and initialization assets in the module's own paths. Read shared data where needed; keep new outputs in the module's designated schema.
4. Configure workspace folders, connections, schemas, semantic model bindings, and initialization jobs through the existing deployment contract.
5. Register the module in the release configuration. Use `enabled: false` when it should be opt-in.
6. Validate composition for the intended selection before publishing. See [Add a FOS module](../how-to/How_to_add_FOS_Module.md#validation) for commands.

For custom analytics that should not be overwritten by FOS updates, use a separate workspace with OneLake shortcuts and your own models/reports, as described in [Extensibility](../media/documentation/FOS_Architecture.md#extensibility).

## Further reading

- [Quickstart](FOS_Quickstart.md)
- [Operations handbook](FOS_Operations.md)
- [Configuration reference](FOS_Configuration.md)
- [Update and migration checklist](FOS_Update_and_Migration.md)
- [Deploy FOS](../how-to/How_to_deploy_FOS.md)
- [Add a FOS module](../how-to/How_to_add_FOS_Module.md)
- [Fabric runtime architecture](../media/documentation/FOS_Architecture.md)
- [Cost Analysis](modules/cost-analysis/README.md)
- [Cost Allocation architecture](modules/cost-allocation/Architecture.md)
