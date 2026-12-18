# FOS operations handbook

Practical draft for operators of the Fabric Observability Suite (FOS). Start with the [Quickstart](FOS_Quickstart.md), [deployment guide](../how-to/How_to_deploy_FOS.md) and [modular architecture](FOS_Modular_Architecture.md).

> **Scope:** This handbook describes the current repository definitions, not a managed service or an SLA. Policies marked **Recommendation** are operating practices for your team to adopt; they are not implemented monitoring, alerting, scheduling or recovery guarantees. No live tenant validation is implied.

## 1. Ownership and handover

**Recommendation:** Assign a primary and backup owner before enabling production schedules.

| Responsibility | Handover record |
|---|---|
| Platform operations | Workspace, capacity, deployed release/revision, selected modules, Lakehouse and SQL endpoint, deployment owner, support route |
| Collection and identity | Core API mode, pipeline execution identity, connection owners, required tenant settings, source permissions, credential expiry owner |
| Monitoring data | Capacity Metrics app workspace/model, monitored capacities, expected activity and inventory scope |
| Cost data | Azure export owner, billing scope, storage connection/shortcut owner, expected export delivery and correction process |
| Allocation policy | Finance approver, workspace/capacity mappings, pool policy, currency handling, sign-off for published results |
| Privacy and retention | Data owner, approved access groups, retention/deletion policy, audit and incident contacts |

Keep actual identifiers and configuration in a restricted operational inventory, not this public handbook. Record schedule time zones, parameter overrides, Variable Library value set, last accepted source dates, known gaps, and recovery decisions. Test the backup owner's access, including connection and model permissions; workspace membership alone does not establish every downstream permission.

Default deployment includes `core`, `admin-monitoring` and `cost-analysis`. Optional `cost-allocation` brings Admin Monitoring and Cost Analysis, and transitively Core. Record the effective selection, not just the requested module.

## 2. Daily schedule and success gates

**Recommendation:** Run the historical collection modules daily. Choose local start times and non-overlapping windows from observed durations and source availability. Module deployment dependencies are **not** an automatic cross-module runtime scheduler. Configure schedules and prerequisite checks explicitly; a time offset alone does not prove that an upstream load succeeded.

| Deployment/module | Recommended daily action | Gate before accepting the result or starting a consumer |
|---|---|---|
| Core only | Run `Load_Core_E2E` in the `Core` folder. In admin mode the workspace and capacity loads run in parallel before the active item load; in workspace mode the item loader refreshes workspaces itself after the capacity load. | Inspect child activities and notebook output; validate expected inventory scope and counts. Core has no `FOS_Core_Report`. |
| Admin Monitoring | Schedule `Load_FOS_Data_E2E` only. It runs Core once, then starts the standalone Admin Monitoring and historical Capacity Metrics pipelines in parallel. Do not schedule those child pipelines against the same tables. | Check Core and both child loads, especially activities and capacity metrics, and confirm source-date coverage. `Completed` dependencies can allow collection to continue after a child failure; a green top-level run is not proof of a complete load. |
| Cost Analysis | Run `Load Cost_Analysis E2E` after the Azure FOCUS export is available. Recommended daily window: `FromMonth=-1`, `ToMonth=0`. | Confirm export delivery, readable `Files/focuscost`, successful child notebooks and expected dates/scopes in `cost.focus_fabric`. It can run independently of monitoring, but must finish before allocation. |
| Cost Allocation | Run `Load_Cost_Allocation_E2E` after both historical capacity metrics and cost gates pass. | No overlapping allocation writers or upstream loads. Review run log, ERROR and WARN checks, mappings and reconciliation; then explicitly refresh `Cost_Allocation_SM` before publishing. |
| Capacity Utilization | When Admin Monitoring is deployed, its orchestrator already invokes the historical loader. Operate the RTI event path separately. | Verify intended Eventstream routing and incoming Eventhouse/dashboard data. The RTI importer does not run the updater. |

The RTI updater discovers all accessible capacities: review scope, permissions and intended changes before running it. Do **not** schedule it as a daily health check.

### Configuration checks before scheduling

