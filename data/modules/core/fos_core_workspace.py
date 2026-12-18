"""Normalize workspace-scoped Core API snapshots into the shared FOS tables."""


def ensure_collection_mode(spark, mode):
    if mode not in ("admin", "workspace"):
        raise ValueError(f"Unsupported core_api_mode: {mode!r}")
    marker = "FOS_Lakehouse.config.core_collection_mode"
    if spark.catalog.tableExists(marker):
        modes = {row["mode"] for row in spark.table(marker).collect()}
        if modes != {mode}:
            raise ValueError(
                "Core API mode cannot be changed in an existing Lakehouse. "
                "Use a separate FOS workspace/Lakehouse to avoid mixing inventories."
            )
        return
    if mode == "workspace":
        for name in ("workspaces", "capacities", "active_items"):
            for schema in ("core", "adm"):
                table = f"FOS_Lakehouse.{schema}.{name}"
                if spark.catalog.tableExists(table) and spark.table(table).take(1):
                    raise ValueError(
                        "Workspace mode requires an empty Core inventory or a Lakehouse "
                        "already initialized in workspace mode."
                    )
    spark.createDataFrame([(mode,)], "mode STRING").write.format("delta").saveAsTable(marker)


def read_values(spark, path, item_schema, with_filename=False):
    from pyspark.sql import functions as F

    pages = (
        spark.read.schema(f"value ARRAY<STRUCT<{item_schema}>>")
        .option("multiLine", True)
        .option("mode", "FAILFAST")
        .json(path)
    )
    if not pages.take(1):
        raise ValueError(f"Core API snapshot has no response pages: {path}")
    if pages.where(F.col("value").isNull()).take(1):
        raise ValueError(f"Core API snapshot has no value array: {path}")
    if with_filename:
        pages = pages.withColumn("_file", F.input_file_name())
        return pages.select("_file", F.explode("value").alias("item")).select("_file", "item.*")
    return pages.select(F.explode("value").alias("item")).select("item.*")


WORKSPACE_SCHEMA = (
    "id:STRING,displayName:STRING,description:STRING,type:STRING,"
    "capacityId:STRING,capacityRegion:STRING,domainId:STRING,"
    "tags:ARRAY<STRUCT<displayName:STRING,id:STRING>>"
)
ITEM_SCHEMA = (
    "id:STRING,displayName:STRING,type:STRING,description:STRING,"
    "workspaceId:STRING,folderId:STRING"
)
CAPACITY_SCHEMA = "id:STRING,displayName:STRING,sku:STRING,region:STRING,state:STRING"


def workspace_rows(spark, raw_directory):
    from pyspark.sql import functions as F

    return read_values(spark, f"{raw_directory}/workspaces.json", WORKSPACE_SCHEMA).select(
        F.upper("id").alias("WorkspaceId"),
        F.col("displayName").alias("WorkspaceName"),
        F.col("description").alias("Description"),
        F.col("type").alias("Type"),
        F.upper("capacityId").alias("CapacityId"),
        F.upper("domainId").alias("DomainId"),
        "tags",
    )


def item_rows(spark, raw_directory, empty_scope):
    from pyspark.sql import functions as F

    if empty_scope:
        return spark.createDataFrame(
            [], "id STRING,name STRING,type STRING,description STRING,"
            "workspaceId STRING,capacityId STRING,folderId STRING"
        )
    items = read_values(spark, f"{raw_directory}/*.json", ITEM_SCHEMA, with_filename=True)
    items = items.withColumn(
        "_workspace", F.upper(F.regexp_extract("_file", r"([0-9a-fA-F-]{36})\.json$", 1))
    )
    if items.where(
        (F.col("_workspace") == "")
        | (F.col("workspaceId").isNotNull() & (F.upper("workspaceId") != F.col("_workspace")))
    ).take(1):
        raise ValueError("An item snapshot does not match its workspace filename")
    workspaces = spark.table("FOS_Lakehouse.core.workspaces").select(
        F.col("WorkspaceId").alias("_workspace"), F.col("CapacityId").alias("_capacity")
    )
    return items.join(workspaces, "_workspace", "left").select(
        F.upper("id").alias("id"),
        F.col("displayName").alias("name"),
        "type",
        "description",
        F.col("_workspace").alias("workspaceId"),
        F.col("_capacity").alias("capacityId"),
        F.upper("folderId").alias("folderId"),
    ).where(F.col("id") != "00000000-0000-0000-0000-000000000000")


