"""Integrity checks of the optional Cost Allocation module as it is stored in this repository.

They run on the real files and do not need Fabric: they catch a semantic model that does not match the
lakehouse tables, a pipeline that does not call the notebook with its parameters, a module that is not
optional, or a module that cannot be composed with the other ones, before anything is deployed.
"""

import collections
import json
import re
import tempfile
import unittest
import uuid
from pathlib import Path

import yaml

from cicd.release.compose_release import compose_release

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE_ID = "cost-allocation"
SRC = REPO_ROOT / "src" / "modules" / MODULE_ID
CONFIG = REPO_ROOT / "config" / "modules" / MODULE_ID
MODEL = SRC / "Cost_Allocation_SM.SemanticModel" / "definition"
INIT_NOTEBOOK = SRC / "Init_Cost_Allocation_Lakehouse_Tables.Notebook" / "notebook-content.ipynb"
LOAD_NOTEBOOK = SRC / "Load_Cost_Allocation.Notebook" / "notebook-content.ipynb"
PIPELINE = SRC / "Load_Cost_Allocation_E2E.DataPipeline" / "pipeline-content.json"

GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
EMPTY_GUID = "00000000-0000-0000-0000-000000000000"
DELTA_TO_TMDL = {
    "STRING": "string", "INT": "int64", "BIGINT": "int64", "DOUBLE": "double", "BOOLEAN": "boolean",
    "DATE": "dateTime", "TIMESTAMP": "dateTime",
}


def code_cells(path):
    notebook = json.loads(path.read_text(encoding="utf-8"))
    return ["".join(cell["source"]) for cell in notebook["cells"] if cell["cell_type"] == "code"]


def lakehouse_tables():
    """{table: {column: delta type}} defined by the TABLES dictionary of the initialization notebook."""
    source = next(cell for cell in code_cells(INIT_NOTEBOOK) if "TABLES = {" in cell)
    namespace = {}
    exec(source, namespace)
    return {table: dict(columns) for table, columns in namespace["TABLES"].items()}


def parameter_cell(path):
    notebook = json.loads(path.read_text(encoding="utf-8"))
    cell = next(c for c in notebook["cells"] if "parameters" in c.get("metadata", {}).get("tags", []))
    namespace = {}
    exec("".join(cell["source"]), namespace)
    return {k: v for k, v in namespace.items() if not k.startswith("__")}


def split_blocks(text):
    """Objects of a TMDL table (column, measure, ...): the description lines belong to the object that follows them."""
    blocks, current, docs = [], None, []
    for line in text.splitlines():
        if line.startswith("\t///"):
            docs.append(line)
        elif re.match(r"\t(?:column|measure|hierarchy|partition|annotation) ", line):
            if current is not None:
                blocks.append("\n".join(current))
            current, docs = docs + [line], []
        elif current is not None:
            current.append(line)
    if current is not None:
        blocks.append("\n".join(current))
    return blocks


def parse_tmdl_tables():
    """{table: {"entity", "schema", "columns": {name: {"type", "source", "sort"}}, "measures": {name: text}}}"""
    tables = {}
    for path in sorted((MODEL / "tables").glob("*.tmdl")):
        text = path.read_text(encoding="utf-8")
        name = re.search(r"^table (\S+)", text, re.M).group(1)
        table = {
            "entity": re.search(r"entityName: (\S+)", text).group(1),
            "schema": re.search(r"schemaName: (\S+)", text).group(1),
            "mode": re.search(r"mode: (\S+)", text).group(1),
            "columns": {},
            "measures": {},
        }
        for block in split_blocks(text):
            head = next(line for line in block.splitlines() if not line.startswith("\t///"))
            if head.startswith("\tcolumn "):
                column = re.match(r"\tcolumn '?([^'\n]+?)'?\s*$", head).group(1)
                table["columns"][column] = {
                    "type": re.search(r"dataType: (\w+)", block).group(1),
                    "source": re.search(r"sourceColumn: (\S+)", block).group(1),
                    "sort": (re.search(r"sortByColumn: '?([^'\n]+?)'?\s*$", block, re.M) or [None, None])[1],
                    "hidden": "\t\tisHidden" in block,
                }
            elif head.startswith("\tmeasure "):
                measure = re.match(r"\tmeasure '?([^'=]+?)'?\s*=", head).group(1)
                table["measures"][measure] = block
        tables[name] = table
    return tables


