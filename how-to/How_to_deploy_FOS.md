# FOS Deployment

The deployment of FOS can be done with very little effort, since we tried to automize as much as possible. FOS will be deployed on your tenant in a workspace.


![FOS deployment process overview](/monitoring/fabric-unified-admin-monitoring/media/deployment/deploy_fos_process_cover.png)


## Important to know

- **Capacity Utilization**
    - Please note that FOS items only consume your capacity in CUs.
    - FOS is designed to minimize your capacity consumption. However, FOS's CU consumption depends heavily on how often you run the pipeline and how many users use the FOS report.

- **Testing**
    - Please first test the solution on a non-production Fabric SKU without impacting other workloads on your tenant.

- **Lifecycle** 
     - The Deployment Notebook supports initial deployments and updates of FOS items. Once FOS has updates in the repository, you can simply run the same Deployment Notebook in your workspace. The items will then be updated (overwritten) based on their names.

- **Support**
    - FOS is **not** an official Microsoft service. It is community-driven solution accelerator


## Prerequisites

### Core without tenant administrator rights

For workspace-scoped inventory, select `modules_to_deploy = "core"` and
`core_api_mode = "workspace"` in the deployment notebook. This mode does **not**
require a Fabric Administrator account, read-only admin API enablement, a Key Vault,
or the Capacity Metrics app. The remaining prerequisites below describe the
default Admin Monitoring deployment.

Workspace mode requires:

- A Fabric-capacity-backed target workspace with permission to deploy/run the Core
  pipelines and notebooks and write to `FOS_Lakehouse`.
- The reusable **fos fabric-service-api general** Web v2 connection, using
  `https://api.fabric.microsoft.com/v1` as its base URL and
  `https://api.fabric.microsoft.com` as its token audience.
- Credentials on that connection with access to the source workspaces. Workspace
  Viewer is sufficient for the Core List Items API. For a service principal, the
  tenant must allow it to use Fabric APIs; read-only **admin** API enablement is
  not required. Delegated user authentication needs `Workspace.Read.All` (or
  `Workspace.ReadWrite.All`) and the applicable consent.

The **connection identity**, not the notebook owner, determines inventory
visibility. The notebook execution identity still needs write access to the target
Lakehouse. A Fabric Administrator using the Core API does not automatically see
all tenant workspaces.

### Default Admin Monitoring prerequisites

