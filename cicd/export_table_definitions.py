"""Export schema-only Lakehouse metadata; never run Spark or read table rows."""

import argparse
import json
import os
import re
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import yaml

from cicd.release.fabric_api import FabricAPIError, list_records
from cicd.release.table_definitions import load_catalog


class TableExportError(ValueError):
    pass


def validate_module_id(module_id):
    if not isinstance(module_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", module_id):
        raise TableExportError("Module ID must be a lowercase kebab-case identifier.")
    return module_id


def storage_credential():
    # Fabric CLI auth has no token command; OneLake needs the Storage audience.
    from azure.identity import AzureCliCredential, ClientSecretCredential

    names = ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET")
    values = [os.environ.get(name) for name in names]
    if any(values):
        if not all(values):
            raise TableExportError("Set all AZURE_TENANT_ID, AZURE_CLIENT_ID and AZURE_CLIENT_SECRET values.")
        return ClientSecretCredential(*values)
    return AzureCliCredential()


class OneLakeMetadata:
    def __init__(self, workspace_id, lakehouse_id, credential):
        self.base_url = (
            "https://onelake.table.fabric.microsoft.com/delta/"
            f"{uuid.UUID(workspace_id)}/{uuid.UUID(lakehouse_id)}/api/2.1/unity-catalog/"
        )
        self.credential = credential

    def get(self, endpoint, params=None):
        from azure.core.exceptions import AzureError

        url = self.base_url + endpoint
        if params:
            url += "?" + urlencode(params)
        try:
            token = self.credential.get_token("https://storage.azure.com/.default").token
        except AzureError:
            raise TableExportError("Cannot obtain a Storage token; check the configured Azure identity.") from None
        request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with urlopen(request, timeout=60) as response:
                body = json.load(response)
        except HTTPError as error:
            raise TableExportError(f"OneLake metadata request failed (HTTP {error.code}).") from None
        except (URLError, TimeoutError, ValueError):
            raise TableExportError("OneLake metadata request failed or returned invalid JSON.") from None
        if not isinstance(body, dict):
            raise TableExportError("OneLake metadata response must be an object.")
        return body

    def list(self, endpoint, key, params):
        params = {**params, "max_results": 1000}
        records, seen = [], set()
        while True:
            page = self.get(endpoint, params)
            if not isinstance(page.get(key), list):
                raise TableExportError(f"OneLake response is missing its {key} list.")
            records.extend(page[key])
            token = page.get("next_page_token")
            if token is None or token == "":
                return records
            if not isinstance(token, str) or token in seen:
                raise TableExportError("OneLake returned an invalid or repeated pagination token.")
            seen.add(token)
            params["page_token"] = token


def _unique_match(records, name, kind):
    if any(not isinstance(record, dict) for record in records):
        raise TableExportError(f"Invalid {kind} discovery metadata.")
    matches = [record for record in records if record.get("displayName") == name]
    if len(matches) != 1:
        raise TableExportError(f"Expected exactly one {kind} named {name!r}; found {len(matches)}.")
    try:
        return str(uuid.UUID(matches[0]["id"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        raise TableExportError(f"The selected {kind} has no valid ID.") from None


def _name(value, label):
    if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
        raise TableExportError(f"Missing or invalid {label}.")
    return value


def _decimal(precision, scale):
    if (
        type(precision) is not int or type(scale) is not int
        or not 1 <= precision <= 38 or not 0 <= scale <= precision
    ):
        raise TableExportError("Decimal metadata requires valid precision and scale.")
    return f"decimal({precision},{scale})"


def _json_type(value):
    if isinstance(value, str):
        if value.lower() in {"array", "map", "struct", "decimal"}:
            raise TableExportError(f"Missing detailed metadata for {value} type.")
        return _name(value, "JSON column type")
    if not isinstance(value, dict):
        raise TableExportError("Unsupported JSON column type.")
    kind = value.get("type")
    if isinstance(kind, dict):
        return _json_type(kind)
    if kind == "array":
        return f"array<{_json_type(value.get('elementType'))}>"
    if kind == "map":
        return f"map<{_json_type(value.get('keyType'))},{_json_type(value.get('valueType'))}>"
    if kind == "struct":
        fields = value.get("fields")
        if not isinstance(fields, list) or not fields:
            raise TableExportError("Struct metadata requires its fields.")
        rendered, seen = [], set()
        for field in fields:
            if not isinstance(field, dict):
                raise TableExportError("Invalid struct field metadata.")
            name = _name(field.get("name"), "struct field name")
            if name.casefold() in seen:
                raise TableExportError("Duplicate struct field name.")
            seen.add(name.casefold())
            identifier = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else "`" + name.replace("`", "``") + "`"
            rendered.append(f"{identifier}:{_json_type(field.get('type'))}")
        return "struct<" + ",".join(rendered) + ">"
    if kind == "decimal":
        return _decimal(value.get("precision"), value.get("scale"))
    return _json_type(kind)


_PRIMITIVES = {
    "string", "boolean", "byte", "short", "integer", "long", "float", "double",
    "binary", "date", "timestamp", "timestamp_ntz", "timestamp_ltz",
    "tinyint", "smallint", "int", "bigint",
}


def _validate_type_text(text):
    tokens = re.findall(r"`(?:``|[^`])+`|[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[<>,():]", text)
    if re.sub(r"\s+", "", "".join(tokens)) != re.sub(r"\s+", "", text):
        raise TableExportError("Unsupported DDL type metadata.")
    position = 0

    def take(expected=None):
        nonlocal position
        if position == len(tokens):
            raise TableExportError("Incomplete DDL type metadata.")
        token = tokens[position]
        position += 1
        if expected is not None and token != expected:
            raise TableExportError("Invalid DDL type metadata.")
        return token

    def parse():
        kind = take().lower()
        if kind in _PRIMITIVES:
            return
        if kind == "decimal":
            take("(")
            precision = take()
            take(",")
            scale = take()
            take(")")
            if not precision.isdigit() or not scale.isdigit():
                raise TableExportError("Invalid decimal DDL metadata.")
            _decimal(int(precision), int(scale))
        elif kind in {"char", "varchar"}:
            take("(")
            size = take()
            take(")")
            if not size.isdigit() or int(size) < 1:
                raise TableExportError("Invalid character type length.")
        elif kind in {"array", "map"}:
            take("<")
            parse()
            if kind == "map":
                take(",")
                parse()
            take(">")
        elif kind == "struct":
            take("<")
            fields = set()
            while True:
                field = take()
                if not (field.startswith("`") or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field)):
                    raise TableExportError("Invalid struct field metadata.")
                name = (field[1:-1].replace("``", "`") if field.startswith("`") else field).casefold()
                if name in fields:
                    raise TableExportError("Duplicate struct field name.")
                fields.add(name)
                take(":")
                parse()
                if position < len(tokens) and tokens[position] == ",":
                    take(",")
                else:
                    break
            take(">")
        else:
            raise TableExportError(f"Unsupported DDL type: {kind!r}.")

    parse()
    if position != len(tokens):
        raise TableExportError("Invalid DDL type metadata.")
    return text


def _column_type(column):
    text = column.get("type_text")
    if isinstance(text, str) and text.strip() and text.strip().lower() not in {"array", "map", "struct", "decimal"}:
        return text.strip()
    detailed = column.get("type_json")
    if detailed is not None and detailed != "":
        if isinstance(detailed, str):
            try:
                detailed = json.loads(detailed)
            except ValueError:
                raise TableExportError("Invalid type_json column metadata.") from None
        return _json_type(detailed)
    kind = column.get("type_name")
    if not isinstance(kind, str) or not kind.strip():
        raise TableExportError("Column is missing type metadata; refusing to infer STRING.")
    kind = kind.strip().lower()
    if kind == "decimal":
        return _decimal(column.get("type_precision"), column.get("type_scale"))
    if kind not in _PRIMITIVES:
        raise TableExportError(f"Unsupported or incomplete type metadata: {kind!r}.")
    return kind


def column_type(column):
    return _validate_type_text(_column_type(column))


def extract_catalog(api, lakehouse, schemas):
    catalog_name = f"{lakehouse}.Lakehouse"
    available = api.list("schemas", "schemas", {"catalog_name": catalog_name})
    if any(not isinstance(schema, dict) for schema in available):
        raise TableExportError("Invalid schema metadata.")
    names = [_name(schema.get("name"), "schema name") for schema in available]
    if len(set(name.casefold() for name in names)) != len(names):
        raise TableExportError("Duplicate schemas returned by OneLake.")
    missing = set(schemas) - set(names)
    if missing:
        raise TableExportError(f"Requested schemas are missing: {', '.join(sorted(missing))}.")
    tables, seen = [], set()
    for schema in sorted(schemas):
        listed = api.list("tables", "tables", {"catalog_name": catalog_name, "schema_name": schema})
        if not listed:
            raise TableExportError(f"Requested schema {schema!r} is empty.")
        for record in listed:
            if not isinstance(record, dict):
                raise TableExportError("Invalid table listing metadata.")
            name = _name(record.get("name"), "table name")
            if record.get("schema_name", schema) != schema or record.get("catalog_name", catalog_name) != catalog_name:
                raise TableExportError("List tables returned metadata outside the requested schema.")
            identity = (schema.casefold(), name.casefold())
            if identity in seen:
                raise TableExportError(f"Duplicate table: {schema}.{name}.")
            seen.add(identity)
            full_name = quote(f"{catalog_name}.{schema}.{name}", safe="")
            detail = api.get(f"tables/{full_name}")
            if (
                detail.get("name") != name or detail.get("schema_name") != schema
                or detail.get("catalog_name", catalog_name) != catalog_name
            ):
                raise TableExportError("Get table returned metadata for a different table.")
            data_format = detail.get("data_source_format")
            if not isinstance(data_format, str) or data_format.upper() != "DELTA":
                raise TableExportError(f"{schema}.{name} is not a Delta table.")
            columns = detail.get("columns")
            if not isinstance(columns, list) or not columns:
                raise TableExportError(f"Missing column metadata for {schema}.{name}.")
            column_names, positions, extracted = set(), set(), []
            for column in columns:
                if not isinstance(column, dict):
                    raise TableExportError(f"Invalid column metadata for {schema}.{name}.")
                column_name = _name(column.get("name"), "column name")
                position = column.get("position")
                if column_name.casefold() in column_names:
                    raise TableExportError(f"Duplicate column in {schema}.{name}.")
                if type(position) is not int or position < 0 or position in positions:
                    raise TableExportError(f"Invalid or duplicate column position in {schema}.{name}.")
                column_names.add(column_name.casefold())
                positions.add(position)
                extracted.append((position, {"name": column_name, "type": column_type(column)}))
            if positions != set(range(len(columns))):
                raise TableExportError(f"Incomplete column positions for {schema}.{name}.")
            tables.append({"schema": schema, "name": name, "columns": [column for _, column in sorted(extracted)]})
    return {
        "schema_version": 1,
        "lakehouse": lakehouse,
        "tables": sorted(tables, key=lambda table: (table["schema"], table["name"])),
    }


def export_table_definitions(root, module_id, *, api=None):
    validate_module_id(module_id)
    root = Path(root)
    source = root / "cicd" / "modules" / module_id
    with (source / "item_src_config.yaml").open(encoding="utf-8") as handle:
        item_config = yaml.safe_load(handle)
    with (source / "table_src_config.yaml").open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict) or config.get("lakehouse") != "FOS_Lakehouse":
        raise TableExportError("Table source must specify lakehouse: FOS_Lakehouse.")
    schemas = config.get("schemas")
    if not isinstance(schemas, list) or not schemas:
        raise TableExportError("Table source must specify nonempty schemas.")
    schemas = [_name(schema, "source schema") for schema in schemas]
    if len({schema.casefold() for schema in schemas}) != len(schemas):
        raise TableExportError("Duplicate requested schemas.")
    if api is None:
        if not isinstance(item_config, dict):
            raise TableExportError("Invalid item source configuration.")
        workspace = _name(item_config.get("workspace"), "source workspace")
        workspace_id = _unique_match(list_records("workspaces"), workspace, "workspace")
        lakehouse_id = _unique_match(
            list_records(f"workspaces/{workspace_id}/items", {"type": "Lakehouse"}),
            config["lakehouse"], "Lakehouse",
        )
        api = OneLakeMetadata(workspace_id, lakehouse_id, storage_credential())
    catalog = extract_catalog(api, config["lakehouse"], schemas)
    output = root / "data" / "modules" / module_id / "table_definitions.yaml"
    output.parent.mkdir(parents=True, exist_ok=True)
    staged = output.with_name(f".table_definitions-{uuid.uuid4().hex}.yaml")
    try:
        with staged.open("x", encoding="utf-8", newline="\n") as handle:
            yaml.safe_dump(catalog, handle, sort_keys=False, allow_unicode=True)
        load_catalog(staged)
        os.replace(staged, output)
    finally:
        staged.unlink(missing_ok=True)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", required=True, help="Module ID under cicd/modules")
    args = parser.parse_args()
    try:
        output = export_table_definitions(Path(__file__).resolve().parents[1], args.module)
    except TableExportError as error:
        parser.exit(1, f"Table metadata export failed; catalog unchanged: {error}\n")
    except FabricAPIError:
        # Fabric CLI diagnostics can contain remote payloads; report only the failed stage.
        parser.exit(1, "Table metadata export failed; catalog unchanged. Fabric discovery failed; check CLI authentication and workspace/Lakehouse listing permissions.\n")
    except yaml.YAMLError:
        parser.exit(1, "Table metadata export failed; catalog unchanged. Invalid YAML in the source configuration or catalog.\n")
    except OSError:
        parser.exit(1, "Table metadata export failed; catalog unchanged. Cannot read source configuration or write the catalog; check paths and filesystem permissions.\n")
    except ValueError:
        parser.exit(1, "Table metadata export failed; catalog unchanged. Catalog validation failed; check schema, table/column names and type definitions.\n")
    print(f"Validated table definitions: {output}")


if __name__ == "__main__":
    main()