See the [configuration reference](FOS_Configuration.md) for parameters, defaults and source setup. Use deployed definitions as the source of truth; older deployment examples may show parameters that have moved.

- [ ] Record approved pipeline windows and overrides, plus the active value set of `FOS_Admin_Monitoring_Config`; do not assume configuration lives entirely in `Load_FOS_Data_E2E`.
- [ ] Verify Capacity Metrics workspace/model access and the shared Lakehouse FOCUS shortcut `Files/focuscost`. Quota and reservation activities are inactive by default; require separate source/permission approval before enabling them.
- [ ] Verify Key Vault secret-name settings identify secrets rather than containing credentials.
- [ ] Keep allocation `fail_on_error=true` for normal operation, and account for its first run processing the whole available source history regardless of `reload_days`. Policy, mapping and older source changes can extend subsequent reloads.

See [Deploy and use Cost Allocation](modules/cost-allocation/Deploy_and_Use.md) and its [validation checks](modules/cost-allocation/Validation.md#checks-of-every-run) for module-specific acceptance criteria.

## 3. Daily health checks

**Recommendation:** Keep a short daily acceptance record with run IDs, source-date coverage, relevant counts, warnings, model refresh result and operator decision.

1. In Fabric monitoring, check scheduled starts, failures, cancellations, queued work and unexpected overlaps. Open the relevant child activities rather than recording only the parent status.
2. Confirm connections still authenticate under the actual execution identity. Confirm source access and scope have not silently narrowed.
3. Check source delivery: Capacity Metrics app/model availability, activity collection, inventory scope, and Azure export delivery. Missing source data is not repaired by a green downstream run.
4. Compare table coverage with the expected source dates, capacities, workspaces and billing scopes. Review gaps and unusually changed counts against the last accepted baseline.
5. Check semantic model refresh/framing and report results separately. An open report or successful refresh does not prove fresh source data.

### Read-only SQL examples

Run these against the SQL analytics endpoint of `FOS_Lakehouse`, with read access. Only query modules installed in your deployment. A missing table may mean missing initialization or a deployment/schema problem; do not create replacement tables through an operational check.

```sql
-- Core inventory presence; compare counts with the expected collection scope.
SELECT 'workspaces' AS Entity, COUNT_BIG(*) AS RowCount FROM adm.workspaces
UNION ALL
SELECT 'capacities', COUNT_BIG(*) FROM adm.capacities
UNION ALL
SELECT 'active_items', COUNT_BIG(*) FROM adm.active_items;

-- Historical consumption coverage. DateKey is an integer in yyyyMMdd form.
SELECT MIN(DateKey) AS FirstDateKey,
       MAX(DateKey) AS LastDateKey,
       COUNT_BIG(*) AS RowCount
FROM capacity_metrics.capacity_metrics_by_item_by_operation_by_day;

SELECT TOP (14) DateKey, COUNT_BIG(*) AS RowCount
FROM capacity_metrics.capacity_metrics_by_item_by_operation_by_day
GROUP BY DateKey
ORDER BY DateKey DESC;

-- Cost charge dates, not the timestamp of the most recent pipeline run.
SELECT MIN(ChargePeriodStart_DateKey) AS FirstChargeDateKey,
       MAX(ChargePeriodStart_DateKey) AS LastChargeDateKey,
       COUNT_BIG(*) AS RowCount
FROM cost.focus_fabric;

SELECT TOP (14) ChargePeriodStart_DateKey, COUNT_BIG(*) AS RowCount
FROM cost.focus_fabric
GROUP BY ChargePeriodStart_DateKey
ORDER BY ChargePeriodStart_DateKey DESC;
```

These are coverage indicators, not completeness proofs: one new row can advance a maximum date while other capacities or billing scopes remain missing. `NULL` dates and unexpected gaps need investigation. Core counts alone do not measure freshness; use child-run evidence and expected source scope. SQL endpoint synchronization may lag Lakehouse writes; compare notebook output and recheck before diagnosing data loss.

For Allocation:

```sql
SELECT TOP (10) RunId, RunTimestamp, FinishedTimestamp, Status,
       ReloadDays, ReloadFromDateKey, ReloadReason,
       ChecksFailed, ChecksWarned
FROM allocation.run_log
ORDER BY RunTimestamp DESC;

-- Include all checks from the newest recorded validation set.
-- Compare its timestamp with the run log: an interrupted run may have no checks.
SELECT RunTimestamp, CheckName, Severity, Status,
       Value, AffectedRows, Detail, WindowFromDateKey
FROM allocation.validation_results
WHERE RunTimestamp = (
    SELECT MAX(RunTimestamp) FROM allocation.validation_results
)
ORDER BY Severity, CheckName;

SELECT CapacityKey, CapacityName, MatchStatus, MatchMethod, Note
FROM allocation.dim_capacity
WHERE MatchStatus <> 'MATCHED';

-- Reconcile separately by currency; never add different currencies.
SELECT BillingCurrency,
       SUM(EffectiveCost) AS SourceEffectiveCost,
       SUM(AllocatedCost) AS AllocatedCost,
       SUM(UnallocatedCost) AS UnallocatedCost,
       SUM(EffectiveCost) - SUM(AllocatedCost) - SUM(UnallocatedCost)
           AS ReconciliationDifference
FROM allocation.fact_cost_pool_daily
GROUP BY BillingCurrency;
```

Do not publish Allocation results with failed ERROR checks. Investigate WARN checks even when the run succeeded: missing cost, missing consumption or unmatched capacities can leave results incomplete or unallocated. A zero reconciliation difference alone does not prove allocation coverage. Allocated cost is a calculation, **not an Azure bill**.

### Freshness acceptance

**Recommendation:** Agree source-specific acceptable lag and completeness with the data owner; do not infer an SLA from a daily schedule. Distinguish:

- **Execution freshness:** when a pipeline last completed.
- **Source freshness:** latest expected activity/consumption/charge dates actually delivered.
- **Coverage:** whether all intended scopes and dates were collected, including corrections.
- **Presentation freshness:** whether the model/report reflects accepted table data.

Current billing periods may still change. Record missing historical consumption explicitly; increasing a reload window cannot recover data the source no longer retains. Keep pipeline-window defaults distinct from the source system's retention.

## 4. Failed, partial or stale runs

**Recommendation:** Pause dependent publication and overlapping schedules while investigating; do not delete data or retry everything indiscriminately.

1. Capture the pipeline/child run IDs, parameters, execution identity, failing step, timestamps and affected dates. Redact logs before sharing them.
2. Classify the problem: authentication/authorization, missing export/source, throttling or capacity pressure, configuration, schema/binding mismatch, or validation failure.
3. Check whether upstream data was partially written and which downstream consumers ran. A successful activity after a failed sibling does not establish a complete dataset.
4. Correct the cause. Choose a retry/backfill scope supported by that module's actual notebooks and source availability; review overwrite/append behavior before rerunning a child directly. There is no blanket safe-retry guarantee for every FOS module.
5. Rerun serially, validate coverage and checks, refresh affected models and record any unrecoverable gaps before resuming publication.

| Symptom | First response |
|---|---|
| Monitoring parent is green, metrics or activities are stale | Inspect child runs and conditional/skipped branches, source permissions, Variable Library values and date windows. |
| Cost load is green but charge dates are old | Check Azure export delivery, shortcut target/access and selected months; repeated reads of old files do not create fresh data. |
| Allocation has `STARTED` without a finish | Establish that no writer is still running. Once stopped and upstream data is stable, rerun the pipeline serially. |
| Allocation fails validation | Read the newest checks and notebook output; fix sources, mapping or policy as appropriate. Keep `fail_on_error=true` for normal operation. |
| Tables are current but Allocation report is old | Explicitly refresh `Cost_Allocation_SM`; the allocation pipeline does not refresh it. |

Allocation tracks unfinished windows and source/configuration changes, and rebuilds affected history on a later run. This recovery is **not an atomic transaction across all allocation tables**: readers can observe partial results after a failure or during a load. Wait for successful validation and model refresh before accepting a repaired result. Do not rely on overlap recovery as permission to run concurrent writers.

## 5. Access and secret rotation

Follow the [authorization documentation](../media/documentation/FOS_Authorization.md) and current [deployment instructions](../how-to/How_to_deploy_FOS.md) for required permissions.

- Core defaults to tenant-wide `admin` mode. Admin Monitoring requires that mode; workspace-scoped Core collection is a separate choice, not a way to run Admin Monitoring without admin access.
- Core enforces its collection mode with `config.core_collection_mode`. Do not change mode in an existing Lakehouse or remove the marker to bypass the guard; plan a separate Lakehouse and controlled migration.
- **Recommendation:** Review workspace roles, SQL/OneLake access, reports/models, connection sharing, Key Vault access and export-storage permissions on ownership changes and at an agreed interval. Grant only the permissions each function requires.
- **Recommendation:** Track secret expiry and a named rotation owner outside the repository. Never put credentials in notebooks, pipeline parameters, screenshots, source control or support logs.

**Recommended rotation procedure:** Inventory every consumer of the credential, including Fabric connections and Key Vault-backed notebook authentication. Create a replacement using your identity policy, update the appropriate secret or connection credential, and verify secret-name settings/active value sets still resolve correctly. Run a controlled collection and inspect its child activity and source-data evidence. Confirm other consumers before revoking the old credential; compromised credentials follow your incident policy instead. Recheck scheduled execution after rotation. Updating Key Vault does not by itself prove every Fabric connection uses the new credential.

## 6. Safe updates and recovery preparation

Use the [update and migration runbook](FOS_Update_and_Migration.md) and [How to update FOS](../how-to/How_to_update_FOS.md) for the detailed procedure. **Recommendation:** Require these operator gates before and after a maintenance window:

- [ ] Record revisions, effective modules, Core mode, owners and approved configuration; test the target release outside production.
- [ ] Pause schedules, finish writers and verify recoverable copies of items, required history and allocation configuration. Item exports are not data backups; `Maintenance_for_FOS` performs optimization, not backup.
- [ ] Approve schema migration before deployment: existing non-schema Lakehouses require a schema-enabled target and deliberate data migration, not an in-place conversion.
- [ ] Verify post-update parameters, Variable Library value sets, credentials, shortcuts, schema/model bindings and ownership; updates overwrite FOS-provided definitions.
- [ ] Accept controlled upstream loads, then allocation, using the health checks above; verify model/report results before resuming publication and schedules.

There is **no promised automatic rollback**. Re-deploying older item definitions alone may not reverse schema or data changes. If acceptance fails, keep dependent publication paused, assess compatibility, and execute the tested restoration or forward-fix plan with the data owner. Retain recovery copies until acceptance is complete.

## 7. Privacy, retention and publication

Monitoring can contain activity, user, workspace and item information; billing and allocation add financial and organizational data. **Recommendation:** Have the data/privacy owner approve collection scope, access, anonymization settings, export destinations and report audiences before production use.

Review the `activity_anonymize_*` settings and verify their effect on the actual tables/files. Do not assume that enabling anonymization removes all identifiers, historical copies, report exports or downstream copies.

**Recommendation:** Document retention by dataset and storage layer, legal holds, deletion ownership, and how deletion propagates to shortcuts, backups, models and exports. Source retention is not a local deletion policy. Do not assume FOS maintenance provides compliant retention, deletion or backup; implement and verify your organization's approved controls.

Before sharing support evidence, remove credentials and unnecessary personal/financial identifiers. Before publishing cost allocation, obtain finance approval of policy and mappings, preserve billing-currency separation and clearly label figures as allocated.

## Further reading

- [Quickstart](FOS_Quickstart.md)
- [Modular architecture](FOS_Modular_Architecture.md)
- [Configuration reference](FOS_Configuration.md)
- [Update and migration runbook](FOS_Update_and_Migration.md)
- [Deploy FOS](../how-to/How_to_deploy_FOS.md)
- [Update FOS and schema migration](../how-to/How_to_update_FOS.md#lakehouse-schema-migration)
- [Deploy and use Cost Allocation](modules/cost-allocation/Deploy_and_Use.md)
- [Cost Allocation validation and limitations](modules/cost-allocation/Validation.md)
