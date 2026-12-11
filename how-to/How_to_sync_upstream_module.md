# Synchronize a module with its upstream solution

Some FOS modules are developed upstream as standalone solutions. **Fabric Cost Analysis (FCA)** lives in
[`microsoft/fabric-toolbox`](https://github.com/microsoft/fabric-toolbox/tree/main/monitoring/fabric-cost-analysis)
and is integrated here as the `cost-analysis` module. This guide explains how to take over new upstream
releases without redoing a manual comparison every time.

> [!NOTE]
> Upstream is the source of truth for the functionality of the module. FOS only adds what it needs to run FCA
> inside FOS (names, ids, the `cost` schema of `FOS_Lakehouse`, the FOS release repository). Those adaptations
> are declared as rules, not hand-edited into the files.

## Quick reference

Run from the root of this repository. You need Python 3.11+, `git`, `pip install pyyaml` and a local clone of the
upstream repository (`FOS_UPSTREAM_REPO` or `--upstream-repo`).

```powershell
# 1. Is upstream ahead of the version FOS is based on?
python cicd/upstream/sync_upstream.py status --module cost-analysis --upstream-repo C:\src\fabric-toolbox

# 2. Dry run: what would change? (writes tmp/upstream-sync/cost-analysis/report.md)
python cicd/upstream/sync_upstream.py plan   --module cost-analysis --upstream-repo C:\src\fabric-toolbox

# 3. Apply the safe updates and merges; conflicts are left untouched and reported
python cicd/upstream/sync_upstream.py apply  --module cost-analysis --upstream-repo C:\src\fabric-toolbox

# 4. Resolve the conflicts of the report (see below), then pin the new upstream commit
python cicd/upstream/sync_upstream.py lock   --module cost-analysis --upstream-repo C:\src\fabric-toolbox

# 5. Validate
python -m unittest discover -s tests -p "test_*.py"
python cicd/release/compose_release.py --output "$env:TEMP/fos-release"
```

`apply` moves the lock file by itself when there is no conflict. With conflicts it keeps the old pin, so the next
run still knows which upstream version the FOS files were derived from.

## How it works

```text
upstream repo                         FOS repo
 monitoring/fabric-cost-analysis       cicd/modules/cost-analysis/upstream.yaml   <- adaptation rules + declared customizations
   src/  data/  *.md  media/           cicd/modules/cost-analysis/upstream.lock.json <- pinned upstream commit + hashes
        |                              cicd/upstream/{sync_upstream,fos_adapter}.py
        v                                         |
   adapt (deterministic) ----------------------> src/modules/cost-analysis, data/..., docs/...
```

For every file the tool builds three versions and compares them:

| Version | Meaning |
| --- | --- |
| **BASE** | the adapted upstream file at the *pinned* commit (what FOS was derived from) |
| **THEIRS** | the adapted upstream file at the *target* commit |
| **OURS** | the file currently in FOS |

Because BASE and THEIRS go through the same adapter, FOS-specific adaptations never show up as changes; only real
upstream changes and real FOS customizations remain.

| Status | Rule | Written by `apply` |
| --- | --- | :---: |
| `UP_TO_DATE` | OURS = THEIRS | - |
| `UPDATE` | OURS = BASE, upstream changed | yes |
| `ADD` | new upstream file | yes |
| `REMOVE` | removed upstream, FOS file untouched | yes (deleted) |
| `MERGED` | changed on both sides without overlapping lines | yes |
| `KEEP_FOS` | FOS customization, upstream unchanged | - |
| `CONFLICT` | overlapping changes, binary change on both sides, removed on one side and changed on the other, or a merge that would break the JSON | **no** |
| `REFORMAT` | same content, only layout differs (key order, run metadata, trailing whitespace) | no (`--normalize` rewrites them) |
| `FOS_ONLY` / `FOS_DELETED` | exists only in FOS / was removed in FOS on purpose | - |

Formatting noise is removed before comparing: line endings, the JSON layout and key order of notebooks, Fabric run
metadata (`execution_count`, `cellStatus`, `synapse_widget`) and trailing whitespace in TMDL. This is why a notebook
exported by Fabric, by VS Code and by the Fabric CLI compares as equal.

### What FOS changes on top of upstream (the adapter rules)

Declared in `cicd/modules/cost-analysis/upstream.yaml`, applied by `cicd/upstream/fos_adapter.py`:

| Area | Rule |
| --- | --- |
| Names | `FCA` -> `Cost_Analysis`, `fca` -> `cost_analysis` in file names and content. Generated ids that contain `fca` (for example `889c84f1fca231fae424`) and absolute URLs of other sites are never touched. |
| Item ids | Source-workspace ids from the upstream `config/deployment_order.json` become `uuid3(NAMESPACE_DNS, "FOS" + item name)`, exactly like `cicd/export_module.py`. |
| Lakehouse | Default Lakehouse of every notebook and the Lakehouse references of pipelines point to `FOS_Lakehouse` (FOS workspace id). |
| Schema | `Tables/<name>` Delta paths become `Tables/cost/<name>`, each notebook runs `spark.sql("USE cost")` once (the initializer also creates the schema), TMDL partitions and lineage tags use `cost` instead of `dbo`, pipeline Lakehouse tables get `"schema": "cost"`. |
| Data | `Meters.csv` and the version file are read from the FOS release repository (`data/modules/cost-analysis`). |
| Report | `definition.pbir` connects to the FOS workspace; the item `logicalId` already used by FOS is preserved. |
| Fixes | Support-page buttons target an existing page, the update-link label reads "Cost Analysis", and the reservation notebooks keep the incremental default window of the last two months (`-2/-1`; upstream commit `686ac91f` left `-16/-14`). Each rule stops matching once upstream fixes the same problem. |
| Not imported | The 7 MB `media/*.pbix` demo report, `script/` (the standalone deployment notebook; FOS has its own `scripts/Deploy_FOS.ipynb`), `.pbi/localSettings.json`. |

### FOS customizations

A customization is a file that deliberately differs from the adapted upstream. They are listed with a reason under
`customizations:` in `upstream.yaml`. `sync_upstream.py verify` and the test-suite (`tests/test_cost_analysis_module.py`)
fail for **any other** difference, so FOS cannot drift silently, and for declared customizations that no longer
differ (so the list stays honest). Prefer an adapter rule over a customization whenever the change is mechanical.

## Resolve conflicts

`apply` writes `tmp/upstream-sync/<module>/report.md` and, for each conflict, `conflicts/<path>.{base,ours,theirs,merged}`
(`merged` contains `<<<<<<<` markers). For every conflict choose one of:

* **Take upstream**: `python cicd/upstream/sync_upstream.py resolve --module cost-analysis --upstream-repo <clone> --path <file>`
* **Keep FOS**: leave the file as it is, and add it to `customizations:` with the reason.
* **Combine**: edit the FOS file by hand (use the `merged` artifact), then declare it as a customization.

Useful helpers:

```powershell
# why does this file differ from upstream?  (--against target compares with the new upstream version)
python cicd/upstream/sync_upstream.py diff --module cost-analysis --upstream-repo <clone> --path 03_Optimization
# customizations, undeclared drift and (with --upstream-repo) adapter rule drift
python cicd/upstream/sync_upstream.py verify --module cost-analysis
```

Also review the "Module configuration" section of the report. New or removed items need a decision about their folder
in `config/modules/<id>/deployment_config.yaml` and the list in `cicd/modules/<id>/item_src_config.yaml`;
`deployment_order.json` is regenerated automatically.

## Automation

`.github/workflows/sync-upstream.yml` (**Sync Module from Upstream**) runs every Monday and on demand:

1. checks out FOS and the upstream repository,
2. runs `status`; if upstream is ahead it runs `apply` on a `sync/<module>-<upstream sha>` branch,
3. runs the tests and `compose_release.py`, uploads the report as an artifact,
4. opens a pull request containing the report; the PR is a **draft** when conflicts need a human decision.

The repository setting *Allow GitHub Actions to create and approve pull requests* must be enabled.
`validate-release.yml` runs the same tests on every pull request that touches the module, the sync tool or the tests.

## After the merge

1. Run **Sync to FOS Release Repo** for the module. The notebooks download `Meters.csv` and the version file from the
   release repository, so customers only see them after this step.
2. Deploy to a feature workspace (**Create or Update Feature Branch**, scope `cost-analysis`) and open the report.
3. Existing deployments are upgraded in place: the post-deployment job `Init_Cost_Analysis_Lakehouse_Tables` adds new
   columns to existing Delta tables, then the semantic model is refreshed.

## Adopt the tool for another upstream-derived module

1. Create `cicd/modules/<id>/upstream.yaml` (copy the one of `cost-analysis`; adjust `upstream`, `layout`, `adapt`).
2. Find the upstream commit the FOS files come from:
   `python cicd/upstream/sync_upstream.py baseline --module <id> --upstream-repo <clone>` ranks the upstream
   commits by how many adapted files are identical to the FOS files. Inspect what still differs with `plan --base <sha>`
   and turn recurring differences into adapter rules.
3. `apply --base <sha>` once, resolve the conflicts, declare the customizations, `lock`.
4. Add the module to the `module_id` choices of `sync-upstream.yml` and add a test module like
   `tests/test_cost_analysis_module.py` if the module has schema or report/model rules of its own.

## Why this approach

| Approach | Verdict for FOS |
| --- | --- |
| **Git submodule** | Not suitable. FOS deployments download GitHub zip archives (`Deploy_FOS.ipynb`), which do not contain submodule content; FCA is a folder of a large monorepo; FOS needs adapted files (names, ids, schema), so upstream files cannot be used as they are. |
| **Git subtree** | Not suitable. A subtree cannot take a sub-folder of a monorepo without splitting it, and every rename or schema rewrite makes almost every file conflict on every pull. FOS adaptations would stay implicit. |
| **Copy + manual diff** (previous state) | Error-prone and slow; no record of which upstream version a file comes from. |
| **Shared components** | Fabric items are deployed by name and id, there is nothing to import. |
| **Manifest + adapter + lock + three-way merge** (chosen) | Adaptations are explicit and reviewable, the result is deterministic, the upstream commit is pinned, customizations are preserved by a real three-way merge and conflicts are reported instead of silently overwritten. Works offline (`verify`) and in CI. |

Trade-offs of the chosen approach:

* The adapter rules must be maintained when upstream restructures things (the `verify`/`plan` output shows it
  immediately: unexpected `KEEP_FOS` or `CONFLICT` entries).
* The merge is textual. A semantic conflict that does not touch the same lines (for example a measure renamed upstream
  while FOS still has a visual bound to the old name) is not detected by the merge itself; the tests of the module
  (report fields must exist in the semantic model, pipelines only use FOS ids, ...) catch the common cases.
* The first adoption needs the baseline commit (the `baseline` command finds it).

## Command reference

| Command | Purpose |
| --- | --- |
| `status [--check]` | Compare the pinned commit with the upstream target (`--check` exits with 3 when upstream is ahead). |
| `plan` | Dry run, writes the report. Exit code 2 when conflicts exist. |
| `apply [--update-lock] [--normalize]` | Write updates/merges, regenerate `deployment_order.json`, update `module.yaml`, move the lock when no conflict remains. |
| `diff --path <p> [--against base\|target]` | Show how one FOS file differs from the adapted upstream file. |
| `resolve --path <p>` | Replace one FOS file with the adapted upstream version. |
| `lock` | Pin the upstream target after the conflicts have been resolved by hand. |
| `verify [--upstream-repo <clone>]` | Customizations, undeclared drift, missing files; with a clone also adapter rule drift. |
| `baseline [--limit N]` | Rank upstream commits by similarity to the FOS files (first adoption). |

Common options: `--module <id>`, `--upstream-repo <clone>` (or `FOS_UPSTREAM_REPO`), `--ref <branch|tag|sha|WORKTREE>`,
`--base <sha>`, `--report-dir <dir>`.
