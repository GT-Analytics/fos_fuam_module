# FOS Release notes
for Fabric Unified Admin Monitoring solution accelerator.

--------------------------
## 🚧 Unreleased

### 📈 Enhancements

- **Fabric Cost Analysis module synchronized with the latest standalone release (2026.11.26)**
    - Quotas are collected by quota (new columns `QuotaId`, `QuotaName`, `Unit`, `CollectionTimestamp`) for 54 regions, with a redesigned quota page
    - New *Meter Analysis* report page, On-Demand cost measures and an updated `Meters.csv`
    - ⚠️ *OneLake* cost no longer contains the On-Demand OneLake meters and *Additional cost* now includes the *OnDemand Cost*: the total cost is unchanged, its split is not
    - Publish the module to the release repository so that `Meters.csv` and the version file are available to existing deployments
    - New tooling to keep the module in sync with its upstream: [How to sync an upstream module](../how-to/How_to_sync_upstream_module.md), [gap analysis](../docs/upstream-sync/cost-analysis-gap-analysis-2026.11.26.md)
- **New optional module: Fabric Cost Allocation**
    - Allocates the Azure cost of Fabric capacities (Cost Analysis) to workspaces, items, teams and business units in proportion to their CU consumption (Admin Monitoring)
    - Not part of the default release: select `cost-allocation` when deploying (the two modules it reads are added automatically)
    - Allocated cost is a calculation, not an Azure bill; the part that cannot be allocated stays visible and is reconciled with the Azure cost
    - Documentation: [Fabric Cost Allocation](../docs/modules/cost-allocation/README.md)

### ✅ Fixes

- **Admin Monitoring**: `Init_FOS_Lakehouse_Tables` no longer fails when `semantic-link-labs` returns a `Schema Name` column (version 0.19.0 does). The "add missing columns" cell compared against the schema `admin` instead of `adm`, so it tried to alter tables in a schema that does not exist. A fresh deployment was affected (the job ended `Failed` after the tables had been created); an existing deployment gets the fix when the notebook is updated

--------------------------
## 📦 2026.6.1

Date: 2026-06-02

Link: [Click here to update FOS](/monitoring/fabric-unified-admin-monitoring/how-to/How_to_update_FOS.md)

### 📈 Enhancements

- **New Optimization Module for Semantic Models (Beta)**
    - Helps identify root causes of high CU utilization by analyzing the top *n* items per capacity (by previous-day CU consumption)
    - Collects **Best Practice Analyzer** results and **VertiPaq Analyzer** data (per table) for semantic models
    - Adds new notebook `01_Run_Optimization_Module_for_SM_Unit` and new pipeline `Load_Optimization_Module_E2E`
    - **Deactivated by default** in the `Load_FOS_Data_E2E` pipeline — activate manually to try it out
    - Documentation: [FOS Optimization Module – Semantic Models](/monitoring/fabric-unified-admin-monitoring/media/documentation/FOS_Optimization_SemanticModels.md)


Best Regards!

Kevin


--------------------------
## 📦 2026.5.1

Date: 2026-05-15

Link: [Click here to update FOS](/monitoring/fabric-unified-admin-monitoring/how-to/How_to_update_FOS.md)

### 📈 Enhancements

- **Extraction of Tags**
    - FOS now extracts the tag information
    - New tables "tags" and "workspace_tags" have been added
    - Reporting still needs to be updated

### ✅ Fixes

- **Missing subdomain**
     - Fixed an issue, which caused the domain extraction to fail in case the was no subdomain present
     - Now the script works without subdomain


- **Tags datatype**
    - Fixed an issue, which make the "02_Transfer_Workspace_Unit" notebook fail because of wrong data type in table

Thanks to everyone pointing out the error in Github issues and coming up with solutions!


Best Regards!

Kevin & Gellért


--------------------------


Date: 2026-02-04

Link: [Click here to update FOS](/monitoring/fabric-unified-admin-monitoring/how-to/How_to_update_FOS.md)


### 📈 Enhancements

- **New Capacity Metrics support:**
    - FOS now supports the v53 of the capacity metrics


### ✅ Fixes

- **Data consistency (CapacityId Upper case issue)**
     - Fixed an issue, which caused inconsistency in FOS_Lakehouse tables, where CapacityId is included
     - Download and run the newest Deploy_FOS Notebook, which will fix the data issues.

- **Historic audit log files:**
    - Fixed an issue, which disabled to store the raw audit log jsons in `FOS_Lakehouse/Files/history/` subfolder


Best Regards!

Kevin & Gellért


--------------------------
## 📦 2026.1.1

Date: 2025-12-23


### 📈 Enhancements

