"""Tests for cicd/upstream (adapter rules, three-way classification and the sync lifecycle).

Everything runs on synthetic data: a throw-away upstream git repository and a throw-away
FOS root. The real FCA module is covered by test_cost_analysis_module.py.
"""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

import yaml

from cicd.upstream import sync_upstream as sync
import fos_adapter  # put on sys.path by sync_upstream

WORKSPACE_UP = "11111111-1111-4111-8111-111111111111"
LAKEHOUSE_UP = "22222222-2222-4222-8222-222222222222"
NOTEBOOK_UP = "33333333-3333-4333-8333-333333333333"
MODEL_UP = "44444444-4444-4444-8444-444444444444"
EXTRA_UP = "55555555-5555-4555-8555-555555555555"
UNKNOWN = "99999999-9999-4999-8999-999999999999"


def sample_manifest(customizations=None):
    return {
        "schema_version": 1,
        "module": "sample",
        "upstream": {
            "repository": "https://example.invalid/up.git",
            "path": "tools/sample",
            "ref": "main",
            "version_file": "data/current_abc_version.json",
            "version_key": "current_abc_version",
            "deployment_order": "config/deployment_order.json",
        },
        "fos": {
            "id_prefix": "FOS",
            "workspace_item": "FOS.Workspace",
            "lakehouse_item": "FOS_Lakehouse.Lakehouse",
            "lakehouse_name": "FOS_Lakehouse",
            "schema": "sch",
            "release_raw_base": "https://example.invalid/release",
            "module_config": "config/modules/sample",
            "item_src_config": "cicd/modules/sample/item_src_config.yaml",
        },
        "layout": [
            {
                "name": "items", "kind": "fabric-items", "upstream": "src",
                "fos": "src/modules/sample", "exclude": ["**/.pbi/localSettings.json"],
            },
            {"name": "data", "kind": "data", "upstream": "data", "fos": "data/modules/sample"},
            {
                "name": "docs", "kind": "docs", "upstream": ".", "fos": "docs/modules/sample",
                "include": ["*.md"], "exclude": ["media/*.pbix"],
            },
        ],
        "adapt": {
            "entities": {"ABC.Workspace": "FOS.Workspace", "ABC.Lakehouse": "FOS_Lakehouse.Lakehouse"},
            "tokens": [
                {"find": "ABC", "replace": "Foo_Bar"},
                {"find": "abc", "replace": "foo_bar", "guard_hex": True},
            ],
            "rules": [
                {
                    "name": "lakehouse name",
                    "files": ["*.ipynb", "*.json"],
                    "pattern": r'(\\?"(?:default_lakehouse_name|name)\\?"\s*:\s*\\?")ABC(\\?")',
                    "replace": r"\1{lakehouse_name}\2",
                },
                {
                    "name": "tmdl lineage",
                    "files": ["*.tmdl"],
                    "pattern": r"\[dbo\]\.\[",
                    "replace": "[{schema}].[",
                },
                {
                    "name": "pipeline schema",
                    "files": ["*.DataPipeline/pipeline-content.json"],
                    "pattern": (
                        r'(?P<head>"type":\s*"LakehouseTable",\s*"typeProperties":\s*\{[ \t]*\n)'
                        r'(?P<indent>[ \t]*)(?P<table>"table":)'
                    ),
                    "replace": r'\g<head>\g<indent>"schema": "{schema}",\n\g<indent>\g<table>',
                },
                {
                    "name": "release data url",
                    "files": ["*.ipynb"],
                    "pattern": r"https://raw\.example\.invalid/up/data/current_abc_version\.json",
                    "replace": "{release_raw_base}/current_foo_bar_version.json",
                },
            ],
            "notebook": {
                "clean_cells": True,
                "delta_path_schema": True,
                "use_schema": True,
                "create_schema_notebooks": ["Init_ABC.Notebook"],
                "attach_lakehouse": True,
            },
            "platform": {"preserve_logical_id": True},
        },
        "customizations": customizations or [],
    }


def upstream_order(extra=False):
    order = [
        {"name": "ABC.Workspace", "id": WORKSPACE_UP},
        {"name": "ABC.Lakehouse", "id": LAKEHOUSE_UP},
        {"name": "Load_ABC.Notebook", "id": NOTEBOOK_UP},
        {"name": "ABC_SM.SemanticModel", "id": MODEL_UP},
    ]
    if extra:
        order.append({"name": "Extra_ABC.Notebook", "id": EXTRA_UP})
    return order


