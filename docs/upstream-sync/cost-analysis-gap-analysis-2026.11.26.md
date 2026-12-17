# Fabric Cost Analysis: gap analysis FOS vs upstream (2026.10.29 -> 2026.11.26)

| | |
| --- | --- |
| Module | `cost-analysis` |
| Upstream | `microsoft/fabric-toolbox`, `monitoring/fabric-cost-analysis` |
| FOS was derived from | commit `16439c19` (release **2026.10.29**), found with `sync_upstream.py baseline`: 296 of 300 adapted files were identical to the FOS files |
| Synchronized to | commit `dd6455f3` (release **2026.11.26**, 9 upstream commits later) |
| Method | `python cicd/upstream/sync_upstream.py plan` / `apply` (see [How to sync an upstream module](../../how-to/How_to_sync_upstream_module.md)) |

Identical file names do not imply identical behaviour, so nothing was compared by name. Every upstream file went through the
FOS adaptation rules first (names, ids, schema, Lakehouse), then it was compared with the FOS file and with the common
ancestor. The result is below.

## Result at a glance

| Outcome | Files | Meaning |
| --- | ---: | --- |
| Identical after adaptation | 242 | nothing to do |
| Same content, different layout | 10 | Fabric run metadata / JSON key order only; left untouched |
| Updated | 43 | the FOS file was untouched since 2026.10.29, upstream version taken |
| Added | 31 | new upstream files (Meter Analysis page, `meter_view`, documents, images) |
| Removed | 1 | a text box of the Support page removed upstream |
| Merged | 1 | changed on both sides without overlap |
| Conflict | 1 | module changelog: the FOS copy had never received the 2026.9.11 and 2026.10.29 notes; upstream version taken |
| FOS customizations kept | 2 | declared in `upstream.yaml` |
| FOS-only file kept | 1 | `semanticModelDiagramLayout.json` of the report |

## Gap analysis by asset

"Current in FOS" is the state before this synchronization.

### Notebooks

| Asset | Current in FOS | Latest upstream | Functional / technical change | Dependencies and breaking changes | Action |
| --- | --- | --- | --- | --- | --- |
| `02_Load_Quota_Fabric` | 6 cells; one `quota_fabric` row per subscription and region with `Usage` / `Limit` only | 9 cells; one row per subscription, region **and quota** (`QuotaId`, `QuotaName`, `Unit`, `CollectionTimestamp`) | one snapshot per day (`replaceWhere` on the day and the collected subscriptions); failed ARM requests (permission, region unavailable) are reported and skipped instead of silently ignored; `mergeSchema` upgrades old tables | needs the new `Load Quota` request template and the upgraded table (below); quotas collected by older versions have no quota name | **Update** |
| `Init_Cost_Analysis_Lakehouse_Tables` | creates `quota_fabric` only when it is missing | creates it with the full quota schema and **adds the missing columns** to an existing table (`ALTER TABLE ... ADD COLUMNS`, data kept); 3 new rows in `capacity_regions` (Taiwan North, Belgium Central, Denmark East) | schema evolution for existing deployments | runs as FOS post-deployment job before the semantic model refresh, so the existing `cost.quota_fabric` data is kept | **Update** |
| `02_Create_DataAgent` | instructions without On-Demand cost or quotas | instructions describe On-Demand cost (`#OtherPAYG`, `OnDemand Cost`), quota units and the quota measures | the Data Agent answers with the new measures | the agent is only re-instructed when the notebook is run again (FOS does not deploy the `DataAgent` item itself) | **Update** |
| `01_Load_Meters` | unchanged | unchanged | merges `Meters.csv` by `Name_Lower` with `whenMatchedUpdateAll` + `whenNotMatchedInsertAll`, so new meters and the new On-Demand categories reach existing deployments | `Meters.csv` is read from the **FOS release repository** | keep (data file updated) |
| `01_Load_Focus`, `01_Load_Focus_Fabric`, `01_Load_Dimensions`, `01_Load_Calendar`, `01_Load_Cost_AnalysisVersion`, `Update_Cost_Analysis_delivery` | - | no functional change since 2026.10.29 | layout only | - | **Retain** |
| `02_Load_DimReservation`, `02_Load_Reservation`, `02_Load_Reservation_Fabric` | incremental window `fromMonth = -2`, `toMonth = -1` | upstream commit `686ac91f` changed the default to `-16` / `-14` (the window used to test the fix of issues 674/691/692/699) | with the upstream value an unattended run only loads reservations of 16 to 14 months ago | - | **Retain FOS** (adapter rule, see below) |
| `03_Optimization` | prints the table being optimized, schema-qualified `FOS_Lakehouse.cost.*` | `OPTIMIZE FUAM_Lakehouse.` (name of another solution), no prints | FOS rewrites the Lakehouse to `FOS_Lakehouse.cost.` and keeps its prints | - | **Retain FOS** (declared customization) |

