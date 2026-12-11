"""Integrity checks of the Cost Analysis module as it is stored in this repository.

They run on the real files, so they catch a bad upstream synchronization (missing schema,
leftover upstream names, broken ids, a report that points to model objects that do not exist)
before it is deployed. They do not need the upstream repository.
"""

import json
import re
import unittest
from pathlib import Path

import yaml

from cicd.upstream import sync_upstream as sync

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE_ID = "cost-analysis"
SRC = REPO_ROOT / "src" / "modules" / MODULE_ID
CONFIG = REPO_ROOT / "config" / "modules" / MODULE_ID
MODEL = SRC / "Cost_Analysis_Core_SM.SemanticModel" / "definition"
REPORT = SRC / "Cost_Analysis_Core_Report.Report" / "definition"

URL = re.compile(r"""https?://[^\s"'<>)\]\\]+""")
GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def source_files():
    for path in sorted(SRC.rglob("*")):
        if path.is_file() and path.suffix.lower() not in (".png", ".jpg"):
            yield path


def tmdl_objects():
    """{table: (columns, measures)} read from the TMDL table files."""
    tables = {}
    for path in sorted((MODEL / "tables").glob("*.tmdl")):
        text = path.read_text(encoding="utf-8")
        name = re.search(r"^table (\S+)", text, re.M).group(1)
        columns = set(re.findall(r"^\tcolumn '?([^'\n=]+?)'?\s*(?:=.*)?$", text, re.M))
        measures = set(re.findall(r"^\tmeasure '?([^'=\n]+?)'?\s*=", text, re.M))
        tables[name] = (columns, measures)
    return tables


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