def notebook(cells, indent=4, lakehouse_name="ABC"):
    body = []
    for index, (kind, text) in enumerate(cells):
        cell = {"cell_type": kind, "id": f"cell-{index}", "metadata": {}, "source": text.splitlines(keepends=True)}
        if kind == "code":
            cell["execution_count"] = 7
            cell["outputs"] = []
            cell["metadata"] = {"cellStatus": "{\"session\": 1}"}
        body.append(cell)
    return json.dumps(
        {
            "cells": body,
            "metadata": {
                "kernel_info": {"name": "synapse_pyspark"},
                "dependencies": {
                    "lakehouse": {
                        "default_lakehouse": LAKEHOUSE_UP,
                        "default_lakehouse_name": lakehouse_name,
                        "default_lakehouse_workspace_id": WORKSPACE_UP,
                        "known_lakehouses": [{"id": LAKEHOUSE_UP}],
                    }
                },
                "synapse_widget": {"state": {}, "version": "0.1"},
            },
            "nbformat": 4,
            "nbformat_minor": 5,
        },
        indent=indent,
    ) + "\n"


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = fos_adapter.Adapter(sample_manifest(), upstream_order())

    def adapt(self, path, text, kind="fabric-items", ours=None):
        return self.adapter.adapt_content(kind, path, text.encode("utf-8"), ours).decode("utf-8")

    def test_tokens_leave_hex_identifiers_and_external_urls_alone(self):
        text = "abc.Col, 889c84f1abc231fae424, https://example.org/post-abc/ and ABC_Core"
        self.assertEqual(
            self.adapt("page.json", text),
            "foo_bar.Col, 889c84f1abc231fae424, https://example.org/post-abc/ and Foo_Bar_Core",
        )

    def test_paths_are_renamed_with_the_same_tokens(self):
        self.assertEqual(
            self.adapter.adapt_path("ABC_SM.SemanticModel/definition/tables/abc.tmdl"),
            "Foo_Bar_SM.SemanticModel/definition/tables/foo_bar.tmdl",
        )

    def test_item_ids_become_deterministic_fos_ids_and_unknown_ids_stay(self):
        text = json.dumps({"notebookId": NOTEBOOK_UP, "workspaceId": WORKSPACE_UP, "other": UNKNOWN})
        result = json.loads(self.adapt("Load.DataPipeline/pipeline-content.json", text))
        self.assertEqual(result["notebookId"], str(uuid.uuid3(uuid.NAMESPACE_DNS, "FOSLoad_Foo_Bar.Notebook")))
        self.assertEqual(result["workspaceId"], str(uuid.uuid3(uuid.NAMESPACE_DNS, "FOSFOS.Workspace")))
        self.assertEqual(result["other"], UNKNOWN)

    def test_context_rules_run_before_the_generic_tokens(self):
        text = '{"name": "ABC", "displayName": "ABC", "note": "ABC Version"}'
        result = json.loads(self.adapt("item.json", text))
        self.assertEqual(
            result, {"name": "FOS_Lakehouse", "displayName": "Foo_Bar", "note": "Foo_Bar Version"}
        )

    def test_pipeline_lakehouse_tables_get_the_module_schema(self):
        text = (
            '{\n "type": "LakehouseTable",\n "typeProperties": {\n   "table": "subs"\n }\n}\n'
        )
        result = self.adapt("Load.DataPipeline/pipeline-content.json", text)
        self.assertIn('"schema": "sch",\n   "table": "subs"', result)

    def test_release_data_url_is_rewritten_and_other_urls_survive(self):
        text = json.dumps(
            {"source": ["url = \"https://raw.example.invalid/up/data/current_abc_version.json\"\n", "see https://example.org/abc\n"]}
        )
        # rules apply to .ipynb only; the notebook adaptation needs a valid notebook
        data = notebook([("code", "url = \"https://raw.example.invalid/up/data/current_abc_version.json\"\nsee = \"https://example.org/abc\"")])
        result = self.adapt("Load_ABC.Notebook/notebook-content.ipynb", data)
        self.assertIn("https://example.invalid/release/current_foo_bar_version.json", result)
        self.assertIn("https://example.org/abc", result)
        self.assertNotIn("raw.example.invalid", result)
        del text

    def test_notebook_gets_schema_lakehouse_and_clean_cells(self):
        data = notebook(
            [
                ("markdown", "# Title"),
                ("code", "%pip install package"),
                ("code", 'df = DeltaTable.forPath(spark, "Tables/focus")\nprint(f"Tables/{name}")'),
            ]
        )
        result = json.loads(self.adapt("Load_ABC.Notebook/notebook-content.ipynb", data))
        sources = ["".join(cell["source"]) for cell in result["cells"]]
        self.assertTrue(sources[2].startswith('spark.sql("USE sch")\n'))
        self.assertNotIn("USE sch", sources[1])
        self.assertIn('"Tables/sch/focus"', sources[2])
        self.assertIn('f"Tables/sch/{name}"', sources[2])
        lakehouse = result["metadata"]["dependencies"]["lakehouse"]
        self.assertEqual(lakehouse["default_lakehouse_name"], "FOS_Lakehouse")
        self.assertEqual(lakehouse["default_lakehouse"], fos_adapter.fos_id("FOS", "FOS_Lakehouse.Lakehouse"))
        self.assertEqual(lakehouse["default_lakehouse_workspace_id"], fos_adapter.fos_id("FOS", "FOS.Workspace"))
        self.assertIsNone(result["cells"][2]["execution_count"])
        self.assertEqual(result["cells"][2]["metadata"]["cellStatus"], "")
        self.assertNotIn("synapse_widget", result["metadata"])

    def test_initializer_notebooks_create_the_schema_first(self):
        data = notebook([("code", "import pandas as pd")])
        result = json.loads(self.adapt("Init_ABC.Notebook/notebook-content.ipynb", data))
        source = "".join(result["cells"][0]["source"])
        self.assertTrue(source.startswith('spark.sql("CREATE SCHEMA IF NOT EXISTS `sch`")\nspark.sql("USE sch")\n'))

    def test_notebook_adaptation_is_idempotent(self):
        data = notebook([("code", 'x = DeltaTable.forPath(spark, "Tables/focus")')])
        once = self.adapt("Load_ABC.Notebook/notebook-content.ipynb", data)
        twice = self.adapt("Load_ABC.Notebook/notebook-content.ipynb", once)
        self.assertEqual(once, twice)

    def test_platform_keeps_the_logical_id_already_used_by_fos(self):
        upstream = '{"metadata": {"displayName": "ABC_SM"}, "config": {"logicalId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}}'
        ours = b'{"config": {"logicalId": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"}}'
        result = json.loads(self.adapt("ABC_SM.SemanticModel/.platform", upstream, ours=ours))
        self.assertEqual(result["config"]["logicalId"], "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        self.assertEqual(result["metadata"]["displayName"], "Foo_Bar_SM")

    def test_csv_and_binary_files_are_not_touched(self):
        self.assertEqual(self.adapt("Meters.csv", "ABC,abc\n", kind="data"), "ABC,abc\n")
        binary = b"\x89PNG ABC"
        self.assertEqual(self.adapter.adapt_content("docs", "media/ABC.png", binary), binary)

    def test_canonical_form_ignores_layout_and_run_metadata(self):
        cells = [("code", "print(1)")]
        minified = json.dumps(json.loads(notebook(cells, indent=4)), separators=(",", ":")).encode()
        indented = notebook(cells, indent=1).encode()
        self.assertEqual(
            fos_adapter.canonicalize("n.ipynb", minified), fos_adapter.canonicalize("n.ipynb", indented)
        )
        self.assertEqual(
            fos_adapter.canonicalize("t.tmdl", b"measure A = 1   \r\n\t\t\t\n"),
            b"measure A = 1\n\n",
        )

    def test_output_text_stored_as_list_or_string_is_the_same(self):
        def with_output(text):
            return json.dumps(
                {"cells": [{"cell_type": "code", "outputs": [{"data": {"text/plain": text}}], "source": []}], "metadata": {}}
            ).encode()

        self.assertEqual(
            fos_adapter.canonicalize("n.ipynb", with_output(["a\n", "b"])),
            fos_adapter.canonicalize("n.ipynb", with_output("a\nb")),
        )


class LayoutTests(unittest.TestCase):
    def test_each_upstream_file_is_claimed_by_one_layout(self):
        layouts = sync.build_layouts(sample_manifest())
        self.assertEqual(sync.route(layouts, "src/Item.Notebook/x.json")[0].name, "items")
        self.assertEqual(sync.route(layouts, "data/x.csv")[0].name, "data")
        self.assertEqual(sync.route(layouts, "README.md")[0].name, "docs")
        self.assertIsNone(sync.route(layouts, "src/Item.Report/.pbi/localSettings.json"))
        self.assertIsNone(sync.route(layouts, "script/deploy.ipynb"))
        self.assertIsNone(sync.route(layouts, "media/demo.pbix"))


class ClassifyTests(unittest.TestCase):
    TEXT = b"a\nb\nc\nd\ne\nf\ng\n"

    def statuses(self, ours, base, theirs):
        return {r.path: r.status for r in sync.classify(ours, base, theirs)}

    def test_decisions_without_overlap(self):
        base = {"same": b"1\n", "upd": b"1\n", "keep": b"1\n", "rm": b"1\n", "rm_changed": b"1\n", "gone": b"1\n", "gone2": b"1\n"}
        ours = {"same": b"1\n", "upd": b"1\n", "keep": b"custom\n", "rm": b"1\n", "rm_changed": b"custom\n", "fos": b"x\n"}
        theirs = {"same": b"1\n", "upd": b"2\n", "keep": b"1\n", "new": b"n\n", "gone": b"1\n", "gone2": b"2\n"}
        self.assertEqual(
            self.statuses(ours, base, theirs),
            {
                "same": sync.UP_TO_DATE,
                "upd": sync.UPDATE,
                "keep": sync.KEEP_FOS,
                "new": sync.ADD,
                "rm": sync.REMOVE,
                "rm_changed": sync.CONFLICT,
                "fos": sync.FOS_ONLY,
                "gone": sync.FOS_DELETED,
                "gone2": sync.CONFLICT,
            },
        )

    def test_changes_on_both_sides_are_merged_unless_they_overlap(self):
        base = {"f": self.TEXT, "g": self.TEXT}
        ours = {"f": b"A\nb\nc\nd\ne\nf\ng\n", "g": b"A\nb\nc\nd\ne\nf\ng\n"}
        theirs = {"f": b"a\nb\nc\nd\ne\nf\nG\n", "g": b"Z\nb\nc\nd\ne\nf\ng\n"}
        results = {r.path: r for r in sync.classify(ours, base, theirs)}
        self.assertEqual(results["f"].status, sync.MERGED)
        self.assertEqual(results["f"].content, b"A\nb\nc\nd\ne\nf\nG\n")
        self.assertEqual(results["g"].status, sync.CONFLICT)
        self.assertIn(b"<<<<<<< FOS", results["g"].artifacts["merged"])

    def test_without_a_base_differences_cannot_be_attributed(self):
        statuses = self.statuses({"f": b"1\n", "g": b"1\n"}, None, {"f": b"2\n", "g": b"1\n", "h": b"1\n"})
        self.assertEqual(statuses, {"f": sync.CONFLICT, "g": sync.UP_TO_DATE, "h": sync.ADD})

    def test_binary_files_changed_on_both_sides_are_conflicts(self):
        statuses = self.statuses({"i.png": b"\x01"}, {"i.png": b"\x00"}, {"i.png": b"\x02"})
        self.assertEqual(statuses["i.png"], sync.CONFLICT)

    def test_line_endings_and_notebook_layout_are_not_differences(self):
        notebook_a = notebook([("code", "print(1)")], indent=4).encode()
        theirs_notebook = fos_adapter.canonicalize("n.ipynb", notebook_a)
        statuses = self.statuses(
            {"t.md": b"a\r\nb\r\n", "n.ipynb": notebook_a}, None, {"t.md": b"a\nb\n", "n.ipynb": theirs_notebook}
        )
        self.assertEqual(statuses["t.md"], sync.UP_TO_DATE)
        self.assertEqual(statuses["n.ipynb"], sync.REFORMAT)

    def test_merge_that_breaks_json_is_a_conflict(self):
        base = {"a.json": b'{\n"a": 1,\n"b": 2\n}\n'}
        ours = {"a.json": b'{\n"a": 1,\n"b": 2,\n"x": 1\n}\n'}
        theirs = {"a.json": b'{\n"a": 1,\n"b": 2,\n"y": 1\n}\n'}
        # both added a line at the same place: git reports an overlap
        self.assertEqual(self.statuses(ours, base, theirs)["a.json"], sync.CONFLICT)


class ModuleYamlTests(unittest.TestCase):
    def test_version_is_zero_padded_like_the_other_modules(self):
        self.assertEqual(sync.release_version("2026.5.26"), "2026.05.26")
        self.assertEqual(sync.release_version("2026.11.26"), "2026.11.26")
        self.assertIsNone(sync.release_version(None))

    def test_source_commit_and_version_are_recorded_without_touching_the_rest(self):
        text = "schema_version: 1\nid: m\nversion: 1.0.0\nsource:\n  repository: r\n  ref: main\nshared_resources:\n  uses: []\n"
        updated = sync.update_module_yaml(text, "2026.5.26", "abc123")
        data = yaml.safe_load(updated)
        self.assertEqual(data["version"], "2026.05.26")
        self.assertEqual(data["source"]["commit"], "abc123")
        self.assertEqual(data["source"]["synced_version"], "2026.05.26")
        self.assertEqual(data["shared_resources"], {"uses": []})
        again = sync.update_module_yaml(updated, "2026.6.1", "def456")
        self.assertEqual(yaml.safe_load(again)["source"]["commit"], "def456")
        self.assertEqual(again.count("commit:"), 1)

    def test_deployment_order_keeps_the_fos_order_and_appends_new_items(self):
        current = [{"name": "b", "fos_id": "1"}, {"name": "gone", "fos_id": "2"}]
        expected = [{"name": "a", "fos_id": "3"}, {"name": "b", "fos_id": "1"}]
        merged = sync.merged_deployment_order(current, expected)
        self.assertEqual([e["name"] for e in merged], ["b", "a"])


class World:
    """A throw-away upstream git repository and a FOS root that follows it."""

    def __init__(self, base_dir):
        self.base = Path(base_dir)
        self.upstream = self.base / "upstream"
        self.root = self.base / "fos"
        self.solution = self.upstream / "tools" / "sample"
        self.upstream.mkdir()
        self.git("init", "-q")
        self.write_root("cicd/modules/sample/upstream.yaml", yaml.safe_dump(sample_manifest()))
        self.write_root("cicd/modules/sample/item_src_config.yaml", "items: []\n")
        self.write_root(
            "config/modules/sample/module.yaml",
            "schema_version: 1\nid: sample\nversion: 1.0.0\ndependencies: []\n\nsource:\n  repository: https://example.invalid/up.git\n  path: tools/sample\n  ref: main\n",
        )
        self.write_root("config/modules/sample/deployment_order.json", "[]")
        self.write_root("config/modules/sample/deployment_config.yaml", "folders:\n  - name: Sample\n    items: []\n")

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-C", str(self.upstream), *args],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def write_root(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def commit(self, files, delete=()):
        for relative, text in files.items():
            path = self.solution / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        for relative in delete:
            (self.solution / relative).unlink()
        self.git("add", "-A")
        self.git("commit", "-q", "-m", f"commit {len(self.git('rev-list', '--all').splitlines()) + 1}")
        return self.git("rev-parse", "HEAD")

    def run(self, command, *extra, repo=True):
        arguments = [command, "--module", "sample", "--repo-root", str(self.root)]
        if repo:
            arguments += ["--upstream-repo", str(self.upstream)]
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            code = sync.main([*arguments, *extra])
        return code, buffer.getvalue()

    def fos(self, relative):
        return (self.root / relative).read_text(encoding="utf-8")


NOTEBOOK_V1 = [
    ("markdown", "# Load ABC"),
    ("code", 'import x\ndf = DeltaTable.forPath(spark, "Tables/focus")\nprint("one")\nprint("two")\nprint("three")'),
]
NOTEBOOK_V2 = [
    ("markdown", "# Load ABC"),
    ("code", 'import x\nimport y\ndf = DeltaTable.forPath(spark, "Tables/focus")\nprint("one")\nprint("two")\nprint("three")'),
]
README_V1 = "# ABC\n\nABC is a sample solution.\nSee https://example.org/abc-docs for details.\n\nTail.\n"
README_V2 = "# ABC\n\nABC is a great solution.\nSee https://example.org/abc-docs for details.\n\nTail.\n"
TABLE_V1 = "table abc\n\tcolumn Id\n\t\tsourceLineageTag: [dbo].[abc]\n"
TABLE_V2 = "table abc\n\tcolumn Id\n\tcolumn Name\n\t\tsourceLineageTag: [dbo].[abc]\n"


def platform(name):
    return json.dumps({"metadata": {"displayName": name}, "config": {"logicalId": str(uuid.uuid4())}}, indent=2) + "\n"


def upstream_v1():
    return {
        "README.md": README_V1,
        "OLD.md": "# Old\n",
        "data/current_abc_version.json": json.dumps({"current_abc_version": "1.0.0"}),
        "data/Meters.csv": "a,b\n1,2\n",
        "config/deployment_order.json": json.dumps(upstream_order()),
        "src/Load_ABC.Notebook/.platform": platform("Load_ABC"),
        "src/Load_ABC.Notebook/notebook-content.ipynb": notebook(NOTEBOOK_V1),
        "src/ABC_SM.SemanticModel/.platform": platform("ABC_SM"),
        "src/ABC_SM.SemanticModel/definition/tables/abc.tmdl": TABLE_V1,
    }


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.world = World(self.temp.name)

    def adopt(self):
        c1 = self.world.commit(upstream_v1())
        code, output = self.world.run("apply", "--ref", c1)
        self.assertEqual(code, 0, output)
        return c1

    def notebook_source(self, relative):
        return "\n".join("".join(cell["source"]) for cell in json.loads(self.world.fos(relative))["cells"])

    def test_first_adoption_writes_the_adapted_module_and_pins_the_commit(self):
        c1 = self.adopt()
        notebook_path = "src/modules/sample/Load_Foo_Bar.Notebook/notebook-content.ipynb"
        self.assertIn('spark.sql("USE sch")', self.notebook_source(notebook_path))
        self.assertIn("Tables/sch/focus", self.notebook_source(notebook_path))
        self.assertIn("table foo_bar", self.world.fos("src/modules/sample/Foo_Bar_SM.SemanticModel/definition/tables/foo_bar.tmdl"))
        self.assertIn("[sch].[foo_bar]", self.world.fos("src/modules/sample/Foo_Bar_SM.SemanticModel/definition/tables/foo_bar.tmdl"))
        self.assertIn("1.0.0", self.world.fos("data/modules/sample/current_foo_bar_version.json"))
        self.assertIn("https://example.org/abc-docs", self.world.fos("docs/modules/sample/README.md"))
        lock = json.loads(self.world.fos("cicd/modules/sample/upstream.lock.json"))
        self.assertEqual(lock["upstream"]["commit"], c1)
        self.assertEqual(lock["upstream"]["version"], "1.0.0")
        self.assertIn(notebook_path, lock["files"])
        order = json.loads(self.world.fos("config/modules/sample/deployment_order.json"))
        self.assertEqual(
            [entry["name"] for entry in order],
            ["FOS.Workspace", "FOS_Lakehouse.Lakehouse", "Load_Foo_Bar.Notebook", "Foo_Bar_SM.SemanticModel"],
        )
        self.assertIn(f"commit: {c1}", self.world.fos("config/modules/sample/module.yaml"))

    def test_lifecycle_safe_updates_merges_conflicts_and_lock(self):
        c1 = self.adopt()
        notebook_path = "src/modules/sample/Load_Foo_Bar.Notebook/notebook-content.ipynb"
        readme_path = "docs/modules/sample/README.md"

        # FOS customizations: a print at the end of the notebook, a reworded README sentence
        custom = json.loads(self.world.fos(notebook_path))
        custom["cells"][1]["source"][-1] = custom["cells"][1]["source"][-1] + '\nprint("FOS")'
        self.world.write_root(notebook_path, json.dumps(custom, indent=1, sort_keys=True) + "\n")
        self.world.write_root(readme_path, README_V1.replace("ABC", "Foo_Bar").replace("a sample", "our sample"))

        # nothing happened upstream yet
        self.assertEqual(self.world.run("status", "--check")[0], 0)

        # upstream moves: import added (merges with the FOS print), same README sentence reworded (conflict),
        # table changed (safe update), new item, removed document
        c2 = self.world.commit(
            {
                "README.md": README_V2,
                "data/current_abc_version.json": json.dumps({"current_abc_version": "1.1.0"}),
                "config/deployment_order.json": json.dumps(upstream_order(extra=True)),
                "src/Load_ABC.Notebook/notebook-content.ipynb": notebook(NOTEBOOK_V2),
                "src/ABC_SM.SemanticModel/definition/tables/abc.tmdl": TABLE_V2,
                "src/Extra_ABC.Notebook/notebook-content.ipynb": notebook([("code", "print(1)")]),
            },
            delete=["OLD.md"],
        )
        code, output = self.world.run("status", "--check")
        self.assertEqual(code, 3, output)
        self.assertIn("1 commit(s) ahead", output)

        code, output = self.world.run("plan")
        self.assertEqual(code, 2, output)
        self.assertIn("CONFLICT", output)

        code, output = self.world.run("apply")
        self.assertEqual(code, 2, output)
        self.assertIn("lock file was NOT moved", output)

        merged = self.notebook_source(notebook_path)
        self.assertIn("import y", merged)
        self.assertIn('print("FOS")', merged)
        self.assertIn("column Name", self.world.fos("src/modules/sample/Foo_Bar_SM.SemanticModel/definition/tables/foo_bar.tmdl"))
        self.assertTrue((self.root_path("src/modules/sample/Extra_Foo_Bar.Notebook/notebook-content.ipynb")).is_file())
        self.assertFalse(self.root_path("docs/modules/sample/OLD.md").exists())
        self.assertIn("our sample", self.world.fos(readme_path), "conflicting file must stay untouched")
        self.assertEqual(json.loads(self.world.fos("cicd/modules/sample/upstream.lock.json"))["upstream"]["commit"], c1)
        order = json.loads(self.world.fos("config/modules/sample/deployment_order.json"))
        self.assertIn("Extra_Foo_Bar.Notebook", [entry["name"] for entry in order])
        report = (self.world.root / "tmp" / "upstream-sync" / "sample" / "report.md").read_text(encoding="utf-8")
        self.assertIn("docs/modules/sample/README.md", report)
        self.assertTrue((self.world.root / "tmp/upstream-sync/sample/conflicts/docs/modules/sample/README.md.theirs").is_file())

        # settle the conflict with the upstream wording, then record the new commit
        self.assertEqual(self.world.run("resolve", "--ref", c2, "--path", "docs/modules/sample/README.md")[0], 0)
        self.assertIn("great solution", self.world.fos(readme_path))
        self.assertEqual(self.world.run("lock", "--ref", c2)[0], 0)
        self.assertEqual(self.world.run("status", "--check")[0], 0)

        # the FOS print is now an undeclared difference until it is declared in the manifest
        code, output = self.world.run("verify", repo=False)
        self.assertEqual(code, 2, output)
        self.assertIn(notebook_path, output)
        self.world.write_root(
            "cicd/modules/sample/upstream.yaml",
            yaml.safe_dump(sample_manifest([{"path": notebook_path, "reason": "FOS print"}])),
        )
        code, output = self.world.run("verify", repo=False)
        self.assertEqual(code, 0, output)
        code, output = self.world.run("verify")
        self.assertEqual(code, 0, output)
        self.assertIn("adapter rule drift          : 0", output)

    def test_changed_adapter_rules_are_reported_as_drift(self):
        self.adopt()
        manifest = sample_manifest()
        manifest["adapt"]["tokens"][0]["replace"] = "Other"
        self.world.write_root("cicd/modules/sample/upstream.yaml", yaml.safe_dump(manifest))
        code, output = self.world.run("verify")
        self.assertEqual(code, 2, output)
        self.assertNotIn("adapter rule drift          : 0", output)

    def test_baseline_finds_the_commit_the_fos_files_come_from(self):
        c1 = self.world.commit(upstream_v1())
        self.assertEqual(self.world.run("apply", "--ref", c1)[0], 0)
        self.world.commit({"README.md": README_V2})
        code, output = self.world.run("baseline", "--limit", "5")
        self.assertEqual(code, 0, output)
        first_row = [line for line in output.splitlines() if line.strip() and line.strip()[0].isdigit()][0]
        self.assertIn(c1[:10], first_row)

    def root_path(self, relative):
        return self.world.root / relative


if __name__ == "__main__":
    unittest.main()
