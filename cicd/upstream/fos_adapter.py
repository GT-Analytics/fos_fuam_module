"""Adapts the files of an upstream Fabric solution to the FOS module conventions.

The adapter is a pure function of (manifest, upstream item ids, file content): the same
upstream revision always yields the same FOS files. That property is what makes the
three-way merge in sync_upstream.py reliable, because the common ancestor ("base") and the
new upstream revision ("theirs") go through exactly the same rules.

All rules are declared in cicd/modules/<module>/upstream.yaml; nothing here is specific to a
solution except what the manifest says.
"""

from __future__ import annotations

import fnmatch
import json
import re
import uuid
from pathlib import PurePosixPath

NAMESPACE = uuid.NAMESPACE_DNS

BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pbix", ".parquet", ".zip", ".abf", ".xlsx",
}
GUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
LOGICAL_ID_RE = re.compile(r'("logicalId"\s*:\s*")([0-9a-fA-F-]{36})(")')
URL_RE = re.compile(r"""(https?://[^\s"'<>)\]\\]+)""")
HEX = "0-9a-fA-F"


def fos_id(prefix: str, item_name: str) -> str:
    """Deterministic FOS item id; identical to cicd/export_module.py."""
    return str(uuid.uuid3(NAMESPACE, prefix + item_name))


def is_binary_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in BINARY_SUFFIXES


def normalize_text(data: bytes) -> str:
    return data.decode("utf-8").replace("\r\n", "\n")


def glob_match(path: str, patterns: list[str]) -> bool:
    """fnmatch against the full path and the file name (so '*.tmdl' matches nested files)."""
    name = PurePosixPath(path).name
    for pattern in patterns:
        if fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(name, pattern):
            return True
    return False


def split_lines(text: str) -> list[str]:
    """Notebook 'source' arrays keep the line feeds: ['a\\n', 'b']."""
    return [part for part in re.split(r"(?<=\n)", text) if part]


class Adapter:
    def __init__(self, manifest: dict, upstream_order: list[dict] | None = None):
        self.manifest = manifest
        self.fos = manifest["fos"]
        self.cfg = manifest.get("adapt", {})
        self.prefix = self.fos.get("id_prefix", "FOS")
        self.schema = self.fos["schema"]
        self.lakehouse_name = self.fos["lakehouse_name"]
        self.lakehouse_id = fos_id(self.prefix, self.fos["lakehouse_item"])
        self.workspace_id = fos_id(self.prefix, self.fos["workspace_item"])
        self.tokens = self._compile_tokens(self.cfg.get("tokens", []))
        self.rules = self._compile_rules(self.cfg.get("rules", []))
        self.guid_map = self._build_guid_map(upstream_order or [])

    # ------------------------------------------------------------------ names

    def _compile_tokens(self, tokens):
        compiled = []
        for token in tokens:
            find = re.escape(token["find"])
            if token.get("guard_hex"):
                pattern = re.compile(f"(?<![{HEX}]){find}(?![{HEX}])")
            else:
                pattern = re.compile(find)
            compiled.append((pattern, token["replace"]))
        return compiled

    def apply_tokens(self, text: str, protect_urls: bool = False) -> str:
        """Rename tokens; with protect_urls, absolute URLs (links to other sites) are left alone."""
        if protect_urls:
            parts = URL_RE.split(text)
            for index in range(0, len(parts), 2):
                parts[index] = self.apply_tokens(parts[index])
            return "".join(parts)
        for pattern, replacement in self.tokens:
            text = pattern.sub(lambda _m, r=replacement: r, text)
        return text

    def adapt_path(self, relative_path: str) -> str:
        """Rename every segment of a path with the token rules."""
        return "/".join(self.apply_tokens(part) for part in relative_path.split("/"))

    def fos_item_name(self, upstream_name: str) -> str:
        entities = self.cfg.get("entities", {})
        if upstream_name in entities:
            return entities[upstream_name]
        return self.apply_tokens(upstream_name)

    # -------------------------------------------------------------------- ids

    def _build_guid_map(self, upstream_order: list[dict]) -> dict[str, str]:
        mapping = {}
        for entry in upstream_order:
            upstream_id = (entry.get("id") or entry.get("original_id") or "").lower()
            if not upstream_id:
                continue
            mapping[upstream_id] = fos_id(self.prefix, self.fos_item_name(entry["name"]))
        return mapping

    def replace_guids(self, text: str) -> str:
        if not self.guid_map:
            return text
        return GUID_RE.sub(lambda m: self.guid_map.get(m.group(0).lower(), m.group(0)), text)

    # ------------------------------------------------------------------ rules

    def _expand(self, value: str) -> str:
        return (
            value.replace("{release_raw_base}", self.fos.get("release_raw_base", ""))
            .replace("{lakehouse_name}", self.lakehouse_name)
            .replace("{schema}", self.schema)
        )

    def _compile_rules(self, rules):
        compiled = []
        for rule in rules:
            compiled.append(
                {
                    "name": rule.get("name", rule["pattern"]),
                    "files": rule.get("files", ["*"]),
                    "pattern": re.compile(rule["pattern"]),
                    "replace": self._expand(rule["replace"]),
                }
            )
        return compiled

    def apply_rules(self, relative_path: str, text: str) -> str:
        for rule in self.rules:
            if glob_match(relative_path, rule["files"]):
                text = rule["pattern"].sub(rule["replace"], text)
        return text

    # ---------------------------------------------------------------- content

    def adapt_content(
        self, kind: str, relative_path: str, data: bytes, ours: bytes | None = None
    ) -> bytes:
        """Return the FOS version of one upstream file.

        `ours` is the current FOS file (if any); it is only used for values FOS owns, such
        as the logicalId of an item.
        """
        if is_binary_path(relative_path):
            return data
        try:
            text = normalize_text(data)
        except UnicodeDecodeError:
            return data

        suffix = PurePosixPath(relative_path).suffix.lower()
        if kind == "data" and suffix == ".csv":
            return text.encode("utf-8")

        text = self.apply_rules(relative_path, text)
        text = self.replace_guids(text)
        text = self.apply_tokens(text, protect_urls=True)

        name = PurePosixPath(relative_path).name
        if kind == "fabric-items":
            if suffix == ".ipynb":
                text = self._adapt_notebook(relative_path, text)
            elif name == ".platform":
                text = self._adapt_platform(text, ours)
        return text.encode("utf-8")

    # -------------------------------------------------------------- platform

    def _adapt_platform(self, text: str, ours: bytes | None) -> str:
        if not self.cfg.get("platform", {}).get("preserve_logical_id") or ours is None:
            return text
        try:
            current = LOGICAL_ID_RE.search(normalize_text(ours))
        except UnicodeDecodeError:
            return text
        if not current:
            return text
        return LOGICAL_ID_RE.sub(lambda m: m.group(1) + current.group(2) + m.group(3), text, count=1)

    # -------------------------------------------------------------- notebooks

    def _adapt_notebook(self, relative_path: str, text: str) -> str:
        options = self.cfg.get("notebook", {})
        notebook = json.loads(text)
        cells = notebook.get("cells", [])

        if options.get("delta_path_schema"):
            pattern = re.compile(r"""(["'])Tables/(?!%s/)""" % re.escape(self.schema))
            for cell in cells:
                if cell.get("cell_type") != "code":
                    continue
                source = "".join(cell.get("source", []))
                updated = pattern.sub(lambda m: f"{m.group(1)}Tables/{self.schema}/", source)
                if updated != source:
                    cell["source"] = split_lines(updated)

        if options.get("use_schema"):
            creates_schema = any(
                fnmatch.fnmatchcase(relative_path.split("/")[0], name)
                for name in options.get("create_schema_notebooks", [])
            )
            self._inject_use_schema(cells, creates_schema)

        if options.get("attach_lakehouse"):
            self._attach_lakehouse(notebook)

        if options.get("clean_cells"):
            self._clean_cells(notebook)

        return dump_notebook(notebook)

    def _inject_use_schema(self, cells: list[dict], creates_schema: bool) -> None:
        use_line = f'spark.sql("USE {self.schema}")'
        if any(
            line.strip() == use_line
            for cell in cells
            for line in cell.get("source", [])
        ):
            return
        for cell in cells:
            if cell.get("cell_type") != "code":
                continue
            source = cell.get("source", [])
            first = source[0].lstrip() if source else ""
            if first.startswith("%"):
                continue
            new_lines = []
            if creates_schema:
                new_lines.append(f'spark.sql("CREATE SCHEMA IF NOT EXISTS `{self.schema}`")\n')
            new_lines.append(use_line + ("\n" if source else ""))
            cell["source"] = new_lines + source
            return

    def _attach_lakehouse(self, notebook: dict) -> None:
        metadata = notebook.setdefault("metadata", {})
        if "dependencies" not in metadata:
            notebook["metadata"] = metadata = {"dependencies": {}, **metadata}
        dependencies = metadata["dependencies"]
        dependencies["lakehouse"] = {
            "default_lakehouse": self.lakehouse_id,
            "default_lakehouse_name": self.lakehouse_name,
            "default_lakehouse_workspace_id": self.workspace_id,
            "known_lakehouses": [{"id": self.lakehouse_id}],
        }

    @staticmethod
    def _clean_cells(notebook: dict) -> None:
        clean_notebook(notebook)


