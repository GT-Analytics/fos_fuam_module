"""Compile module-owned table catalogs and apply additive Delta table changes.

The staged runtime uses only the standard library. YAML is needed only when
loading source catalogs during release composition.
"""

import json
import re
from pathlib import Path


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_COLUMN = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\Z")
_MODULE = re.compile(r"[a-z][a-z0-9_-]*\Z")
_TYPE_TOKEN = re.compile(r"`(?:``|[^`])+`|[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[<>,():]")


def _identifier(value, context):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"Invalid {context}: {value!r}")
    return value


def _module(value):
    if not isinstance(value, str) or not _MODULE.fullmatch(value):
        raise ValueError(f"Invalid module identifier: {value!r}")
    return value


def _type_shape(value):
    """Validate a safe DDL type grammar; Spark validates actual type semantics."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid column type: {value!r}")
    tokens = _TYPE_TOKEN.findall(value)
    if re.sub(r"\s+", "", "".join(tokens)) != re.sub(r"\s+", "", value):
        raise ValueError(f"Unsafe column type: {value!r}")
    position = 0

    def take(expected=None):
        nonlocal position
        if position >= len(tokens):
            raise ValueError(f"Incomplete column type: {value!r}")
        token = tokens[position]
        position += 1
        if expected is not None and token != expected:
            raise ValueError(f"Invalid column type: {value!r}; expected {expected}")
        return token

    def parse():
        kind = _identifier(take(), "type name").lower()
        if kind in {"array", "map"}:
            take("<")
            parse()
            if kind == "map":
                take(",")
                parse()
            take(">")
        elif kind == "struct":
            take("<")
            names = set()
            while True:
                field = take()
                name = (
                    field[1:-1].replace("``", "`")
                    if field.startswith("`")
                    else _identifier(field, "struct field")
                ).casefold()
                if name in names:
                    raise ValueError(f"Duplicate struct field in type: {value!r}")
                names.add(name)
                take(":")
                parse()
                if position < len(tokens) and tokens[position] == ",":
                    take(",")
                else:
                    break
            take(">")
        elif position < len(tokens) and tokens[position] == "(":
            take("(")
            if not take().isdigit():
                raise ValueError(f"Invalid type parameter: {value!r}")
            if position < len(tokens) and tokens[position] == ",":
                take(",")
                if not take().isdigit():
                    raise ValueError(f"Invalid type parameter: {value!r}")
            take(")")

    parse()
    if position != len(tokens):
        raise ValueError(f"Invalid column type: {value!r}")
    return value


def _keys(value, expected, context):
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"{context} must contain exactly {sorted(expected)}")


def _validate(document, compiled=False):
    _keys(document, {"schema_version", "lakehouse", "tables"}, "Catalog")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError("Catalog schema_version must be 1")
    if document["lakehouse"] != "FOS_Lakehouse":
        raise ValueError("Catalog lakehouse must be FOS_Lakehouse")
    if not isinstance(document["tables"], list):
        raise ValueError("Catalog tables must be a list")
    seen = set()
    for table in document["tables"]:
        keys = {"schema", "name", "columns"} | ({"module"} if compiled else set())
        _keys(table, keys, "Table")
        if compiled:
            _module(table["module"])
        schema = _identifier(table["schema"], "schema")
        name = _identifier(table["name"], "table name")
        key = (schema.casefold(), name.casefold())
        if key in seen:
            raise ValueError(f"Duplicate table or conflicting ownership: {schema}.{name}")
        seen.add(key)
        if not isinstance(table["columns"], list) or not table["columns"]:
            raise ValueError(f"Table {schema}.{name} must have nonempty columns")
        columns = set()
        for column in table["columns"]:
            _keys(column, {"name", "type"}, f"Column in {schema}.{name}")
            column_name = column["name"]
            if not isinstance(column_name, str) or not _COLUMN.fullmatch(column_name):
                raise ValueError(f"Invalid column name: {column_name!r}")
            if column_name.casefold() in columns:
                raise ValueError(f"Duplicate column: {schema}.{name}.{column_name}")
            columns.add(column_name.casefold())
            _type_shape(column["type"])
    return document


def load_catalog(path):
    """Load and validate one module's YAML catalog, rejecting duplicate YAML keys."""
    import yaml

    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader, node):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node)
            if not isinstance(key, str):
                raise ValueError("Catalog YAML mapping keys must be strings")
            if key in result:
                raise ValueError(f"Duplicate YAML key: {key}")
            result[key] = loader.construct_object(value_node)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    with Path(path).open(encoding="utf-8") as source:
        return _validate(yaml.load(source, Loader=UniqueLoader))