def capacity_rows(spark, raw_directory, include_details):
    from pyspark.sql import functions as F

    workspaces = read_values(spark, f"{raw_directory}/workspaces.json", WORKSPACE_SCHEMA)
    capacities = workspaces.where(F.col("capacityId").isNotNull()).select(
        F.upper("capacityId").alias("CapacityId")
    ).distinct()
    if not include_details:
        print("Capacity details disabled; collecting workspace CapacityIds only.")
        return capacities
    details = read_values(spark, f"{raw_directory}/capacities.json", CAPACITY_SCHEMA).select(
        F.upper("id").alias("CapacityId"), "displayName", "sku", "region", "state"
    )
    return capacities.join(details, "CapacityId", "full")


def merge_inventory(spark, name, rows, key):
    from delta.tables import DeltaTable
    from pyspark.sql import functions as F

    if rows.where(F.col(key).isNull()).take(1):
        raise ValueError(f"Core {name} snapshot contains a null {key}")
    table = f"FOS_Lakehouse.core.{name}"
    rows = rows.dropDuplicates([key]).withColumn(
        "fos_modified_at", F.current_timestamp()
    ).withColumn("fos_deleted", F.lit(False))
    updates = {column: f"s.`{column}`" for column in rows.columns}
    # Explicit target types also handle empty snapshots and unavailable admin fields.
    for field in spark.table(table).schema:
        if field.name not in rows.columns:
            rows = rows.withColumn(field.name, F.lit(None).cast(field.dataType))
    count = rows.count()
    (
        DeltaTable.forName(spark, table).alias("t")
        .merge(rows.alias("s"), f"t.`{key}` = s.`{key}`")
        .whenMatchedUpdate(set=updates)
        .whenNotMatchedInsertAll()
        .execute()
    )
    # Missing rows may mean lost visibility, not deletion. Never delete them here.
    return count


def collect_snapshot(spark, entity, raw_directory, run_id, include_details=False, empty_scope=False):
    ensure_collection_mode(spark, "workspace")
    if entity == "workspaces":
        rows = workspace_rows(spark, raw_directory)
        key = "WorkspaceId"
    elif entity == "active_items":
        rows = item_rows(spark, raw_directory, empty_scope)
        key = "id"
    elif entity == "capacities":
        rows = capacity_rows(spark, raw_directory, include_details)
        key = "CapacityId"
    else:
        raise ValueError(f"Unsupported Core entity: {entity!r}")
    count = merge_inventory(spark, entity, rows, key)
    if entity == "workspaces":
        spark.sql("""
            SELECT WorkspaceId, tag.id AS tagId, tag.displayName AS displayName
            FROM FOS_Lakehouse.core.workspaces
            LATERAL VIEW EXPLODE(tags) exploded AS tag
        """).write.mode("overwrite").format("delta").saveAsTable("FOS_Lakehouse.core.workspace_tags")
    spark.createDataFrame(
        [(run_id, entity, "workspace", count, include_details)],
        "run_id STRING,entity STRING,mode STRING,row_count LONG,capacity_details BOOLEAN",
    ).selectExpr("*", "current_timestamp() AS completed_at").write.mode(
        "append"
    ).format("delta").saveAsTable("FOS_Lakehouse.config.core_collection_runs")
    print(f"Core workspace scope: {entity}, {count} rows, run {run_id}.")
