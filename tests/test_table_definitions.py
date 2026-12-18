import copy
import contextlib
import io
import json
import re
import shutil
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

import yaml

from cicd.release.table_definitions import apply_tables, compose_catalogs, load_catalog


ROOT = Path(__file__).resolve().parents[1]


class FakeType:
    def __init__(self, value):
        self.value = value

    def jsonValue(self):
        return self.value

    def simpleString(self):
        return str(self.value)


def field(name, value):
    return SimpleNamespace(name=name, dataType=FakeType(value))


class FakeSpark:
    def __init__(self, tables=None, types=None):
        self.tables = tables or {}
        self.types = {"string": "string", "int": "integer", "bigint": "long"}
        self.types.update(types or {})
        self.statements = []
        self.catalog = SimpleNamespace(tableExists=lambda name: name in self.tables)

    def table(self, name):
        return SimpleNamespace(schema=SimpleNamespace(fields=self.tables[name]))

    def sql(self, sql):
        self.statements.append(sql)
        match = re.fullmatch(r"SELECT CAST\(NULL AS (.+)\) AS `_fos_type`", sql)
        if match:
            ddl = match[1]
            if ddl not in self.types:
                raise ValueError(f"Spark rejected type: {ddl}")
            return SimpleNamespace(
                schema=SimpleNamespace(fields=[field("_fos_type", self.types[ddl])])
            )
        return None

    @property
    def writes(self):
        return [s for s in self.statements if not s.startswith("SELECT ")]