def compose_catalogs(catalogs):
    """Compile ``(module_id, YAML path)`` pairs into a JSON-serializable catalog.

    Repeated identical catalog inputs for one module are idempotent. Duplicate
    table definitions within a catalog or across distinct catalogs are errors.
    """
    result = {"schema_version": 1, "lakehouse": "FOS_Lakehouse", "tables": []}
    loaded = {}
    for module_id, path in catalogs:
        _module(module_id)
        document = load_catalog(path)
        if module_id in loaded:
            if loaded[module_id] == document:
                continue
            raise ValueError(f"Conflicting catalogs for module: {module_id}")
        loaded[module_id] = document
        result["tables"].extend(
            {"module": module_id, **table} for table in document["tables"]
        )
    return _validate(result, compiled=True)


def _data_type(value):
    """Ignore nullability/metadata, not field order or actual nested data types."""
    if isinstance(value, dict):
        return {
            key: (item.casefold() if key == "name" else _data_type(item))
            for key, item in value.items()
            if key not in {"nullable", "containsNull", "valueContainsNull", "metadata"}
        }
    if isinstance(value, list):
        return [_data_type(item) for item in value]
    return value


def _quote(*identifiers):
    return ".".join(f"`{identifier}`" for identifier in identifiers)


def _unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def apply_tables(spark, catalog_path, module_id):
    """Preflight compiled JSON, then create Delta tables/add missing columns only.

    All selected types and existing schemas are checked before any DDL writes.
    Incompatible types and unmigrated legacy core tables require operator action.
    """
    _module(module_id)
    with Path(catalog_path).open(encoding="utf-8") as source:
        document = _validate(
            json.load(source, object_pairs_hook=_unique_json), compiled=True
        )
    selected = [table for table in document["tables"] if table["module"] == module_id]
    if not selected:
        raise ValueError(f"No tables found for module: {module_id}")

    plans = []
    parsed_types = {}
    lakehouse = document["lakehouse"]
    for table in selected:
        schema, name = table["schema"], table["name"]
        qualified = _quote(lakehouse, schema, name)
        exists = spark.catalog.tableExists(qualified)
        if not exists and schema == "core":
            legacy = _quote(lakehouse, "adm", name)
            if spark.catalog.tableExists(legacy):
                raise ValueError(
                    f"Migration required: {legacy} exists but {qualified} does not; "
                    "migrate the legacy core table before initialization"
                )
        existing = {}
        if exists:
            for field in spark.table(qualified).schema.fields:
                key = field.name.casefold()
                if key in existing:
                    raise ValueError(f"Ambiguous existing column: {qualified}.{field.name}")
                existing[key] = field.dataType
        missing = []
        for column in table["columns"]:
            ddl = column["type"]
            if ddl not in parsed_types:
                parsed_types[ddl] = spark.sql(
                    f"SELECT CAST(NULL AS {ddl}) AS `_fos_type`"
                ).schema.fields[0].dataType
            expected = parsed_types[ddl]
            actual = existing.get(column["name"].casefold())
            if actual is not None:
                if _data_type(actual.jsonValue()) != _data_type(expected.jsonValue()):
                    raise ValueError(
                        f"Incompatible type for {qualified}.{column['name']}: "
                        f"existing {actual.simpleString()}, expected {ddl}"
                    )
            else:
                missing.append(column)
        plans.append((schema, qualified, exists, missing))

    created_schemas = set()
    created_tables = added_columns = unchanged_tables = 0
    for schema, qualified, exists, missing in plans:
        if not exists and schema not in created_schemas:
            spark.sql(f"CREATE SCHEMA IF NOT EXISTS {_quote(lakehouse, schema)}")
            created_schemas.add(schema)
        columns = ", ".join(f"{_quote(c['name'])} {c['type']}" for c in missing)
        if not exists:
            spark.sql(f"CREATE TABLE IF NOT EXISTS {qualified} ({columns}) USING DELTA")
            created_tables += 1
            print(f"Created table {qualified}")
        elif missing:
            spark.sql(f"ALTER TABLE {qualified} ADD COLUMNS ({columns})")
            added_columns += len(missing)
            print(f"Added columns to {qualified}: {', '.join(c['name'] for c in missing)}")
        else:
            unchanged_tables += 1
    print(
        f"Table catalog [{module_id}]: {created_tables} tables created, "
        f"{added_columns} columns added, {unchanged_tables} tables unchanged (no-op)"
    )