### Pipelines

| Asset | Current in FOS | Latest upstream | Change | Action |
| --- | --- | --- | --- | --- |
| `Load Quota` | request template for 50 regions | 54 regions (adds France South, Taiwan North, Belgium Central, Denmark East) | the dataset of `Get Subscriptions` keeps `"schema": "cost"` (FOS rule) | **Update** |
| `Load Reservations`, `Load Cost_Analysis E2E` | - | unchanged | notebook, workspace and connection ids remain FOS ids | **Retain** |

### Semantic model (`Cost_Analysis_Core_SM`, Direct Lake)

| Asset | Latest upstream change | Dependencies and breaking changes | Action |
| --- | --- | --- | --- |
| `cost_analysis` (upstream `fca`) | new measures `OnDemand Cost`, `Additional Cost excl. OnDemand`, `Additional Cost Details Check`; `#OneLake` now **excludes** the On-Demand OneLake meters; `#OtherPAYG` (Additional cost) now **includes** `OnDemand Cost` | **report numbers change**: OneLake cost goes down and Additional cost goes up by the On-Demand meters; the same total cost is now split differently | **Update** |
| `quota_fabric` | 4 new columns (`QuotaId`, `QuotaName`, `Unit`, `CollectionTimestamp`) and 11 new measures (15 in total: `Quota Used/Limit/Remaining/Consumed/Status`, snapshot date, thresholds, counters per status) based on the latest snapshot of the period | requires the upgraded Delta table (Init notebook); quotas collected by older versions have no quota name and are ignored by the new measures | **Update** |
| `meter_view` (new) | disconnected helper table (`DATATABLE`, no relationship) with the "All Meters / OnDemand Only" slicer values and the measures of the Meter Analysis page | a constant calculated table is allowed in a Direct Lake model; the table is referenced in `model.tmdl` | **Add** |
| `audit_latest_available_cost_analysis_version` | release string 2026.11.26 | - | **Update** |
| other tables, relationships | unchanged | `schemaName: cost` stays (upstream uses `dbo`) | **Retain** |

### Report (`Cost_Analysis_Core_Report`, PBIR)

| Asset | Latest upstream change | Action |
| --- | --- | --- |
| Page **Meter Analysis** (new: 1 page, 24 visuals, 1 image) | day-by-day consumption of the meters with Date / Subscription / Region / Category slicers and the "OnDemand Only" view | **Add** |
| Page **(optional) Quota** | redesigned: quotas by status (OK / Warning / Critical), highest utilization per region on the map, detail table sorted by utilization (2 new visuals) | **Update** |
| Home, Summary, Cost Detail, Capacity Usage, Reservation | OnDemand segment in *Cost details*, `OnDemand Cost` in the Additional Cost table, overlapping slicers removed (22 visuals and 4 bookmarks updated) | **Update** |
| Support | text under the banner removed (1 visual removed), banner centered, new image | **Update** |
| `definition.pbir`, `.platform` | FOS workspace/model names and ids; the FOS `logicalId` is preserved | **Retain** |
| `.pbi/localSettings.json` | user-local file | **Not imported** |