class TableDefinitionsTests(unittest.TestCase):
    def setUp(self):
        self.root = ROOT / (".table-catalog-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.document = {
            "schema_version": 1,
            "lakehouse": "FOS_Lakehouse",
            "tables": [{
                "schema": "core",
                "name": "workspaces",
                "columns": [{"name": "id", "type": "string"}],
            }],
        }

    def tearDown(self):
        shutil.rmtree(self.root)

    def source(self, document=None, name="source.yaml"):
        path = self.root / name
        path.write_text(yaml.safe_dump(document or self.document), encoding="utf-8")
        return path

    def compiled(self, document=None):
        doc = copy.deepcopy(document or self.document)
        for table in doc["tables"]:
            table.setdefault("module", "core")
        path = self.root / "compiled.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def test_composition_deduplicates_identical_inputs_and_preserves_order(self):
        self.document["tables"][0]["columns"].append(
            {"name": "extendedProperties.Region", "type": "array<struct<`a b`:decimal(10,2)>>"}
        )
        source = self.source()
        actual = compose_catalogs(iter([("core", source), ("core", source)]))
        self.assertEqual(len(actual["tables"]), 1)
        self.assertEqual(actual["tables"][0]["columns"], self.document["tables"][0]["columns"])
        self.assertEqual(actual["tables"][0]["module"], "core")
        json.dumps(actual)

    def test_duplicate_tables_columns_and_ownership_are_rejected_case_insensitively(self):
        for part in ("tables", "columns"):
            with self.subTest(part=part):
                document = copy.deepcopy(self.document)
                items = document["tables"] if part == "tables" else document["tables"][0]["columns"]
                duplicate = copy.deepcopy(items[0])
                duplicate["name"] = duplicate["name"].upper()
                items.append(duplicate)
                with self.assertRaisesRegex(ValueError, "Duplicate"):
                    load_catalog(self.source(document))
        source = self.source()
        with self.assertRaisesRegex(ValueError, "ownership"):
            compose_catalogs([("core", source), ("admin-monitoring", source)])

    def test_conflicting_catalogs_for_same_module_are_rejected(self):
        first = self.source()
        changed = copy.deepcopy(self.document)
        changed["tables"][0]["columns"][0]["type"] = "int"
        second = self.source(changed, "other.yaml")
        with self.assertRaisesRegex(ValueError, "Conflicting catalogs"):
            compose_catalogs([("core", first), ("core", second)])

    def test_missing_structure_and_unsafe_inputs_are_rejected(self):
        cases = []
        for key in ("schema_version", "lakehouse", "tables"):
            doc = copy.deepcopy(self.document)
            del doc[key]
            cases.append(doc)
        for key, value in (("columns", []), ("name", "a;DROP TABLE x"), ("schema", "other;DROP SCHEMA x")):
            doc = copy.deepcopy(self.document)
            doc["tables"][0][key] = value
            cases.append(doc)
        for ddl in ("string); DROP TABLE x", "struct<a:string", "array<>", "string NOT NULL",
                    "struct<a:string,A:int>", "string -- comment", ""):
            doc = copy.deepcopy(self.document)
            doc["tables"][0]["columns"][0]["type"] = ddl
            cases.append(doc)
        for doc in cases:
            with self.subTest(document=doc):
                with self.assertRaises(ValueError):
                    load_catalog(self.source(doc))

    def test_duplicate_yaml_and_json_keys_are_rejected(self):
        path = self.source()
        path.write_text(path.read_text(encoding="utf-8") + "\nlakehouse: FOS_Lakehouse\n",
                        encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate YAML key"):
            load_catalog(path)
        path = self.compiled()
        path.write_text(path.read_text(encoding="utf-8").replace(
            '"schema_version": 1', '"schema_version": 1, "schema_version": 1'), encoding="utf-8")
        spark = FakeSpark()
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            apply_tables(spark, path, "core")
        self.assertEqual(spark.writes, [])

    def test_create_add_and_noop_preserve_unmanaged_columns(self):
        path = self.compiled()
        target = "`FOS_Lakehouse`.`core`.`workspaces`"
        spark = FakeSpark()
        apply_tables(spark, path, "core")
        self.assertEqual(spark.writes, [
            "CREATE SCHEMA IF NOT EXISTS `FOS_Lakehouse`.`core`",
            f"CREATE TABLE IF NOT EXISTS {target} (`id` string) USING DELTA",
        ])
        spark = FakeSpark({target: [field("unmanaged", "integer")]})
        apply_tables(spark, path, "core")
        self.assertEqual(spark.writes, [f"ALTER TABLE {target} ADD COLUMNS (`id` string)"])
        spark = FakeSpark({target: [field("ID", "string"), field("unmanaged", "integer")]})
        apply_tables(spark, path, "core")
        self.assertEqual(spark.writes, [])

    def test_future_module_schema_and_operator_summary(self):
        self.document["tables"][0].update(schema="future_cost", module="future-module")
        path = self.compiled()
        target = "`FOS_Lakehouse`.`future_cost`.`workspaces`"
        for tables, message, summary in (
            ({}, f"Created table {target}", "1 tables created, 0 columns added, 0 tables unchanged"),
            ({target: [field("other", "integer")]}, f"Added columns to {target}: id",
             "0 tables created, 1 columns added, 0 tables unchanged"),
            ({target: [field("id", "string")]}, "", "0 tables created, 0 columns added, 1 tables unchanged (no-op)"),
        ):
            with self.subTest(summary=summary):
                spark = FakeSpark(tables)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    apply_tables(spark, path, "future-module")
                self.assertIn(message, output.getvalue())
                self.assertIn(f"Table catalog [future-module]: {summary}", output.getvalue())
        del self.document["tables"][0]["module"]
        self.assertEqual(load_catalog(self.source())["tables"][0]["schema"], "future_cost")

    def test_all_tables_and_types_preflight_before_writes(self):
        self.document["tables"].append({
            "schema": "adm", "name": "later",
            "columns": [{"name": "value", "type": "bigint"}],
        })
        target = "`FOS_Lakehouse`.`adm`.`later`"
        spark = FakeSpark({target: [field("value", "string")]})
        with self.assertRaisesRegex(ValueError, "Incompatible type.*value"):
            apply_tables(spark, self.compiled(), "core")
        self.assertEqual(spark.writes, [])
        self.document["tables"][1]["columns"][0]["type"] = "not_a_spark_type"
        spark = FakeSpark()
        with self.assertRaisesRegex(ValueError, "Spark rejected type"):
            apply_tables(spark, self.compiled(), "core")
        self.assertEqual(spark.writes, [])

    def test_nested_nullability_metadata_and_field_case_are_compatible(self):
        ddl = "array<struct<name:string>>"
        expected = {"type": "array", "containsNull": True, "elementType": {
            "type": "struct", "fields": [{
                "name": "name", "type": "string", "nullable": True, "metadata": {},
            }],
        }}
        existing = copy.deepcopy(expected)
        existing["containsNull"] = False
        nested = existing["elementType"]["fields"][0]
        nested.update(name="NAME", nullable=False, metadata={"comment": "existing"})
        self.document["tables"][0]["columns"][0]["type"] = ddl
        target = "`FOS_Lakehouse`.`core`.`workspaces`"
        spark = FakeSpark({target: [field("id", existing)]}, {ddl: expected})
        apply_tables(spark, self.compiled(), "core")
        self.assertEqual(spark.writes, [])
        nested["type"] = "integer"
        spark = FakeSpark({target: [field("id", existing)]}, {ddl: expected})
        with self.assertRaisesRegex(ValueError, "Incompatible type"):
            apply_tables(spark, self.compiled(), "core")
        self.assertEqual(spark.writes, [])

    def test_missing_module_legacy_migration_and_other_module_isolation(self):
        path = self.compiled()
        spark = FakeSpark()
        with self.assertRaisesRegex(ValueError, "No tables"):
            apply_tables(spark, path, "admin-monitoring")
        spark = FakeSpark({"`FOS_Lakehouse`.`adm`.`workspaces`": [field("id", "string")]})
        with self.assertRaisesRegex(ValueError, "Migration required"):
            apply_tables(spark, path, "core")
        self.assertEqual(spark.writes, [])
        self.document["tables"].append({
            "module": "admin-monitoring", "schema": "adm", "name": "other",
            "columns": [{"name": "bad", "type": "not_a_spark_type"}],
        })
        spark = FakeSpark()
        apply_tables(spark, self.compiled(), "core")
        self.assertFalse(any("other" in statement for statement in spark.statements))

if __name__ == "__main__":
    unittest.main()
