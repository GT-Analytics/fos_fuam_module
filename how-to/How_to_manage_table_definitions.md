# Manage Lakehouse table definitions

The versioned source is `data/modules/<module-id>/table_definitions.yaml`:
`schema_version: 1`, `lakehouse: FOS_Lakehouse`, and `tables` containing
`schema`, `name`, and ordered `columns` (`name`, `type` in Spark SQL DDL).
Core owns the nine shared tables in `core`; Admin Monitoring owns `adm` and
`capacity_metrics`. Catalogs describe columns and types, not data, constraints,
partitioning, comments, or other table properties.

## Extract metadata into a review PR

Run **Update FOS Table Definitions** manually with `module_id` (`core` or
`admin-monitoring`). Dry run defaults to **true**, publishing only a validated
catalog artifact. Set it to **false** to open/update a review PR. Only that
module's YAML is committed to a review branch, never directly to the target
branch. Enable Actions' permission to create pull requests in repository settings.
The workflow needs `contents: write` and `pull-requests: write` for GitHub only;
it has no deployment step or schedule.

Source workspace is reused from `cicd/modules/<module-id>/item_src_config.yaml`:
currently `FOS#fos_core` for Core and `FOS#fos_20261218` for Admin Monitoring.
`table_src_config.yaml` specifies the Lakehouse and explicit schema allowlist.
Workspace and Lakehouse discovery uses exact display-name matches over all
pages and rejects ambiguity. Every table in each requested schema is collected;
unrequested schemas are not collected. Review unexpected new tables before merge.
To onboard another module, use a lowercase kebab-case ID and add both source
configs with only that module's owned schemas.

Extraction performs only Fabric workspace/item listing and OneLake Delta
**list schemas**, **list tables**, and **get table** operations. It never
reads source rows, starts Spark/jobs, writes to Fabric, or auto-deploys.
The source identity needs permission to list the workspace/Lakehouse and read
the selected tables' metadata. OneLake access controls still apply; grant only
the minimum source access needed. The APIs used are metadata-only, but an
identity's broader existing workspace role may independently permit row reads.
Do not grant Admin/write access just for extraction.

The action reuses `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, and `AZURE_TENANT_ID`
repository secrets, passed as environment variables. Fabric CLI authentication
is used for discovery. `azure-identity` obtains a separate
`https://storage.azure.com/.default` token for OneLake, because Fabric CLI does
not expose an auth-token command. Tokens and remote payloads are not logged or
written to the catalog. No storage paths, source IDs, timestamps or credentials
are exported.

## Local extraction

Install `pyyaml`, `azure-identity`, and `ms-fabric-cli` in your chosen Python
environment. Authenticate `fab` to the source tenant. Set all three Azure
environment variables above for service-principal auth; if none are set, the
OneLake client uses `AzureCliCredential` with your existing `az login` session.
Use the same tenant/identity for Fabric CLI and Azure authentication.

```powershell
python -m cicd.export_table_definitions --module core
python -m unittest discover -s tests -p test_export_table_definitions.py
```

Table ordering is stable; columns follow their zero-based API `position`.
Full `type_text` is preserved, or Spark `type_json` recursively reconstructs
arrays, maps and structs. If both are null, known primitive `type_name` values
are supported; decimal also requires valid precision/scale. Bare nested types,
missing/unsupported details, invalid types, missing/empty requested schemas,
duplicates and repeated pagination tokens **fail closed**. Never substitute
STRING when detailed metadata is unavailable: request richer metadata or
author/review the correct DDL in YAML. Validation uses the shared catalog
loader; existing output is replaced atomically only after the entire extraction
and validation succeed.

See Microsoft's [supported Delta Table APIs and metadata examples](https://learn.microsoft.com/en-us/fabric/onelake/table-apis/delta-table-apis-get-started).
Some responses legitimately have null `type_text` and `type_json`; complex
columns in such responses cannot be safely extracted.

## Review and deploy separately

Review the artifact or PR for module ownership, table/schema scope, column
order, decimal precision/scale, nested fields and deletions. Merge only intended
changes. The release composer stages compiled JSON automatically; do not
hand-edit compiled output. Deploy later using **Deploy FOS from Repo** or the
`Deploy_FOS` notebook. Extraction itself never migrates an existing Lakehouse.