### Data, documentation, configuration

| Asset | Change | Action |
| --- | --- | --- |
| `data/Meters.csv` | 247 -> 262 meters: 15 new (for example the Database Agent PostgreSQL / SQL meters and Fabric Meter 102 / 103) and the **95 On-Demand meters now have a category prefixed `On-Demand`** (`On-Demand OneLake`, `On-Demand BCDR`, `On-Demand RTI`, ...) with a new description | **Update**; publish through the release repository |
| `data/current_cost_analysis_version.json` | 2026.10.29 -> 2026.11.26 | **Update** |
| `docs/modules/cost-analysis` | `Quota.md` rewritten, new `MeterAnalysis.md`, updated `README.md`, `Deploy.md` and changelog, 2 updated and 1 new screenshot | **Update** / **Add** |
| `config/modules/cost-analysis/module.yaml` | `version` 2026.11.26 and the new `source.commit` / `source.synced_version` for traceability | **Update** |
| `deployment_order.json`, `deployment_config.yaml` | no item was added or removed upstream | **Retain** |
| `script/00_Deploy_FCA*`, `media/FCA-Demo.pbix` (7 MB) | standalone deployment notebook and demo report; FOS deploys with `scripts/Deploy_FOS.ipynb` | **Not imported** |

## Upstream improvements vs FOS customizations

| Kind | Items | How they are kept apart |
| --- | --- | --- |
| **Upstream improvements adopted** | quota by quota name with a daily snapshot, 54 regions, On-Demand cost and meters, Meter Analysis page, redesigned Quota page, slicer fixes, documentation | taken as they are, after adaptation |
| **FOS adaptations (mechanical)** | `Cost_Analysis` naming, deterministic FOS ids, `FOS_Lakehouse` + `cost` schema, FOS release-repository URLs, FOS workspace in `definition.pbir` | adapter rules in `cicd/modules/cost-analysis/upstream.yaml`; they apply to every future upstream version |
| **FOS fixes of upstream defects** | Support buttons targeted a page id that does not exist (`7107a9b2e157c88a447e` -> Support page); reservation default window `-2/-1` instead of `-16/-14`; "Cost Analysis" label; `FUAM_Lakehouse` in the maintenance notebook | adapter rules that stop matching once upstream fixes the same thing. **Worth reporting upstream.** |
| **FOS customizations (kept per file)** | `03_Optimization` notebook prints; one visual position rounded to whole pixels | `customizations:` in `upstream.yaml`, enforced by `verify` and the tests |

## Validation of the synchronization

| Check | Result |
| --- | --- |
| The adapter reproduces the FOS tree at the base commit | 296 / 300 files identical; the 4 differences were the two declared customizations, a Power BI annotation dropped by a Fabric export and the stale changelog |
| Existing tests of `tests/` | pass (17) |
| New tests: sync tool (27) and module integrity (9) | pass |
| `compose_release.py` for both modules | passes (75 deployment entries, 70 source items) |
| All JSON / PBIR / notebook / pipeline files parse; no `FCA`, `fca`, `dbo` or `FUAM_Lakehouse` is left; Delta paths are qualified with `cost`; `USE cost` once per notebook; pipelines only reference FOS ids | pass |
| Every report field binding (`Column` / `Measure`) exists in the semantic model; page links point to existing pages or bookmarks | pass (more than 100 bindings checked) |
| The lock file matches the FOS files except for the declared customizations | pass |
| **Not done**: deployment to a live Fabric workspace, refresh of the Direct Lake model, execution of the notebooks | requires explicit authorization; use the *Create or Update Feature Branch* workflow with scope `cost-analysis` |

## Observations outside the scope of this change

* `Load Cost_Analysis E2E.DataPipeline` is not listed in a folder of `deployment_config.yaml` (neither upstream nor in FOS), so it is
  deployed at the root of the workspace. Left as it is; add it to the `Data Load` folder if desired.
* The `Load Quota` pipeline contains a fixed GUID that is only the placeholder replaced by the subscription id at run time.