def clean_notebook(notebook: dict) -> None:
    """Drop what Fabric stores about the last run (cicd/export_module.py does the same).

    Output text may be stored as one string or as a list of lines; both mean the same, so
    the list form is joined.
    """
    for cell in notebook.get("cells", []):
        cell_metadata = cell.get("metadata", {})
        if "cellStatus" in cell_metadata:
            cell_metadata["cellStatus"] = ""
        if cell.get("cell_type") == "code":
            cell["execution_count"] = None
        for output in cell.get("outputs", []) or []:
            if isinstance(output.get("text"), list):
                output["text"] = "".join(output["text"])
            data = output.get("data")
            if isinstance(data, dict):
                for key, value in data.items():
                    if (
                        isinstance(value, list)
                        and value
                        and all(isinstance(line, str) for line in value)
                        and not key.endswith("json")
                    ):
                        data[key] = "".join(value)
    notebook.get("metadata", {}).pop("synapse_widget", None)


def dump_notebook(notebook: dict) -> str:
    return json.dumps(notebook, indent=1, ensure_ascii=False, sort_keys=True) + "\n"


def canonicalize(relative_path: str, data: bytes) -> bytes:
    """Normalize formatting only (line endings, key order, run metadata), never content.

    FOS files and upstream files are written by different tools (Fabric, VS Code, the Fabric
    CLI) so the same notebook can be minified, indented by 1 or by 4, or list its keys in a
    different order. Comparing and merging the canonical form keeps those differences out of
    the diffs.
    """
    if is_binary_path(relative_path):
        return data
    try:
        text = normalize_text(data)
    except UnicodeDecodeError:
        return data
    if relative_path.endswith(".ipynb"):
        try:
            notebook = json.loads(text)
        except json.JSONDecodeError:
            return text.encode("utf-8")
        clean_notebook(notebook)
        text = dump_notebook(notebook)
    elif relative_path.endswith(".tmdl"):
        text = "\n".join(line.rstrip() for line in text.split("\n"))
    return text.encode("utf-8")