def dax_references(measure_text):
    """(table, column-or-measure) pairs and bare [measure] references of a measure, string literals removed."""
    lines = [
        line for line in measure_text.splitlines()
        if not line.strip().startswith(("///", "lineageTag", "displayFolder", "formatString:", "isHidden", "description"))
    ]
    text = "\n".join(lines)
    text = re.sub(r'"(?:[^"]|"")*"', '""', text)
    qualified = [(m.group(1) or m.group(2), m.group(3)) for m in re.finditer(r"(?:'([^']+)'|\b([A-Za-z_]\w*))\[([^\]]+)\]", text)]
    bare = re.findall(r"(?<![\w'\]])\[([^\]]+)\]", text)
    return qualified, bare


class CostAllocationModuleTests(unittest.TestCase):
    def test_definition_files_are_valid_json(self):
        for path in sorted(SRC.rglob("*")):
            if path.is_file() and (path.suffix in (".json", ".ipynb", ".pbism") or path.name == ".platform"):
                with self.subTest(path=path.relative_to(SRC).as_posix()):
                    json.loads(path.read_text(encoding="utf-8"))

    def test_the_module_is_optional_and_depends_on_the_two_modules_it_reads(self):
        release = yaml.safe_load((REPO_ROOT / "config" / "release.yaml").read_text(encoding="utf-8"))
        modules = {m["id"]: m for m in release["modules"]}
        self.assertIs(modules[MODULE_ID]["enabled"], False)
        manifest = yaml.safe_load((CONFIG / "module.yaml").read_text(encoding="utf-8"))
        self.assertEqual(manifest["id"], MODULE_ID)
        self.assertEqual(sorted(manifest["dependencies"]), ["admin-monitoring", "cost-analysis"])
        for dependency in manifest["dependencies"]:
            self.assertLess(modules[dependency]["order"], modules[MODULE_ID]["order"])
        version = json.loads((REPO_ROOT / "data" / "modules" / MODULE_ID / "current_cost_allocation_version.json").read_text(encoding="utf-8"))
        self.assertEqual(version["current_cost_allocation_version"], manifest["version"])
        self.assertEqual(
            f'{version["major_version"]}.{version["minor_version"]}.{version["build_version"]}', manifest["version"]
        )

    def test_the_default_release_excludes_the_module_and_a_selection_adds_its_dependencies(self):
        with tempfile.TemporaryDirectory() as folder:
            default = compose_release(REPO_ROOT, Path(folder) / "default")
            self.assertNotIn(MODULE_ID, default["modules"])
            self.assertFalse((Path(folder) / "default" / "src" / "Load_Cost_Allocation.Notebook").exists())

            selected = compose_release(REPO_ROOT, Path(folder) / "selected", selected_modules=[MODULE_ID])
            self.assertEqual(selected["modules"], ["admin-monitoring", "cost-analysis", MODULE_ID])
            output = Path(folder) / "selected"
            for item in ("Init_Cost_Allocation_Lakehouse_Tables.Notebook", "Load_Cost_Allocation.Notebook",
                         "Load_Cost_Allocation_E2E.DataPipeline", "Cost_Allocation_SM.SemanticModel"):
                self.assertTrue((output / "src" / item).is_dir(), item)
            composed = yaml.safe_load((output / "config" / "deployment_config.yaml").read_text(encoding="utf-8"))
            self.assertIn("allocation", composed["lakehouse_schemas"]["FOS_Lakehouse.Lakehouse"])
            self.assertEqual(composed["semantic_model_lakehouses"]["Cost_Allocation_SM.SemanticModel"], "FOS_Lakehouse.Lakehouse")
            jobs = [job["item"] for job in composed["post_deployment"]["jobs"]]
            self.assertIn("Init_Cost_Allocation_Lakehouse_Tables.Notebook", jobs)
            self.assertIn("Cost Allocation", [folder_["name"] for folder_ in composed["folders"]])

    def test_deployment_order_covers_every_item_with_its_deterministic_id(self):
        order = json.loads((CONFIG / "deployment_order.json").read_text(encoding="utf-8"))
        ids = {entry["name"]: entry["fos_id"] for entry in order}
        for name, fos_id in ids.items():
            self.assertEqual(fos_id, str(uuid.uuid3(uuid.NAMESPACE_DNS, "FOS" + name)), name)
        items = {p.name for p in SRC.iterdir() if p.is_dir()}
        self.assertEqual(items - set(ids), set())
        deployment = yaml.safe_load((CONFIG / "deployment_config.yaml").read_text(encoding="utf-8"))

        def folder_items(folders):
            for folder in folders:
                yield from folder.get("items", [])
                yield from folder_items(folder.get("folders", []))

        self.assertEqual(set(folder_items(deployment["folders"])), items)
        exporter = yaml.safe_load((REPO_ROOT / "cicd" / "modules" / MODULE_ID / "item_src_config.yaml").read_text(encoding="utf-8"))
        self.assertIn("workspace", exporter)
        self.assertEqual(set(exporter["items"]), items | {"FOS_Lakehouse.Lakehouse"})

    def test_notebooks_use_the_fos_lakehouse_and_the_allocation_schema(self):
        order = {e["name"]: e["fos_id"] for e in json.loads((CONFIG / "deployment_order.json").read_text(encoding="utf-8"))}
        for path in (INIT_NOTEBOOK, LOAD_NOTEBOOK):
            notebook = json.loads(path.read_text(encoding="utf-8"))
            lakehouse = notebook["metadata"]["dependencies"]["lakehouse"]
            with self.subTest(path=path.parent.name):
                self.assertEqual(lakehouse["default_lakehouse"], order["FOS_Lakehouse.Lakehouse"])
                self.assertEqual(lakehouse["default_lakehouse_workspace_id"], order["FOS.Workspace"])
                self.assertEqual(lakehouse["default_lakehouse_name"], "FOS_Lakehouse")

    def test_the_load_never_writes_to_the_tables_of_the_other_modules(self):
        sql = "\n".join(code_cells(LOAD_NOTEBOOK) + code_cells(INIT_NOTEBOOK))
        writes = re.findall(
            r"\b(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE|MERGE\s+INTO|DROP\s+TABLE|TRUNCATE\s+TABLE|ALTER\s+TABLE|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?)\s+((?:FOS_Lakehouse\.)?(?:adm|cost|capacity_metrics|staging|config)\.\w+)",
            sql, flags=re.I,
        )
        self.assertEqual(writes, [])
        self.assertEqual(re.findall(r"""Tables/(?!allocation/)[^"']*""", sql), [])

    def test_no_identifier_of_a_tenant_is_hard_coded(self):
        known = {entry["fos_id"] for entry in json.loads((CONFIG / "deployment_order.json").read_text(encoding="utf-8"))}
        for path in (INIT_NOTEBOOK, LOAD_NOTEBOOK):
            for index, source in enumerate(code_cells(path)):
                with self.subTest(path=path.parent.name, cell=index):
                    self.assertEqual(sorted(set(GUID.findall(source)) - known), [])
        text = PIPELINE.read_text(encoding="utf-8")
        self.assertEqual(sorted(set(GUID.findall(text)) - known), [])
        self.assertEqual(GUID.findall((MODEL / "expressions.tmdl").read_text(encoding="utf-8")).count(EMPTY_GUID), 1)

    def test_the_pipeline_calls_the_load_notebook_with_its_parameters(self):
        order = {e["name"]: e["fos_id"] for e in json.loads((CONFIG / "deployment_order.json").read_text(encoding="utf-8"))}
        pipeline = json.loads(PIPELINE.read_text(encoding="utf-8"))["properties"]
        activity = pipeline["activities"][0]
        self.assertEqual(activity["type"], "TridentNotebook")
        self.assertEqual(activity["typeProperties"]["notebookId"], order["Load_Cost_Allocation.Notebook"])
        self.assertEqual(activity["typeProperties"]["workspaceId"], order["FOS.Workspace"])

        notebook_parameters = parameter_cell(LOAD_NOTEBOOK)
        passed = activity["typeProperties"]["parameters"]
        self.assertEqual(set(passed), set(notebook_parameters))
        types = {int: "int", bool: "bool"}
        for name, value in notebook_parameters.items():
            with self.subTest(parameter=name):
                self.assertEqual(passed[name]["type"], types[type(value)])
                self.assertEqual(passed[name]["value"]["value"], f"@pipeline().parameters.{name}")
                self.assertEqual(pipeline["parameters"][name]["type"], types[type(value)])
                self.assertEqual(pipeline["parameters"][name]["defaultValue"], value)

    def test_semantic_model_reads_the_output_tables_of_the_lakehouse_and_nothing_else(self):
        lakehouse = lakehouse_tables()
        model = parse_tmdl_tables()
        entities = {table["entity"] for table in model.values()}
        self.assertEqual(entities - set(lakehouse), set())
        outputs = {name for name in lakehouse if not name.startswith("config_")}
        self.assertEqual(entities, outputs, "the model reads every output table and never a config table")
        for name, table in model.items():
            with self.subTest(table=name):
                self.assertEqual((table["schema"], table["mode"]), ("allocation", "directLake"))
                columns = lakehouse[table["entity"]]
                self.assertEqual({c["source"] for c in table["columns"].values()}, set(columns))
                for column in table["columns"].values():
                    self.assertEqual(column["type"], DELTA_TO_TMDL[columns[column["source"]]], column["source"])
                for column in table["columns"].values():
                    if column["sort"]:
                        self.assertIn(column["sort"], table["columns"])

    def test_model_declares_its_tables_and_valid_relationships(self):
        model = parse_tmdl_tables()
        refs = set(re.findall(r"^ref table (\S+)", (MODEL / "model.tmdl").read_text(encoding="utf-8"), re.M))
        self.assertEqual(refs, set(model))
        relationships = (MODEL / "relationships.tmdl").read_text(encoding="utf-8")
        pairs = re.findall(r"fromColumn: (\S+)\n\ttoColumn: (\S+)", relationships)
        self.assertEqual(len(pairs), len(re.findall(r"^relationship ", relationships, re.M)))
        dimensions = {"calendar", "capacity", "workspace", "item", "cost_pool", "currency"}
        for source, target in pairs:
            with self.subTest(relationship=f"{source} -> {target}"):
                from_table, _, from_column = source.partition(".")
                to_table, _, to_column = target.partition(".")
                self.assertIn(from_column, model[from_table]["columns"])
                self.assertIn(to_column, model[to_table]["columns"])
                self.assertIn(to_table, dimensions, "the one side of a relationship is a dimension")
                self.assertNotIn(from_table, dimensions)

    def test_dax_references_point_to_existing_columns_and_measures(self):
        model = parse_tmdl_tables()
        measures = {name for table in model.values() for name in table["measures"]}
        self.assertGreater(len(measures), 20)
        for table_name, table in model.items():
            for name, text in table["measures"].items():
                qualified, bare = dax_references(text)
                with self.subTest(measure=name):
                    for referenced_table, member in qualified:
                        self.assertIn(referenced_table, model)
                        self.assertIn(member, set(model[referenced_table]["columns"]) | set(model[referenced_table]["measures"]))
                    for member in bare:
                        self.assertIn(member, measures)

    def test_allocated_measures_are_described_as_calculated_not_billed(self):
        model = parse_tmdl_tables()
        item = model["item_allocation_daily"]["measures"]
        self.assertIn("not an Azure bill", item["Allocation Notice"])
        self.assertIn("not an Azure bill", item["Allocated Cost"])
        for name, text in item.items():
            if "displayFolder: Allocated cost (calculated)" in text:
                with self.subTest(measure=name):
                    self.assertIn("///", text, "every allocated measure has a description")
        pool = model["cost_pool_daily"]["measures"]
        self.assertIn("actual cost", pool["Azure Effective Cost"])
        self.assertTrue(all("Allocated" not in name for name in pool if "displayFolder: Azure cost (actual)" in pool[name]))

    def test_money_is_never_added_up_across_currencies_or_repeated_for_the_wrong_split(self):
        model = parse_tmdl_tables()
        amounts = ("AllocatedCost", "IdleShareCost", "EffectiveCost", "BilledCost", "UnallocatedCost")
        for table_name in ("item_allocation_daily", "cost_pool_daily"):
            for name, text in model[table_name]["measures"].items():
                if any(f"SUM({table_name}[{column}])" in text for column in amounts):
                    with self.subTest(measure=name):
                        self.assertIn("Currency Count", text, "a monetary sum is blank when the selection mixes currencies")
                        self.assertIn("Context Is Valid", text, "a monetary sum is blank when a filter cannot apply to its table")
        # the two fact tables share the currency dimension, so that a currency filter applies to both
        relationships = (MODEL / "relationships.tmdl").read_text(encoding="utf-8")
        self.assertIn("fromColumn: item_allocation_daily.BillingCurrency\n\ttoColumn: currency.BillingCurrency", relationships)
        self.assertIn("fromColumn: cost_pool_daily.BillingCurrency\n\ttoColumn: currency.BillingCurrency", relationships)
        status = model["cost_pool_daily"]["measures"]["Reconciliation Status"]
        self.assertIn("Not comparable", status)

    def test_time_intelligence_does_not_need_a_contiguous_selection(self):
        item = parse_tmdl_tables()["item_allocation_daily"]["measures"]
        self.assertNotIn("DATEADD(", item["Allocated Cost Previous Month"])
        self.assertIn("TREATAS(", item["Allocated Cost Previous Month"])

    def test_comparisons_never_mix_currencies_or_read_a_blank_as_zero(self):
        model = parse_tmdl_tables()
        item, pool = model["item_allocation_daily"]["measures"], model["cost_pool_daily"]["measures"]

        def expression(block):
            return next(line for line in block.splitlines() if line.startswith("\tmeasure "))

        # a pool is chosen inside CALCULATE: the currencies of the whole selection are checked first
        for name in ("Used Capacity Cost", "Idle Capacity Cost", "Idle Capacity %"):
            with self.subTest(measure=name):
                self.assertTrue(expression(pool[name]).startswith(f"\tmeasure '{name}' = IF([Azure Currency Count] <= 1,"), expression(pool[name]))
        # the earlier period is shown in its own currency, and a change is only computed between two periods of one currency
        self.assertIn("[Allocation Currency Previous Month]", item["Allocated Cost Previous Month"].split("formatStringDefinition")[1])
        mom = item["Allocated Cost MoM %"]
        self.assertIn("[Allocation Currency] = [Allocation Currency Previous Month]", mom)
        self.assertEqual(mom.count("ISBLANK("), 2)
        # a blank amount is not an amount of 0
        self.assertEqual(pool["Item vs Pool Allocation Difference"].count("ISBLANK("), 2)
        # cost without a currency is a currency of its own: only the placeholder of the consumption without cost is left out of the count
        count = expression(item["Allocation Currency Count"])
        self.assertIn('<> "(none)"', count)
        self.assertNotIn("(unknown)", count)
        self.assertIn("(unknown)", item["Currency Warning"])

    def test_the_documentation_covers_every_check_table_measure_and_pool(self):
        docs = REPO_ROOT / "docs" / "modules" / MODULE_ID
        text = {}
        for name in ("README.md", "Methodology.md", "Architecture.md", "Deploy_and_Use.md", "Validation.md", "changelog.md"):
            self.assertTrue((docs / name).is_file(), name)
            text[name] = (docs / name).read_text(encoding="utf-8")
        for name in ("README.md", "Methodology.md", "Deploy_and_Use.md"):
            self.assertIn("not an Azure bill", text[name], name)

        load = "\n".join(code_cells(LOAD_NOTEBOOK))
        checks = re.findall(r"SELECT now\(\), '([A-Z_]+)', '(ERROR|WARN|INFO)'", load)
        checks += re.findall(r'amount_check\(\s*"([A-Z_]+)", "(ERROR|WARN|INFO)"', load)
        self.assertEqual(len(checks), 27)
        self.assertEqual(len({name for name, _severity in checks}), 27, "every check has its own name")
        self.assertEqual(collections.Counter(severity for _name, severity in checks), {"ERROR": 9, "WARN": 16, "INFO": 2})
        for name, _severity in checks:
            self.assertIn(f"`{name}`", text["Validation.md"], name)
        for table in lakehouse_tables():
            self.assertIn(f"`{table}`", text["Architecture.md"], table)
        for pool in re.findall(r'\("([A-Z_]+)", "[^"]+", (?:True|False)', "\n".join(code_cells(INIT_NOTEBOOK))):
            self.assertIn(f"`{pool}`", text["Methodology.md"], pool)
        for table in parse_tmdl_tables().values():
            for name, block in table["measures"].items():
                if "\t\tisHidden" not in block:
                    self.assertIn(f"`{name}`", text["Architecture.md"], name)

    def test_the_database_connection_is_replaced_by_the_deployment(self):
        deploy = json.loads((REPO_ROOT / "scripts" / "Deploy_FOS.ipynb").read_text(encoding="utf-8"))
        source = "".join("".join(cell["source"]) for cell in deploy["cells"])
        pattern = re.search(r"re\.search\(r'(Sql\\\.Database[^']+)'", source).group(1)
        text = (MODEL / "expressions.tmdl").read_text(encoding="utf-8")
        match = re.search(pattern, text)
        self.assertIsNotNone(match, "the deployment finds the connection of the semantic model")
        self.assertIn("<FOS_LAKEHOUSE_SQL_ENDPOINT>", match.group(1))
        self.assertEqual(match.group(2), EMPTY_GUID)


if __name__ == "__main__":
    unittest.main()
