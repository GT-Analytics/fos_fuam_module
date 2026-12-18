import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import yaml

from cicd.export_table_definitions import (
    OneLakeMetadata,
    TableExportError,
    column_type,
    export_table_definitions,
    extract_catalog,
    main,
)
from cicd.release.fabric_api import FabricAPIError


class TableDefinitionsExportTests(unittest.TestCase):
    def setUp(self):
        # Keep test fixtures inside the project, not the host temporary directory.
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        source = self.root / "cicd" / "modules" / "core"
        source.mkdir(parents=True)
        central = self.root / "cicd" / "release"
        central.mkdir()
        (central / "repo_config.yaml").write_text("workspace: 'FOS#fos_core'\n", encoding="utf-8")
        (source / "table_src_config.yaml").write_text(
            "lakehouse: FOS_Lakehouse\nschemas: [core]\n", encoding="utf-8"
        )
        self.output = self.root / "data" / "modules" / "core" / "table_definitions.yaml"
        self.output.parent.mkdir(parents=True)
        self.output.write_text("original catalog", encoding="utf-8")
        self.details = {
            name: {
                "name": name, "schema_name": "core", "catalog_name": "FOS_Lakehouse.Lakehouse",
                "data_source_format": "DELTA", "storage_location": "secret storage path",
                "table_id": "volatile", "updated_at": 123,
                "columns": [
                    {"name": "amount", "position": 1, "type_name": "DECIMAL", "type_precision": 18, "type_scale": 4},
                    {"name": "id", "position": 0, "type_text": None, "type_json": None, "type_name": "STRING"},
                ],
            }
            for name in ("z_table", "a_table")
        }
        self.api = OneLakeMetadata(str(UUID(int=1)), str(UUID(int=2)), Mock())
        self.requests = []

    def get(self, endpoint, params=None):
        self.requests.append((endpoint, copy.deepcopy(params)))
        if endpoint == "schemas":
            if params.get("page_token"):
                return {"schemas": [{"name": "core"}]}
            return {"schemas": [{"name": "outside"}], "next_page_token": "schema-page"}
        if endpoint == "tables":
            self.assertEqual(params["schema_name"], "core")
            if params.get("page_token"):
                return {"tables": [{"name": "a_table"}]}
            return {"tables": [{"name": "z_table"}], "next_page_token": "table-page"}
        return copy.deepcopy(self.details[endpoint.rsplit(".", 1)[-1]])

    def export(self):
        with patch.object(self.api, "get", self.get):
            return export_table_definitions(self.root, "core", api=self.api)

    def test_paginated_export_stable_order_and_metadata_only(self):
        self.export()
        first = self.output.read_bytes()
        document = yaml.safe_load(first)
        self.assertEqual([table["name"] for table in document["tables"]], ["a_table", "z_table"])
        self.assertEqual(document["tables"][0]["columns"], [
            {"name": "id", "type": "string"}, {"name": "amount", "type": "decimal(18,4)"},
        ])
        self.export()
        self.assertEqual(first, self.output.read_bytes())
        self.assertNotIn(b"secret", first)
        self.assertNotIn(b"volatile", first)
        self.assertTrue(all(
            params["max_results"] == 1000 and params["catalog_name"] == "FOS_Lakehouse.Lakehouse"
            for endpoint, params in self.requests if endpoint in {"schemas", "tables"}
        ))
        self.assertTrue(any(params and params.get("page_token") == "table-page" for _, params in self.requests))

    def test_lossless_complex_and_decimal_types(self):
        ddl = "array<struct<displayName:string,id:string,nested:map<string,decimal(28,9)>>>"
        self.assertEqual(column_type({"type_text": ddl}), ddl)
        detailed = {
            "name": "details",
            "type": {"type": "array", "elementType": {"type": "struct", "fields": [
                {"name": "field with ` quote", "type": "string"},
                {"name": "value", "type": "decimal(38,18)"},
                {"name": "values", "type": {"type": "map", "keyType": "string", "valueType": "long"}},
            ]}},
        }
        result = column_type({"type_json": json.dumps(detailed), "type_name": "ARRAY"})
        self.assertEqual(result, "array<struct<`field with `` quote`:string,value:decimal(38,18),values:map<string,long>>>")
        self.details["a_table"]["columns"][0] = {
            "name": "nested", "position": 1, "type_json": json.dumps(detailed),
        }
        self.export()
        document = yaml.safe_load(self.output.read_text(encoding="utf-8"))
        self.assertEqual(document["tables"][0]["columns"][1]["type"], result)

    def test_incomplete_or_unsupported_types_fail_explicitly(self):
        for column in [
            {}, {"type_name": "ARRAY"}, {"type_name": "struct"}, {"type_name": "MAP"},
            {"type_name": "decimal"}, {"type_name": "decimal", "type_precision": 5, "type_scale": 6},
            {"type_json": '{"type":"array"}'}, {"type_json": "not JSON"},
            {"type_text": "array<string"}, {"type_text": "unsupported"},
            {"type_text": "array<decimal>"}, {"type_text": "struct<x:string,X:int>"},
            {"type_text": "decimal(40,2)"}, {"type_text": "string; DROP TABLE x"},
        ]:
            with self.subTest(column=column), self.assertRaises(TableExportError):
                column_type(column)

    def test_missing_and_empty_requested_schema_leave_catalog_untouched(self):
        for schemas in (["missing"], ["core", "missing"]):
            with self.subTest(schemas=schemas), patch.object(self.api, "get", self.get):
                with self.assertRaisesRegex(TableExportError, "missing"):
                    extract_catalog(self.api, "FOS_Lakehouse", schemas)
        with patch.object(self.api, "get", side_effect=[
            {"schemas": [{"name": "core"}]}, {"tables": []},
        ]):
            with self.assertRaisesRegex(TableExportError, "empty"):
                export_table_definitions(self.root, "core", api=self.api)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "original catalog")

    def test_repeated_pagination_token_is_rejected(self):
        for endpoint, key in [("schemas", "schemas"), ("tables", "tables")]:
            with self.subTest(endpoint=endpoint), patch.object(
                self.api, "get", return_value={key: [], "next_page_token": "same"},
            ):
                with self.assertRaisesRegex(TableExportError, "repeated"):
                    self.api.list(endpoint, key, {})

    def test_duplicate_tables_and_columns_are_rejected_without_overwrite(self):
        for mutation in ("table", "column", "position"):
            with self.subTest(mutation=mutation):
                original = copy.deepcopy(self.details)
                if mutation == "column":
                    self.details["a_table"]["columns"][1]["name"] = "AMOUNT"
                elif mutation == "position":
                    self.details["a_table"]["columns"][1]["position"] = 1

                def get(endpoint, params=None):
                    page = self.get(endpoint, params)
                    if mutation == "table" and endpoint == "tables" and params.get("page_token"):
                        page["tables"] = [{"name": "Z_TABLE"}]
                    return page

                with patch.object(self.api, "get", get), self.assertRaisesRegex(TableExportError, "Duplicate|duplicate"):
                    export_table_definitions(self.root, "core", api=self.api)
                self.details = original
                self.assertEqual(self.output.read_text(encoding="utf-8"), "original catalog")

    def test_late_metadata_failure_and_validation_failure_preserve_catalog(self):
        self.details["a_table"]["columns"][0]["type_name"] = "ARRAY"
        with self.assertRaises(TableExportError):
            self.export()
        self.assertEqual(self.output.read_text(encoding="utf-8"), "original catalog")
        self.details["a_table"]["columns"][0]["type_name"] = "DECIMAL"
        with patch("cicd.export_table_definitions.load_catalog", side_effect=ValueError("validation failed")):
            with self.assertRaisesRegex(ValueError, "validation failed"):
                self.export()
        self.assertEqual(self.output.read_text(encoding="utf-8"), "original catalog")
        self.assertEqual(list(self.output.parent.glob(".table_definitions-*")), [])

    def test_unsafe_module_ids_rejected_before_io(self):
        for module_id in ("../core", "..\\core", "Core", "core/x", "core\n", "a;echo", ""):
            with self.subTest(module_id=module_id), self.assertRaisesRegex(TableExportError, "kebab-case"):
                export_table_definitions(self.root, module_id)

    def test_discovery_uses_paginated_fabric_wrapper_and_exact_matches(self):
        workspace, lakehouse = str(UUID(int=10)), str(UUID(int=11))
        with patch("cicd.release.fabric_api.fabric_api", side_effect=[
            {"status_code": 200, "text": {"value": [{"displayName": "FOS", "id": str(UUID(int=99))}], "continuationToken": "w"}},
            {"status_code": 200, "text": {"value": [{"displayName": "FOS#fos_core", "id": workspace}]}},
            {"status_code": 200, "text": {"value": [], "continuationToken": "i"}},
            {"status_code": 200, "text": {"value": [{"displayName": "FOS_Lakehouse", "id": lakehouse}]}},
        ]) as fabric, patch("cicd.export_table_definitions.storage_credential"), patch.object(
            OneLakeMetadata, "get", side_effect=self.get,
        ):
            export_table_definitions(self.root, "core")
        self.assertEqual(fabric.call_args_list[1].kwargs["params"]["continuationToken"], "w")
        self.assertEqual(fabric.call_args_list[3].kwargs["params"], {"type": "Lakehouse", "continuationToken": "i"})
        self.assertTrue(all(call.args[0] in {"workspaces", f"workspaces/{workspace}/items"} for call in fabric.call_args_list))

    def test_ambiguous_workspace_is_rejected(self):
        records = [{"displayName": "FOS#fos_core", "id": str(UUID(int=i))} for i in (1, 2)]
        with patch("cicd.export_table_definitions.list_records", return_value=records):
            with self.assertRaisesRegex(TableExportError, "exactly one workspace"):
                export_table_definitions(self.root, "core")
        self.assertEqual(self.output.read_text(encoding="utf-8"), "original catalog")

    def test_onelake_get_uses_storage_token_and_get_only(self):
        credential = Mock()
        credential.get_token.return_value.token = "do-not-export"
        api = OneLakeMetadata(str(UUID(int=1)), str(UUID(int=2)), credential)
        response = Mock()
        response.read.return_value = b'{"schemas":[]}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch("cicd.export_table_definitions.urlopen", return_value=response) as opening:
            self.assertEqual(api.get("schemas", {"catalog_name": "FOS_Lakehouse.Lakehouse"}), {"schemas": []})
        credential.get_token.assert_called_once_with("https://storage.azure.com/.default")
        request = opening.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertTrue(request.full_url.startswith("https://onelake.table.fabric.microsoft.com/delta/"))

    def test_main_reports_sanitized_export_reason_without_raw_provider_payloads(self):
        for error, expected in [
            (TableExportError("Requested schema 'core' is empty."), "Requested schema 'core' is empty."),
            (FabricAPIError("workspaces: raw-secret-cli-payload"), "Fabric discovery failed"),
            (ValueError("raw-secret-validation-payload"), "Catalog validation failed"),
            (OSError("raw-secret-filesystem-payload"), "check paths and filesystem permissions"),
            (yaml.YAMLError("raw-secret-yaml-payload"), "Invalid YAML"),
        ]:
            with self.subTest(error=type(error).__name__):
                stderr = io.StringIO()
                with patch("sys.argv", ["export_table_definitions", "--module", "core"]), patch(
                    "cicd.export_table_definitions.export_table_definitions", side_effect=error,
                ), redirect_stderr(stderr), self.assertRaises(SystemExit) as exited:
                    main()
                self.assertEqual(exited.exception.code, 1)
                self.assertIn(expected, stderr.getvalue())
                self.assertIn("catalog unchanged", stderr.getvalue())
                self.assertNotIn("raw-secret", stderr.getvalue())

    def test_credential_azure_errors_are_sanitized_but_unexpected_errors_propagate(self):
        from azure.core.exceptions import AzureError

        for error, expected in [
            (AzureError("raw-secret-token-payload"), TableExportError),
            (RuntimeError("unexpected programming error"), RuntimeError),
        ]:
            with self.subTest(error=type(error).__name__):
                self.api.credential.get_token.side_effect = error
                with self.assertRaises(expected) as raised:
                    self.api.get("schemas")
                if expected is TableExportError:
                    self.assertIn("Cannot obtain a Storage token", str(raised.exception))
                    self.assertNotIn("raw-secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