- **New data**:
    - Domain Information
    - Workspace Domain Mapping
    - Datasource Semantic Model Mapping
    - Widely Shared - Organization Links
    - Widely Shared - PublishedToWeb

- **Report updates**:
    - New navigation from Overview Page to different topics
    - New Analytical Pathways: 
        - Unused workspaces with single click communication to the workspace owners
        - Access Management Report
    - New report pages:
        - Data Sources (for Semantic Models)
        - Widely Share Objects
    - Update to Item_Analyzer Report
 
- **Report design**:
  - With this update, we harmonized the design language across Cost_Analysis, Workspace Monitoring Dashboards, and FOS. We hope this helps you monitor your tenant, Fabric costs, workspaces, and items with a consistent look and feel.
 
    
- **Others**: 
    - Anonymization of Activities (Can be parameterized in the main pipeline)
    - Automatic Deployment into folders
 
**Screenshots from new release:**
Enhanced Home screen of FOS_Core_Report:
![image](/monitoring/fabric-unified-admin-monitoring/media/changelog/changelog_2026.1.1_1.png)

New Domains page:
![image](/monitoring/fabric-unified-admin-monitoring/media/changelog/changelog_2026.1.1_4.png)

New Analytical Pathway "Unused workspaces":
![image](/monitoring/fabric-unified-admin-monitoring/media/changelog/changelog_2026.1.1_2.png)

New Analytical Pathway "Access Management Report":
![image](/monitoring/fabric-unified-admin-monitoring/media/changelog/changelog_2026.1.1_3.png)

New Item level access details:
![image](/monitoring/fabric-unified-admin-monitoring/media/changelog/changelog_2026.1.1_7.png)

New mapped Datasource page (focused on semantic model connections):
![image](/monitoring/fabric-unified-admin-monitoring/media/changelog/changelog_2026.1.1_5.png)

New "Widely shared object" page:
![image](/monitoring/fabric-unified-admin-monitoring/media/changelog/changelog_2026.1.1_6.png)


Best Regards!

Kevin & Gellért

--------------------------

## 📦 2025.9.1

Date: 2025-08-25


### 📈 Enhancements

- **Report updates**:
    - Updated report pages, design, logic of the
        - `FOS_Gateway_Monitoring_Report_From_Files`
        - `FOS_SQL_Endpoint_Analyzer_Report`
        - `FOS_Semantic_Model_Meta_Data_Analyzer_Report`
    - Small updates on report pages of the `FOS_Item_Analyzer_Report`

### 🛠 Fixes


- **Notebook updates**:
    - Fixed the notebook logic of the IsCurrentMonth column (FOS_Lakehouse.calendar.IsCurrentMonth) within the `Generate_Calendar_Table` notebook
    - Updated notebooks to support the latest version (v44) of Capacity Metrics


Best Regards!
Kevin & Gellért

--------------------------

## 📦 2025.7.2

Date: 2025-07-22

### Important:
We've updated the "Deploy_FOS" notebook logic in Release 2025.7.1. 
**Please download the latest version of the notebook, before you update FOS in your environment.**

### How to Update?
Follow the [documented steps](https://github.com/microsoft/fabric-toolbox/blob/main/monitoring/fabric-unified-admin-monitoring/how-to/How_to_update_FOS.md).


### 🛠 Fixes

- **Notebook update**: 
    - An issue has been updated in notebook `01_Transfer_CapacityMetricData_Timepoints_Unit` 
    - This fix addresses the following reported issue [#183](https://github.com/microsoft/fabric-toolbox/issues/183) by @alexisjensennz
    - In case you already executed the main pipeline to fetch data with version 2025.7.1, please make sure you change the parameter of metrics_days_in_scope to a higher value in order to make sure the wrong data gets overwritten

--------------------------

## 📦 2025.4.2

- Improved FOS_Item_Analyzer_Report and underlying semantic model
- Enhanced table schema for 'aggregated_activities_last_30days' table in   '03_Aggregate_Activities_Unit' notebook
    - With that change the aggregated activity table schema is mature enough to keep this schema for the future.
- Fixed [Issue 81](https://github.com/microsoft/fabric-toolbox/issues/81) by eliminating unneeded relationship cross-filter directions
- Fixed [Issue 85](https://github.com/microsoft/fabric-toolbox/issues/85) by improving 'Capacity Compute' report page
- Fixed [Issue 88](https://github.com/microsoft/fabric-toolbox/issues/88) by adding Workspace Type filter to all report pages in the FOS_Core_Report


--------------------------

## 📦 2025.4.1

Initial Release of FOS solution accelerator and Announcement at FabCon 2025 Las Vegas