- A Power BI or Fabric capacity (PPU, Pro 'shared' workspaces are not supported)
- Ability to **create** a **Service Principal** on your tenant
- Ability to **create** a **Workspace** on your tenant
- A user account with permanent **Fabric Administrator** EntraID rights
    - Alternatively, use SPN via Azure Key Vault 
    - For more details, please read the article [FOS's Authorization & Authentication](/monitoring/fabric-unified-admin-monitoring/media/documentation/FOS_Authorization.md)

- Enabled admin settings for user account, who deployes FOS:
    - _Users can create Fabric items_ for FOS workspace admin(s) - [learn.microsoft.com](https://learn.microsoft.com/en-us/fabric/admin/fabric-switch)
    - _Allow XMLA endpoints and Analyze in Excel with on-premises semantic models_ – [learn.microsoft.com](https://learn.microsoft.com/en-us/fabric/admin/service-admin-portal-integration#allow-xmla-endpoints-and-analyze-in-excel-with-on-premises-datasets)
- Fabric Capacity Metrics app (workspace) **with attached P or F-capacity** with **enabled XMLA endpoint** (at least 'Read')
     - Compatible versions of the Capacity Metrics App: v65, v53, v47, v44 or earlier
    - Before updating, please check [this site] to verify which versions of the Capacity Metrics app are compatible with FOS.
    - Since the user who last changed a pipeline will execute the notebook, this user needs to have contributor permissions on the capacity metrics app workspace. Usually this is the user who deployed FOS.

- **Optional:** Ability to access an Azure Key Vault on your tenant




# Steps

## 1. Download Notebook

- Download the [Deploy_FOS.ipynb](/monitoring/fabric-unified-admin-monitoring/scripts/Deploy_FOS.ipynb) notebook from script folder locally to you computer.

## 2. Prepare your environment

### 2.1 Create and authorize Service Principal

- Create a new service principal with client secret within Azure Entra ID, without any API permissions. 

> **Important:** Enabling some of the Power BI API permissions might cause errors when executing pipelines later on.


- Add the service principal to a group enabled for the following two admin settings:
  - _Service Principals can use Fabric APIs_ - [learn.microsoft.com](https://learn.microsoft.com/en-us/fabric/admin/enable-service-principal-admin-apis)
  - _Service Principals can access read-only admin APIs_ - [learn.microsoft.com](https://learn.microsoft.com/en-us/fabric/admin/enable-service-principal-admin-apis)


Please see [FOS's Authorization & Authentication](/monitoring/fabric-unified-admin-monitoring/media/documentation/FOS_Authorization.md) article for more details


### 2.2 Create a Workspace

- Create a new workspace "FOS" (name can be changed), which is backed by a P or F-capacity
- (**Optional**) Download the [Workspace logo](/monitoring/fabric-unified-admin-monitoring/media/deployment/icon_FOS_workspace.png) and add the logo to FOS workspace

## 3. Import and Run Notebook

- Import the recently downloaded **Deploy_FOS.ipynb** Notebook into your FOS workspace

    ![](/monitoring/fabric-unified-admin-monitoring/media/deployment/FOS_basic_deployment_process_3_1.png)

- In the parameter cell, set `modules_to_deploy` before running the notebook:

|Value|Deployment scope|
|---|---|
|`None` or `"all"`|Core, Admin Monitoring, Cost Analysis, and Capacity Utilization (excludes Cost Allocation)|
|`"core"`|Workspaces, Capacities, and Active Items only|
|`"admin-monitoring"`|Admin Monitoring and its Core dependency|
|`"cost-analysis"`|Fabric Cost Analysis only|
|`"admin-monitoring,cost-analysis"`|Both modules|
|`["admin-monitoring", "cost-analysis"]`|Both modules using list syntax|
|`"cost-allocation"`|[Optional Cost Allocation](/monitoring/fabric-unified-admin-monitoring/docs/modules/cost-allocation/README.md); Admin Monitoring and Cost Analysis, which it reads, are added|
|`"admin-monitoring,cost-analysis,cost-allocation"`|The three modules|
|`"capacity-utilization"`|Capacity Utilization and its Core dependency|

`modules_to_deploy` applies to direct GitHub downloads. Air-gapped archives are already composed for their selected scope before the notebook runs.

Capacity Utilization requires the deployment identity to be a capacity admin on the target capacity. If you don't have that access, select `"admin-monitoring,cost-analysis"` to deploy the other default modules.

#### Core API mode

`core_api_mode` defaults to `"admin"`, preserving the existing tenant-wide Admin
API pipelines. To deploy only the workspace-scoped Core inventory:

```python
modules_to_deploy = "core"
core_api_mode = "workspace"
```

In workspace mode:

- Core deploys only the general Fabric connection instead of both general API connections.
  Add its credentials under **Manage connections and gateways** after deployment.
- Run `Load_PBI_Workspaces_E2E`, `Load_Items_E2E`, and `Load_Capacities_E2E`, or
  schedule them as needed. `Load_Items_E2E` refreshes workspace metadata first,
  enumerates all workspace pages, and fetches every item page per workspace.
- `Load_Capacities_E2E` collects the Capacity IDs referenced by accessible
  workspaces by default. Names, SKUs and other unavailable fields remain `null`.
  Set its pipeline parameter `include_capacity_details = true` only if the
  connection identity has Capacity Admin/Contributor permissions.
  With this option enabled, a failed capacity request fails the pipeline; there
  is no silent fallback.
- Core keeps the existing `adm.workspaces`, `adm.active_items`, `adm.capacities`
  and `adm.workspace_tags` tables. Unsupported admin-only attributes are `null`.
  Missing records are **not** marked deleted, since absence can mean lost access.
  Use `fos_modified_at` to distinguish previously seen records from current ones.
  Previously collected optional capacity details are retained when detail
  collection is disabled. Access to stored snapshots and tables is controlled by
  the target workspace/Lakehouse, not dynamically by source-workspace permissions.
- Raw snapshots are retained in `Files/raw/core_workspace/<entity>/<pipeline-run-id>/`.
  Successful collection runs are recorded in `config.core_collection_runs`.
  Apply a retention policy to raw snapshots appropriate for your environment.
- A failed workspace/item page does not publish a partial item inventory.
  Successfully refreshed workspace metadata is independent of the item load.

Admin Monitoring (including modules that depend on it, such as Cost Allocation)
requires `"admin"` mode; incompatible selections are rejected during composition.
Core records its mode in `config.core_collection_mode` and rejects changes in an
existing Lakehouse. Use a separate target workspace/Lakehouse for the other mode.
Legacy Lakehouses with existing Core data cannot be adopted in workspace mode.

For **Deploy FOS from Repo**, select the `core_api_mode` workflow input. For local
or air-gapped packaging:

```powershell
python cicd\release\compose_release.py --module core --core-api-mode workspace --output "$env:TEMP\fos-core-workspace"
```

Alternatively, set `FOS_CORE_API_MODE=workspace` when invoking
`cicd\release\deploy_fos.py`; it composes and passes the same mode to the deployment
notebook. When running a precomposed archive manually, set the notebook's
`core_api_mode` to the archive's mode. Module selection and API mode must be
chosen before packaging; changing only a connection base URL is not sufficient.

- Click "Run All" in the Notebook

    ![](/monitoring/fabric-unified-admin-monitoring/media/deployment/FOS_basic_deployment_process_3_2.png)


> **Info:** In the default admin mode, the notebook will **automatically create** two general cloud connections (without credentials). Workspace-scoped Core reuses the same general Fabric connection definition.

| | Connection 1  | Connection 2 |
|-------------| ------------- | ------------- |
|Connection Name| fos pbi-service-api general  | fos fabric-service-api general  |
|Connection Type| Web v2  | Web v2  |
|Base Url| https://api.powerbi.com/v1.0/myorg  | https://api.fabric.microsoft.com/v1  |
|Token Audience Url| https://analysis.windows.net/powerbi/api| https://api.fabric.microsoft.com|
|Authentification|Service Principal| Service Principal|

Admin activities specify `admin/...` in their relative URLs, for example
`admin/capacities`; workspace-scoped activities specify `workspaces` or
`workspaces/<id>/items` without that prefix. The connection's credentials and
granted API permissions determine access, not its name or base URL. Using a
general connection does not remove any endpoint's tenant-admin or capacity-admin
requirements.

For existing deployments, deploy the updated pipelines and general connections
together, configure credentials, and retain the old admin connections until all
consumers have migrated. Do not bind the new relative URLs to old `/admin` base
URLs: that would request `/admin/admin/...`. Before running **Update FOS Resources**,
also migrate the configured source workspaces to the general connection names and
relative URLs; source export configuration now expects those bindings. This
repository change alone does not modify live connections or pipelines.

> **Error handling:** In case of an error, you'll be able to run the notebook again. It has an update mechanism, which will act as an item update.

## 4. Add credentials to connections

- Navigate under Settings to 'Manage connections and gateways' in Fabric
- Set the credentials of the connections with the recently created service principal information:

     ![](/monitoring/fabric-unified-admin-monitoring/media/deployment/FOS_basic_deployment_process_4_1.png)

> **Info:** These connections are used in FOS pipelines to retrieve data from REST APIs. If the credentials are incorrect or the secret has expired, the pipeline will fail.


## 5. Configure Capacity Metrics App

We recommend to create a new Capacity Metrics App (with automatically deployed workspace) in your tenant
- Create a new Capacity Metrics App
- Configure the App like always
- Navigate to the Capacity Metrics App's Workspace
- Attach this workspace to a P or F capacity
- Change the name to 'FOS Capacity Metrics'
- Copy the Name of the workspace: e.g. 'FOS Capacity Metrics' and the name of the semantic model e.g. 'Fabric Capacity Metrics'.

> **Info:** The Capacity metric's workspace name will used set later as a value of the **metric_workspace** parameter in the 'Load_FOS_Data_E2E' pipeline and Capacity metric's semantic model name will used set later as a value of the **metric_dataset** parameter in the 'Load_FOS_Data_E2E' pipeline.


> **Important:**  By default the Metrics App workspace is created on a Pro license. If you don't change this to F/P-SKU you will get an error

> **Important:**  It is recommended to have a seperate instance of the capacity metrics app running just for FOS. This way you can test the compatibility and still update your regular version

## 6. Run orchestration Pipeline

> **Info:** The **Load_FOS_Data_E2E** is the main end-to-end orchestration pipeline of FOS. It contains/triggers all other sub-pipelines (FOS modules), which are implemented in the solution. 

> The sub-pipelines download all the required data via APIs and the referenced Notebooks will transform/write the data to the final FOS_Lakehouse delta tables.

- Navigate to your FOS Workspace
- Search for the item 'Load_FOS_Data_E2E'
- Open the **Load_FOS_Data_E2E** pipeline


The Pipeline has different parameters, which are controlling the data load flow:

|       Parameter Name         | Description                        |Allowed values                        |
|----------------|-------------------------------|-----------------------------|
|has_tenant_domains|If **true**, the tenant inventory is enriched with domain information. Use it only, if domains are in use at your tenant. **Default is false**        | true or false            |
|extract_powerbi_artifacts_only|If **true**, the tenant inventory contains **only** semantic models, dataflows, datamarts, reports, dashboard and apps. If **false** the pipeline extracts Power BI **and** Fabric items. Currently, first-party workloads are supported only. **Default is false** | true or false |
|metric_days_in_scope|Defines how many days should be extracted from the capacity metrics app. A maximum of 14 days can be extracted. For an initial load you can set it to the maximum and in subsequent runs reduce it to 2 days|Integer range between **1** and **14**|
|metric_workspace|This is the name _or_ id of the workspace where the capacity metrics app was deployed|string|
|metric_dataset|This is the name _or_ id of the semantic model of the capacity metrics app |string|
|activity_days_in_scope|It defines how many days in the past the activity must be retrieved from the API. Recommended to **use 28 for the initial load** and change the value to **2 for daily load**.| Integer range between **2** and **28** |
|display_data|If **true**, the notebooks will display more information about each relevant step at runtime. This is useful for debugging. **Default is false**| true or false |
|optional_keyvault_name|**Optional**: If you have configured a key vault, enter the name of the key vault. Otherwise, simply leave this field blank. In this case, the Load_Inventory module will use the Notebook owner's identity.| empty or string|
|optional_keyvault_sp_ tenantId_secret_name|**Optional**: If you have configured a key vault and its secrets, enter the name of the tenantId secret name. Otherwise, simply leave this field blank. In this case, the Load_Inventory module will use the Notebook owner's identity.|empty or string|
|optional_keyvault_sp_ clientId_secret_name|**Optional**: If you have configured a key vault and its secrets, enter the name of the clientId secret name. Otherwise, simply leave this field blank. In this case, the Load_Inventory module will use the Notebook owner's identity.|empty or string|
|optional_keyvault_sp_ secret_secret_name|**Optional**: If you have configured a key vault and its secrets, enter the name of the service principal's secret secret name. Otherwise, simply leave this field blank. In this case, the Load_Inventory module will use the Notebook owner's identity.|empty or string|
|activity_anonymize_tables|If **true**, the Load_Activities module enables anonymization of activities Lakehouse table for the recently loaded activity logs. <br><br> **_Important:_** The anonymization logic will has the "UserId" and "UserKey" columns. <br><br> **_Tip:_** Use it in combination of the parameter **activity_anonymize_after_days = 0** to anonymize the currently loaded activity log values. |true or false|
|activity_anonymize_after_days|Default is **0**. If value is higher than 0 (zero) and the parameter **activity_anonymize_tables** is **true** the Load_Activities module will anonymize (hash with md5) the **activities** Lakehouse table columns ("UserId" and "UserKey") before the given day. <br><br> _**Example A:**_ Let's assume you stored 190 days of activity logs in FOS_Lakehouse. You set the parameter activity_anonymize_after_days to **90**. In this case the last 90 days of activities data will **not** be anonymized, the rest days from d-91 and d-190 will be anonymized.   |Integer range between **0** and **365**|
|activity_anonymize_files|If **true**, the Load_Activities module will delete all the raw historical activity JSON files in FOS_Lakehouse/Files/history/actities folder. <br> <br> If **false**, the logic will keep the raw activity JSON files and populates it after every pipeline execution.|true or false|
|om_top_n_semantic_models_per_capacity|This Parameter determines for how many semantic models per capacity the Optimization module is automatically executed|Integer. It is recommended to start with a small number to check runtime and later increase|


- Run the Pipeline once. This will initially load the data into FOS_Lakehouse

    ![](/monitoring/fabric-unified-admin-monitoring/media/deployment/FOS_basic_deployment_process_5_1.png)

> **Error handling:**

> Make sure that you are signed-in with a User, which has 'Fabric Administrator' rights on the tenant - alternatively add the secret names from your Azure Key Vault to the optional_keyvault_* parameter values

> Make sure that the User and the SP are members of the admin settings enablement, like documented above

> Review the credentials of the connections

> or check the 'Remark' section.



## 7. Prepare the FOS Reports

### 7.1 Refresh Core_SM semantic model
- Navigate to your FOS Workspace
- Search for the item '**FOS_Core_SM**'
- Click on 'Refresh' semantic model

### 7.1 Refresh Item_SM semantic model
- Navigate to your FOS Workspace
- Search for the item '**FOS_Item_SM**'
- Click on 'Refresh' semantic model


### 7.3 Open PBI report
- Navigate to your FOS Workspace
- Search for the item 'FOS_Core_Report'
- Open the **FOS_Core_Report** Power BI report
- Feel free to explore the report pages
   ![](/monitoring/fabric-unified-admin-monitoring/media/deployment/FOS_basic_deployment_process_7_3.png)

|Step|Description|
|---|---|
|A|On-demand report pages, each page is designed for a specific purpose.|
|B|Every report page has a its predefined filter columns for the current context.|
|C|Navigation action buttons **More** (navigates to given report page) and **Info** (navigates to github documentation).|
|D|Analytical pathways in FOS provide for Fabric Administrators specific guided self-service assessment experiences. Click on **Start** to begin the walkthrough.|
|E|Meta data to your current FOS deployment. One a new FOS release is available, the button will be purple with the text "Update is available". Otherwise it is green with the text "FOS is up-to-date."|
|F|Explore other monitoring experiences like "FOS's specific reports" or the "Fabric Cost Analysis" solution accelerator.|

> **Error handling:** In case of errors like 'Visual can't be rendered', please check the 'Remark' section.

## 8. Schedule Pipeline for daily load

- Navigate to your FOS Workspace
- Search for the item 'Load_FOS_Data_E2E'
- Open the **Load_FOS_Data_E2E** pipeline
- (Recommended) Change the **metric_days_in_scope** parameter value to **2**
- (Recommended) Change the **activity_days_in_scope** parameter value to **2**
- Click on **Run** -> **Schedule**
- Configure the schedule
   ![](/monitoring/fabric-unified-admin-monitoring/media/deployment/FOS_basic_deployment_process_8_1.png)

With that you have configured the main orchestration pipeline, which will be executed every day. The new parameter values act like an 'incremental' load. The capacity metrics and activity logs will be fetched only for the last two days and populated in the Lakehouse table.

---------------

## Congratulations! 
You have deployed and configured FOS.

---------------

# Remarks

#### Limitations
- There is a maximum of 500 requests a 100 workspaces possible through the scanner API (learn.microsoft.com). If you have more than 50.000 workspaces in your organisation, which are attached to capacities, the pipeline must wait one hour for the next Scanner API call. This might lead to a longer Pipeline run.

- There can be errors in case specific item types have not been created on the tenant, yet. We tried to reduce these kind of errors, by catching this kind of errors, but on relatively empty tenants this could still effect the execution.

- The pipeline 'Load_Inventory_E2E' is using the notebook owner's identity to query the Scanner API. In case the user doesn't have 'Fabric Administrator' permissions, the notebook will fail. Use Azure Key Vault to run the Scanner API calls in Service Principal context.

- In some cases the reports throw an error because of missing fields (in the semantic model), which have not been provided by the API. In this case please execute the following steps:

    - Try to refresh the underlying semantic model
    - Open the semantic model
    - Click on "Edit tables"
    - Press "Confirm" to refresh semantic model meta data
    - Test semantic model refresh & report


- In the pipeline 'FOS_Load_Data_E2E', the parameter activity_days_in_scope supports currently the minimum value 2.

#### Known errors
- There are some known issues on "empty" or demo tenants, where some objects do not exist, which causes errors:
    - If there is no workspace description on the whole tenant. In this case just add one workspace description. This will fix the error
    - In case there are no regular scheduled refreshes on the tenant, the execution for capacity refreshables can fail. This should be resolved by creating a scheduled refresh and running it multiple times
    - In case the are no delegated tenant settings set in one of the capacities, the extraction step will fail. You can remove this step if it is not needed in your tenant
    - Try to run the "Init_FOS_Lakehouse_Tables" notebook to automatically create missing columns

- Deployment in case of Private Link (possible with additional manual steps)
    - Use the existing air-gapped deployment path when the notebook cannot download repository content. Compose the selected modules before packaging `config`, `data`, and `src`; do not zip uncomposed module folders.
    - Composition compiles reviewed YAML table definitions into `data/table_definitions.json` and includes `data/fos_table_definitions.py`. Keep both in the same deployment payload.
    - The deployment notebook stages these files before initialization. Do not manually supply the obsolete Parquet catalog or skip catalog validation. See [Manage table definitions](How_to_manage_table_definitions.md).

----------------

## Other helpful resources
- [Video - Brief introduction to FOS](https://youtu.be/CmHMOsQcMGI)
- [Documentation - FOS's Authorization & Authentication](/monitoring/fabric-unified-admin-monitoring/media/documentation/FOS_Authorization.md)
- [Documentation - FOS Architecture](/monitoring/fabric-unified-admin-monitoring/media/documentation/FOS_Architecture.md)
- [Documentation - FOS Lakehouse table lineage](/monitoring/fabric-unified-admin-monitoring/media/documentation/FOS_Documentation_Lakehouse_table_lineage.pdf)
- [Documentation - FOS Technical Deep Dive](/monitoring/fabric-unified-admin-monitoring/media/documentation/FOS_Technical_Deep_Dive.md)

----------------