class CostAnalysisModuleTests(unittest.TestCase):
    def test_definition_files_are_valid_json(self):
        for path in source_files():
            if path.suffix.lower() in (".json", ".ipynb", ".pbir") or path.name == ".platform":
                with self.subTest(path=path.relative_to(SRC).as_posix()):
                    json.loads(path.read_text(encoding="utf-8"))

    def test_no_upstream_names_or_schema_are_left(self):
        hex_glued = re.compile(r"(?<![0-9a-fA-F])fca(?![0-9a-fA-F])")
        for path in source_files():
            text = URL.sub("", path.read_text(encoding="utf-8"))
            relative = path.relative_to(SRC).as_posix()
            with self.subTest(path=relative):
                self.assertNotIn("FCA", text)
                self.assertIsNone(hex_glued.search(text))
                self.assertNotIn("FUAM_Lakehouse", text)
                if path.suffix == ".tmdl":
                    self.assertNotIn("[dbo]", text)
                    self.assertIsNone(re.search(r"schemaName:\s*dbo", text))

    def test_notebooks_use_the_fos_lakehouse_and_schema_qualified_delta_paths(self):
        order = {e["name"]: e["fos_id"] for e in json.loads((CONFIG / "deployment_order.json").read_text(encoding="utf-8"))}
        for path in sorted(SRC.glob("*.Notebook/notebook-content.ipynb")):
            notebook = json.loads(path.read_text(encoding="utf-8"))
            code = "\n".join("".join(c.get("source", [])) for c in notebook["cells"] if c["cell_type"] == "code")
            with self.subTest(path=path.parent.name):
                self.assertEqual(re.findall(r"""["']Tables/(?!cost/)[^"']*["']""", code), [])
                lakehouse = notebook["metadata"]["dependencies"]["lakehouse"]
                self.assertEqual(lakehouse["default_lakehouse"], order["FOS_Lakehouse.Lakehouse"])
                self.assertEqual(lakehouse["default_lakehouse_workspace_id"], order["FOS.Workspace"])
                self.assertEqual(lakehouse["default_lakehouse_name"], "FOS_Lakehouse")

    def test_pipelines_only_reference_fos_ids(self):
        known = {e["fos_id"] for e in json.loads((CONFIG / "deployment_order.json").read_text(encoding="utf-8"))}
        # The Load Quota pipeline builds its ARM requests from a template; this fixed id is the token it
        # replaces with the real subscription id at run time. It is not a reference to any item.
        placeholders = {"f931e557-a3a4-4063-9f34-064e7a936e90"}
        for path in sorted(SRC.glob("*.DataPipeline/pipeline-content.json")):
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.parent.name):
                self.assertEqual(sorted(set(GUID.findall(text)) - known - placeholders), [])

    def test_every_deployable_item_is_listed_in_deployment_order(self):
        order = {e["name"] for e in json.loads((CONFIG / "deployment_order.json").read_text(encoding="utf-8"))}
        items = {p.name for p in SRC.iterdir() if p.is_dir()}
        self.assertEqual(items - order, set())

    def test_semantic_model_tables_and_relationships_are_consistent(self):
        tables = tmdl_objects()
        refs = set(re.findall(r"^ref table (\S+)", (MODEL / "model.tmdl").read_text(encoding="utf-8"), re.M))
        self.assertEqual(refs, set(tables))
        relationships = (MODEL / "relationships.tmdl").read_text(encoding="utf-8")
        columns = re.findall(r"(?:from|to)Column: (.+)", relationships)
        self.assertGreater(len(columns), 4)
        for reference in columns:
            table, _, column = reference.strip().partition(".")
            with self.subTest(reference=reference.strip()):
                self.assertIn(table, tables)
                self.assertIn(column.strip("'"), tables[table][0])

    def test_report_pages_and_field_bindings_match_the_semantic_model(self):
        tables = tmdl_objects()
        pages = json.loads((REPORT / "pages" / "pages.json").read_text(encoding="utf-8"))
        page_dirs = {p.name for p in (REPORT / "pages").iterdir() if p.is_dir()}
        self.assertEqual(set(pages["pageOrder"]), page_dirs)
        self.assertIn(pages["activePageName"], page_dirs)
        bookmarks = json.loads((REPORT / "bookmarks" / "bookmarks.json").read_text(encoding="utf-8"))
        bookmark_ids = {
            item["name"] for item in bookmarks.get("items", [])
        } | {c for item in bookmarks.get("items", []) for c in item.get("children", [])}

        checked = 0
        all_measures = set().union(*(measures for _columns, measures in tables.values()))
        for path in sorted(REPORT.rglob("visual.json")):
            visual = json.loads(path.read_text(encoding="utf-8"))
            relative = path.relative_to(REPORT).as_posix()
            for node in walk(visual):
                for kind in ("Column", "Measure"):
                    field = node.get(kind)
                    if not isinstance(field, dict):
                        continue
                    source = field.get("Expression", {}).get("SourceRef", {})
                    if "Entity" not in source or "Property" not in field:
                        continue
                    checked += 1
                    entity, prop = source["Entity"], field["Property"]
                    with self.subTest(visual=relative, field=f"{entity}[{prop}]"):
                        self.assertIn(entity, tables)
                        if kind == "Column":
                            self.assertIn(prop, tables[entity][0])
                        else:
                            # measure names are unique in the whole model and DAX resolves them
                            # whichever table the report names (the report is authored upstream)
                            self.assertIn(prop, all_measures)
                literal = node.get("Literal", {}).get("Value") if isinstance(node.get("Literal"), dict) else None
                if isinstance(literal, str) and re.fullmatch(r"'[0-9a-f]{20}'", literal):
                    with self.subTest(visual=relative, link=literal):
                        target = literal.strip("'")
                        self.assertTrue(target in page_dirs or target in bookmark_ids)
        self.assertGreater(checked, 100, "the field bindings were not found, the checker needs an update")

    def test_module_matches_the_adapted_upstream_recorded_in_the_lock(self):
        manifest = sync.load_manifest(MODULE_ID, REPO_ROOT)
        lock = sync.load_lock(MODULE_ID, REPO_ROOT)
        self.assertIsNotNone(lock, "run sync_upstream.py apply/lock to create cicd/modules/cost-analysis/upstream.lock.json")
        customized, missing = sync.fos_customizations(manifest, lock, REPO_ROOT)
        declared = {entry["path"] for entry in manifest.get("customizations", [])}
        self.assertEqual(missing, [], "files of the synchronized upstream commit are missing")
        self.assertEqual(
            sorted(set(customized) - declared), [],
            "FOS files differ from the adapted upstream without being declared in upstream.yaml (customizations)",
        )
        self.assertEqual(sorted(declared - set(customized)), [], "declared customizations that no longer differ")

    def test_version_metadata_follows_the_synchronized_upstream(self):
        lock = sync.load_lock(MODULE_ID, REPO_ROOT)
        module = yaml.safe_load((CONFIG / "module.yaml").read_text(encoding="utf-8"))
        self.assertEqual(module["source"]["commit"], lock["upstream"]["commit"])
        self.assertEqual(module["version"], sync.release_version(lock["upstream"]["version"]))
        version = json.loads(
            (REPO_ROOT / "data" / "modules" / MODULE_ID / "current_cost_analysis_version.json").read_text(encoding="utf-8")
        )
        self.assertEqual(version["current_cost_analysis_version"], lock["upstream"]["version"])
        model_release = (MODEL / "tables" / "audit_latest_available_cost_analysis_version.tmdl").read_text(encoding="utf-8")
        self.assertIn(f'"{lock["upstream"]["version"]}"', model_release)


if __name__ == "__main__":
    unittest.main()
