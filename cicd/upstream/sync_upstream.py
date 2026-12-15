#!/usr/bin/env python3
"""Keep a FOS module in sync with the standalone solution it was derived from.

Typical use (run from the FOS repository root):

    python cicd/upstream/sync_upstream.py status --module cost-analysis --upstream-repo <clone>
    python cicd/upstream/sync_upstream.py plan   --module cost-analysis --upstream-repo <clone>
    python cicd/upstream/sync_upstream.py apply  --module cost-analysis --upstream-repo <clone>

How it works
------------
* cicd/modules/<module>/upstream.yaml declares how upstream files map to FOS files and which
  adaptations FOS needs (renames, ids, schema, Lakehouse). cicd/upstream/fos_adapter.py applies them.
* cicd/modules/<module>/upstream.lock.json pins the upstream commit FOS is synchronized with.
* For every file the tool computes three versions - BASE (adapted upstream at the pinned
  commit), THEIRS (adapted upstream at the target commit) and OURS (the FOS file) - and decides:
  untouched in FOS -> update; unchanged upstream -> keep the FOS customization; changed on both
  sides -> three-way merge, or a conflict that needs a human decision.
* Nothing is written for conflicts; they are reported with the BASE/OURS/THEIRS/merged files.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fos_adapter import (  # noqa: E402
    Adapter,
    canonicalize,
    fos_id,
    glob_match,
    is_binary_path,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

UP_TO_DATE = "UP_TO_DATE"
REFORMAT = "REFORMAT"
UPDATE = "UPDATE"
ADD = "ADD"
REMOVE = "REMOVE"
MERGED = "MERGED"
KEEP_FOS = "KEEP_FOS"
FOS_ONLY = "FOS_ONLY"
FOS_DELETED = "FOS_DELETED"
CONFLICT = "CONFLICT"

WRITE_STATUSES = {UPDATE, ADD, MERGED}
JSON_SUFFIXES = {".json", ".ipynb", ".pbir", ".platform"}

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFLICTS = 2
EXIT_BEHIND = 3


class SyncError(RuntimeError):
    pass


# --------------------------------------------------------------------------- git


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if check and result.returncode != 0:
        raise SyncError(
            f"git {' '.join(args)} failed in {repo}: "
            f"{result.stderr.decode('utf-8', 'replace').strip()}"
        )
    return result


def git_text(repo: Path, *args: str) -> str:
    return git(repo, *args).stdout.decode("utf-8", "replace").strip()


class BlobReader:
    """Reads blobs through one long-running `git cat-file --batch` process."""

    def __init__(self, repo: Path):
        self.proc = subprocess.Popen(
            ["git", "-C", str(repo), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

    def read(self, sha: str) -> bytes:
        self.proc.stdin.write(sha.encode() + b"\n")
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().split()
        if len(header) != 3 or header[1] != b"blob":
            raise SyncError(f"cannot read blob {sha}: {b' '.join(header).decode()}")
        data = self.proc.stdout.read(int(header[2]))
        self.proc.stdout.read(1)
        return data

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait(timeout=30)


class UpstreamSource:
    """The files of the upstream solution at one git revision, or in a plain directory."""

    def __init__(self, repo: Path, solution_path: str, ref: str | None):
        self.repo = Path(repo)
        self.solution_path = solution_path.strip("/")
        self.ref = ref
        self.commit: str | None = None
        self._entries: dict[str, str] | None = None
        self._reader: BlobReader | None = None
        if ref is not None:
            self.commit = git_text(self.repo, "rev-parse", "--verify", f"{ref}^{{commit}}")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def files(self) -> list[str]:
        """Paths relative to the solution directory."""
        if self.commit is None:
            root = self.repo / self.solution_path
            return sorted(
                p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()
            )
        if self._entries is None:
            out = git(
                self.repo, "ls-tree", "-r", "-z", "--full-tree", self.commit, "--",
                self.solution_path or ".",
            ).stdout
            prefix = self.solution_path + "/" if self.solution_path else ""
            entries = {}
            for raw in out.split(b"\0"):
                if not raw:
                    continue
                meta, _, path = raw.partition(b"\t")
                mode, kind, sha = meta.decode().split()
                if kind != "blob":
                    continue
                path = path.decode("utf-8")
                if path.startswith(prefix):
                    entries[path[len(prefix):]] = sha
            self._entries = entries
        return sorted(self._entries)

    def read(self, relative_path: str) -> bytes:
        if self.commit is None:
            return (self.repo / self.solution_path / relative_path).read_bytes()
        self.files()
        if self._reader is None:
            self._reader = BlobReader(self.repo)
        return self._reader.read(self._entries[relative_path])

    def exists(self, relative_path: str) -> bool:
        return relative_path in set(self.files())

    def describe(self) -> str:
        return self.commit or "working tree"


def resolve_ref(repo: Path, wanted: str | None, default: str) -> str | None:
    """Return a ref that exists in the clone; WORKTREE selects the plain files."""
    if wanted and wanted.upper() == "WORKTREE":
        return None
    for candidate in (wanted, default, f"origin/{default}", "HEAD"):
        if candidate and git(repo, "rev-parse", "--verify", f"{candidate}^{{commit}}", check=False).returncode == 0:
            return candidate
    raise SyncError(f"none of the refs {wanted!r}, {default!r} exists in {repo}")


# ---------------------------------------------------------------------- manifest


def module_dir(module_id: str, repo_root: Path = REPO_ROOT) -> Path:
    return repo_root / "cicd" / "modules" / module_id


def load_manifest(module_id: str, repo_root: Path = REPO_ROOT) -> dict:
    path = module_dir(module_id, repo_root) / "upstream.yaml"
    if not path.is_file():
        raise SyncError(f"no upstream manifest for module '{module_id}': {path}")
    manifest = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if manifest.get("schema_version") != 1 or manifest.get("module") != module_id:
        raise SyncError(f"{path} must use schema_version 1 and module '{module_id}'")
    return manifest


def lock_path(module_id: str, repo_root: Path = REPO_ROOT) -> Path:
    return module_dir(module_id, repo_root) / "upstream.lock.json"


def load_lock(module_id: str, repo_root: Path = REPO_ROOT) -> dict | None:
    path = lock_path(module_id, repo_root)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------------ layout


@dataclasses.dataclass
class Layout:
    name: str
    kind: str
    upstream: str
    fos: str
    include: list[str]
    exclude: list[str]

    @property
    def is_root(self) -> bool:
        return self.upstream.strip("/") in ("", ".")


def build_layouts(manifest: dict) -> list[Layout]:
    return [
        Layout(
            name=entry["name"],
            kind=entry["kind"],
            upstream=entry["upstream"],
            fos=entry["fos"].strip("/"),
            include=entry.get("include", []),
            exclude=entry.get("exclude", []),
        )
        for entry in manifest["layout"]
    ]


def route(layouts: list[Layout], relative_path: str) -> tuple[Layout, str] | None:
    """Find the layout that owns an upstream path; None when it is not imported."""
    for layout in layouts:
        if layout.is_root:
            inner = relative_path
            if not (layout.include and glob_match(inner, layout.include)):
                continue
        else:
            prefix = layout.upstream.strip("/") + "/"
            if not relative_path.startswith(prefix):
                continue
            inner = relative_path[len(prefix):]
            if layout.include and not glob_match(inner, layout.include):
                return None
        if layout.exclude and glob_match(inner, layout.exclude):
            return None
        return layout, inner
    return None


def make_adapter(manifest: dict, source: UpstreamSource) -> Adapter:
    order_path = manifest["upstream"].get("deployment_order")
    order = []
    if order_path and source.exists(order_path):
        order = json.loads(source.read(order_path).decode("utf-8"))
    return Adapter(manifest, order)


def read_fos_file(fos_root: Path, relative_path: str) -> bytes | None:
    path = fos_root / relative_path
    return path.read_bytes() if path.is_file() else None


def adapt_tree(
    manifest: dict, source: UpstreamSource, fos_root: Path
) -> tuple[dict[str, bytes], Adapter]:
    """Adapted upstream files keyed by their FOS path."""
    layouts = build_layouts(manifest)
    adapter = make_adapter(manifest, source)
    adapted: dict[str, bytes] = {}
    origin: dict[str, str] = {}
    for relative in source.files():
        routed = route(layouts, relative)
        if routed is None:
            continue
        layout, inner = routed
        target = f"{layout.fos}/{adapter.adapt_path(inner)}"
        if target in adapted:
            raise SyncError(
                f"'{origin[target]}' and '{relative}' both map to '{target}'"
            )
        ours = read_fos_file(fos_root, target) if PurePosixPath(inner).name == ".platform" else None
        adapted[target] = canonicalize(
            target, adapter.adapt_content(layout.kind, inner, source.read(relative), ours)
        )
        origin[target] = relative
    return adapted, adapter


def read_fos_tree(manifest: dict, fos_root: Path) -> dict[str, bytes]:
    """The FOS files that belong to the layouts of the manifest (raw bytes)."""
    tree: dict[str, bytes] = {}
    for layout in build_layouts(manifest):
        base = fos_root / layout.fos
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            inner = path.relative_to(base).as_posix()
            if layout.exclude and glob_match(inner, layout.exclude):
                continue
            tree[f"{layout.fos}/{inner}"] = path.read_bytes()
    return tree


# ------------------------------------------------------------------------- merge


@dataclasses.dataclass
class Result:
    path: str
    status: str
    detail: str = ""
    content: bytes | None = None
    artifacts: dict | None = None


def merge3(path: str, ours: bytes, base: bytes, theirs: bytes) -> tuple[bytes, int]:
    """Three-way text merge with `git merge-file`; returns (merged, number of conflicts)."""
    with tempfile.TemporaryDirectory() as tmp:
        files = {}
        for label, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            files[label] = Path(tmp) / label
            files[label].write_bytes(content)
        result = subprocess.run(
            [
                "git", "merge-file", "-p", "--diff3",
                "-L", "FOS", "-L", "UPSTREAM-BASE", "-L", "UPSTREAM-NEW",
                str(files["ours"]), str(files["base"]), str(files["theirs"]),
            ],
            capture_output=True,
        )
    if result.returncode < 0 or result.returncode > 127:
        raise SyncError(f"git merge-file failed for {path}: {result.stderr.decode('utf-8', 'replace')}")
    return result.stdout, result.returncode


def valid_json(path: str, content: bytes) -> bool:
    if PurePosixPath(path).suffix.lower() not in JSON_SUFFIXES and PurePosixPath(path).name != ".platform":
        return True
    try:
        json.loads(content.decode("utf-8"))
        return True
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False


def normalize_ours(path: str, data: bytes) -> bytes:
    return canonicalize(path, data)


def classify(
    ours_raw: dict[str, bytes],
    base: dict[str, bytes] | None,
    theirs: dict[str, bytes],
) -> list[Result]:
    """Decide what to do with every file (see module docstring)."""
    results: list[Result] = []
    base_known = base is not None
    base = base or {}
    paths = sorted(set(ours_raw) | set(theirs) | set(base))
    for path in paths:
        o_raw = ours_raw.get(path)
        o = normalize_ours(path, o_raw) if o_raw is not None else None
        b = base.get(path)
        t = theirs.get(path)

        if o is None and t is None:
            continue

        if o is not None and t is not None and o == t:
            status = UP_TO_DATE if o_raw == t or is_binary_path(path) else REFORMAT
            if status == REFORMAT and o_raw.replace(b"\r\n", b"\n") == t:
                status = UP_TO_DATE
            results.append(Result(path, status, content=t))
            continue

        if o is None:
            if not base_known or b is None:
                results.append(Result(path, ADD, content=t))
            elif b == t:
                results.append(Result(path, FOS_DELETED, "removed in FOS, unchanged upstream"))
            else:
                results.append(Result(
                    path, CONFLICT, "removed in FOS but changed upstream",
                    artifacts={"base": b, "theirs": t},
                ))
            continue

        if t is None:
            if not base_known or b is None:
                results.append(Result(path, FOS_ONLY, "only exists in FOS"))
            elif o == b:
                results.append(Result(path, REMOVE, "removed upstream, unchanged in FOS"))
            else:
                results.append(Result(
                    path, CONFLICT, "changed in FOS but removed upstream",
                    artifacts={"base": b, "ours": o},
                ))
            continue

        if not base_known or b is None:
            results.append(Result(
                path, CONFLICT, "no common ancestor to compare with",
                artifacts={"ours": o, "theirs": t},
            ))
        elif o == b:
            results.append(Result(path, UPDATE, content=t))
        elif t == b:
            results.append(Result(
                path, KEEP_FOS, "FOS customization, unchanged upstream",
                artifacts={"base": b, "ours": o},
            ))
        elif is_binary_path(path):
            results.append(Result(
                path, CONFLICT, "binary file changed on both sides",
                artifacts={"base": b, "ours": o, "theirs": t},
            ))
        else:
            merged, conflicts = merge3(path, o, b, t)
            if conflicts == 0 and valid_json(path, merged):
                results.append(Result(
                    path, MERGED, "FOS changes kept, upstream changes applied",
                    content=canonicalize(path, merged),
                ))
            else:
                reason = (
                    f"{conflicts} overlapping change(s)" if conflicts else "merge result is not valid JSON"
                )
                results.append(Result(
                    path, CONFLICT, reason,
                    artifacts={"base": b, "ours": o, "theirs": t, "merged": merged},
                ))
    return results


# ------------------------------------------------------------------------ writing


def write_results(
    fos_root: Path, results: list[Result], ours_raw: dict[str, bytes], normalize: bool = False
) -> None:
    writable = WRITE_STATUSES | ({REFORMAT} if normalize else set())
    for result in results:
        target = fos_root / result.path
        if result.status in writable:
            content = result.content
            existing = ours_raw.get(result.path)
            if existing is not None and b"\r\n" in existing and not is_binary_path(result.path):
                content = content.replace(b"\n", b"\r\n")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        elif result.status == REMOVE and target.exists():
            target.unlink()
            parent = target.parent
            while parent != fos_root and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent


# ------------------------------------------------------------------ module config


def upstream_item_names(adapter: Adapter, manifest: dict, source: UpstreamSource) -> list[str]:
    """FOS names of the items that ship as folders in the upstream src/ directory."""
    prefix = None
    for layout in build_layouts(manifest):
        if layout.kind == "fabric-items":
            prefix = layout.upstream.strip("/") + "/"
    names = []
    for path in source.files():
        if prefix and path.startswith(prefix):
            parts = path[len(prefix):].split("/")
            top = parts[0]
            if len(parts) > 1 and "." in top and adapter.fos_item_name(top) not in names:
                names.append(adapter.fos_item_name(top))
    return names


def collect_config_items(folders: list[dict]) -> list[str]:
    items = []
    for folder in folders or []:
        items.extend(folder.get("items", []))
        items.extend(collect_config_items(folder.get("folders", [])))
    return items


def expected_deployment_order(adapter: Adapter, manifest: dict, source: UpstreamSource) -> list[dict]:
    order_path = manifest["upstream"].get("deployment_order")
    if not order_path or not source.exists(order_path):
        return []
    upstream_order = json.loads(source.read(order_path).decode("utf-8"))
    entries = []
    for entry in upstream_order:
        name = adapter.fos_item_name(entry["name"])
        entries.append({"name": name, "fos_id": fos_id(adapter.prefix, name)})
    return entries


def merged_deployment_order(current: list[dict], expected: list[dict]) -> list[dict]:
    """Keep the FOS order, append new items, drop items that no longer exist upstream."""
    expected_by_name = {entry["name"]: entry for entry in expected}
    merged = [expected_by_name[e["name"]] for e in current if e["name"] in expected_by_name]
    known = {entry["name"] for entry in merged}
    merged.extend(entry for entry in expected if entry["name"] not in known)
    return merged


def sync_module_config(
    manifest: dict, adapter: Adapter, source: UpstreamSource, fos_root: Path, apply: bool,
    target_version: str | None,
) -> list[str]:
    """Regenerate the derived deployment_order.json and report manual follow-ups."""
    notes: list[str] = []
    config_dir = fos_root / manifest["fos"]["module_config"]

    order_file = config_dir / "deployment_order.json"
    expected = expected_deployment_order(adapter, manifest, source)
    if expected and order_file.is_file():
        current = json.loads(order_file.read_text(encoding="utf-8"))
        merged = merged_deployment_order(current, expected)
        if merged != current:
            added = sorted({e["name"] for e in merged} - {e["name"] for e in current})
            removed = sorted({e["name"] for e in current} - {e["name"] for e in merged})
            notes.append(
                f"deployment_order.json {'updated' if apply else 'would be updated'}: "
                f"added={added}, removed={removed}"
            )
            if apply:
                order_file.write_text(json.dumps(merged, indent=4), encoding="utf-8")

    items = upstream_item_names(adapter, manifest, source)
    config_file = config_dir / "deployment_config.yaml"
    if config_file.is_file():
        config = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        configured = set(collect_config_items(config.get("folders", [])))
        for name in items:
            if name not in configured:
                notes.append(f"MANUAL: item '{name}' is not placed in a folder of {config_file.relative_to(fos_root).as_posix()}")
        for name in sorted(configured - set(items)):
            notes.append(f"MANUAL: '{name}' is listed in {config_file.relative_to(fos_root).as_posix()} but no longer ships upstream")

    src_config_path = manifest["fos"].get("item_src_config")
    if src_config_path and (fos_root / src_config_path).is_file():
        src_config = yaml.safe_load((fos_root / src_config_path).read_text(encoding="utf-8")) or {}
        exported = set(src_config.get("items", []))
        for name in items:
            if name not in exported:
                notes.append(f"MANUAL: item '{name}' is missing in {src_config_path}")

    module_file = config_dir / "module.yaml"
    if module_file.is_file() and source.commit:
        text = module_file.read_text(encoding="utf-8")
        updated = update_module_yaml(text, target_version, source.commit)
        if updated != text:
            notes.append(f"module.yaml {'updated' if apply else 'would be updated'} (version/source commit)")
            if apply:
                module_file.write_text(updated, encoding="utf-8")
    return notes


def release_version(version: str | None) -> str | None:
    """2026.11.26 / 2026.5.26 -> zero padded, as used by config/modules/*/module.yaml."""
    if not version:
        return None
    parts = version.split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{int(parts[1]):02d}.{int(parts[2]):02d}"
    return version


def update_module_yaml(text: str, version: str | None, commit: str) -> str:
    """Minimal edits so comments and layout of module.yaml survive."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    version = release_version(version)
    if version:
        lines = [re.sub(r"^version:.*$", f"version: {version}", line) for line in lines]
    in_source = False
    have_commit = have_version = False
    out = []
    for index, line in enumerate(lines):
        if re.match(r"^source:\s*$", line):
            in_source = True
        elif in_source and re.match(r"^\S", line):
            in_source = False
        if in_source and re.match(r"^\s+commit:", line):
            line = re.sub(r"commit:.*$", f"commit: {commit}", line)
            have_commit = True
        if in_source and re.match(r"^\s+synced_version:", line):
            if version:
                line = re.sub(r"synced_version:.*$", f"synced_version: {version}", line)
            have_version = True
        out.append(line)
        if in_source and re.match(r"^\s+ref:", line):
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if not re.match(r"^\s+commit:", following) and not have_commit:
                out.append(f"  commit: {commit}")
                have_commit = True
            if version and not have_version and not re.match(r"^\s+synced_version:", following):
                out.append(f"  synced_version: {version}")
                have_version = True
    result = newline.join(out)
    return result + newline if text.endswith(("\n", "\r\n")) else result


# --------------------------------------------------------------------------- lock


def upstream_version(manifest: dict, source: UpstreamSource) -> str | None:
    version_file = manifest["upstream"].get("version_file")
    if not version_file or not source.exists(version_file):
        return None
    data = json.loads(source.read(version_file).decode("utf-8"))
    return data.get(manifest["upstream"].get("version_key", "version"))


def build_lock(manifest: dict, source: UpstreamSource, adapted: dict[str, bytes], today: str) -> dict:
    return {
        "schema_version": 1,
        "module": manifest["module"],
        "upstream": {
            "repository": manifest["upstream"]["repository"],
            "path": manifest["upstream"]["path"],
            "commit": source.commit,
            "version": upstream_version(manifest, source),
            "synced_at": today,
        },
        "files": {
            path: hashlib.sha256(content).hexdigest() for path, content in sorted(adapted.items())
        },
    }


def write_lock(module_id: str, lock: dict, repo_root: Path = REPO_ROOT) -> Path:
    path = lock_path(module_id, repo_root)
    path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return path


# -------------------------------------------------------------------------- report


def item_of(path: str, manifest: dict) -> str:
    for layout in build_layouts(manifest):
        prefix = layout.fos + "/"
        if path.startswith(prefix):
            rest = path[len(prefix):].split("/")
            return f"{layout.name}: {rest[0]}" if layout.name == "items" else f"{layout.name}: {'/'.join(rest[:-1]) or rest[0]}"
    return path


def summarize(results: list[Result]) -> dict[str, int]:
    summary: dict[str, int] = {}
    for result in results:
        summary[result.status] = summary.get(result.status, 0) + 1
    return dict(sorted(summary.items()))


def difflib_lines(a: bytes, b: bytes, name_a: str, name_b: str) -> list[str]:
    try:
        return list(difflib.unified_diff(
            a.decode("utf-8").splitlines(), b.decode("utf-8").splitlines(),
            name_a, name_b, n=2, lineterm="",
        ))
    except UnicodeDecodeError:
        return ["(binary files differ)"]


def short_diff(a: bytes, b: bytes, name_a: str, name_b: str, limit: int = 40) -> list[str]:
    lines = difflib_lines(a, b, name_a, name_b)
    clipped = [line[:200] for line in lines[:limit]]
    if len(lines) > limit:
        clipped.append(f"... {len(lines) - limit} more diff lines")
    return clipped


def write_report(
    report_dir: Path, manifest: dict, results: list[Result], notes: list[str],
    base_label: str, target_label: str, commits: list[str], applied: bool,
) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    conflicts_dir = report_dir / "conflicts"
    if conflicts_dir.exists():
        shutil.rmtree(conflicts_dir)
    summary = summarize(results)
    lines = [
        f"# Upstream sync report - {manifest['module']}",
        "",
        f"- Upstream: {manifest['upstream']['repository']} ({manifest['upstream']['path']})",
        f"- Base (last synchronized): {base_label}",
        f"- Target: {target_label}",
        f"- Mode: {'applied' if applied else 'dry run (nothing written)'}",
        "",
        "## Summary",
        "",
        "| Status | Files | Meaning |",
        "| --- | ---: | --- |",
    ]
    meaning = {
        UP_TO_DATE: "identical to the adapted upstream file",
        REFORMAT: "same content, only the layout differs",
        UPDATE: "FOS file untouched since the last sync - take the upstream version",
        ADD: "new upstream file",
        REMOVE: "removed upstream and untouched in FOS",
        MERGED: "changed on both sides without overlap - merged automatically",
        KEEP_FOS: "FOS customization, upstream unchanged - kept",
        FOS_ONLY: "only exists in FOS - kept",
        FOS_DELETED: "removed in FOS on purpose - stays removed",
        CONFLICT: "needs a human decision",
    }
    for status, count in summary.items():
        lines.append(f"| {status} | {count} | {meaning.get(status, '')} |")

    if commits:
        lines += ["", "## Upstream commits since the last sync", ""]
        lines += [f"- {c}" for c in commits]

    by_item: dict[str, dict[str, int]] = {}
    for result in results:
        if result.status in (UP_TO_DATE, FOS_ONLY):
            continue
        counts = by_item.setdefault(item_of(result.path, manifest), {})
        counts[result.status] = counts.get(result.status, 0) + 1
    if by_item:
        lines += ["", "## Changes by asset", "", "| Asset | Changes |", "| --- | --- |"]
        for item, counts in sorted(by_item.items()):
            lines.append(f"| {item} | {', '.join(f'{k} {v}' for k, v in sorted(counts.items()))} |")

    conflicts = [r for r in results if r.status == CONFLICT]
    if conflicts:
        lines += ["", "## Conflicts (manual review required)", ""]
        for result in conflicts:
            lines.append(f"### `{result.path}`")
            lines.append(f"- {result.detail}")
            artifacts = result.artifacts or {}
            for label, content in artifacts.items():
                target = conflicts_dir / f"{result.path}.{label}"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            if artifacts:
                lines.append(f"- artifacts: `conflicts/{result.path}.<base|ours|theirs|merged>`")
            if "ours" in artifacts and "theirs" in artifacts:
                lines += ["", "```diff", *short_diff(artifacts["ours"], artifacts["theirs"], "FOS", "UPSTREAM-NEW"), "```"]
            lines.append("")

    for status, title in (
        (MERGED, "Merged automatically"),
        (KEEP_FOS, "FOS customizations kept"),
        (FOS_DELETED, "Removed in FOS on purpose"),
        (REMOVE, "Removed upstream"),
        (ADD, "New files"),
    ):
        entries = [r.path for r in results if r.status == status]
        if entries:
            lines += ["", f"## {title} ({len(entries)})", ""]
            if status == KEEP_FOS:
                lines.append(
                    "Each file differs from the adapted upstream file. The difference is written to "
                    "`customizations/<path>.diff` (adapted upstream -> FOS)."
                )
                lines.append("")
            lines += [f"- `{p}`" for p in entries[:200]]
            if len(entries) > 200:
                lines.append(f"- ... {len(entries) - 200} more")

    customizations_dir = report_dir / "customizations"
    if customizations_dir.exists():
        shutil.rmtree(customizations_dir)
    for result in results:
        if result.status == KEEP_FOS and result.artifacts:
            target = customizations_dir / f"{result.path}.diff"
            target.parent.mkdir(parents=True, exist_ok=True)
            diff = difflib_lines(result.artifacts["base"], result.artifacts["ours"], "UPSTREAM-ADAPTED", "FOS")
            target.write_text("\n".join(diff) + "\n", encoding="utf-8")

    if notes:
        lines += ["", "## Module configuration", ""]
        lines += [f"- {note}" for note in notes]

    report = report_dir / "report.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (report_dir / "summary.json").write_text(
        json.dumps(
            {
                "summary": summary,
                "conflicts": [r.path for r in conflicts],
                "notes": notes,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return report


# -------------------------------------------------------------------------- commands


def open_upstream(args, manifest: dict) -> tuple[Path, str | None]:
    repo = args.upstream_repo or os.environ.get("FOS_UPSTREAM_REPO")
    if not repo:
        raise SyncError("provide --upstream-repo <clone of the upstream repository> (or FOS_UPSTREAM_REPO)")
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise SyncError(f"upstream repository not found: {repo}")
    ref = resolve_ref(repo, args.ref, manifest["upstream"].get("ref", "main"))
    return repo, ref


def commit_lines(repo: Path, solution_path: str, base: str | None, target: str | None, limit: int = 60) -> list[str]:
    if not target:
        return []
    span = f"{base}..{target}" if base else target
    out = git(repo, "log", "--format=%h %ad %s", "--date=short", f"-n{limit}", span, "--", solution_path, check=False)
    return [line for line in out.stdout.decode("utf-8", "replace").splitlines() if line]


def base_commit(args, lock: dict | None) -> str | None:
    if args.base:
        return args.base
    return lock["upstream"]["commit"] if lock else None


def root_of(args) -> Path:
    return Path(getattr(args, "repo_root", None) or REPO_ROOT).resolve()


def compute_plan(args, apply_config: bool):
    root = root_of(args)
    manifest = load_manifest(args.module, root)
    repo, ref = open_upstream(args, manifest)
    lock = load_lock(args.module, root)
    base_ref = base_commit(args, lock)
    solution = manifest["upstream"]["path"]
    ours_raw = read_fos_tree(manifest, root)

    with UpstreamSource(repo, solution, ref) as target:
        theirs, adapter = adapt_tree(manifest, target, root)
        base = None
        base_label = "unknown (no lock file and no --base)"
        base_source = None
        if base_ref:
            base_source = UpstreamSource(repo, solution, base_ref)
            base, _ = adapt_tree(manifest, base_source, root)
            base_label = f"{base_source.commit[:10]} ({upstream_version(manifest, base_source)})"
            base_source.close()
        results = classify(ours_raw, base, theirs)
        version = upstream_version(manifest, target)
        target_label = f"{target.commit[:10] if target.commit else 'working tree'} ({version})"
        commits = commit_lines(repo, solution, base_source.commit if base_source else None, target.commit)
        notes = sync_module_config(manifest, adapter, target, root, apply_config, version)
        lock_data = build_lock(manifest, target, theirs, dt.date.today().isoformat())
    return manifest, results, notes, base_label, target_label, commits, ours_raw, lock_data


def print_summary(results: list[Result], notes: list[str], report: Path) -> None:
    for status, count in summarize(results).items():
        print(f"  {status:12s} {count}")
    for note in notes:
        print(f"  config: {note}")
    print(f"report: {report}")


def cmd_plan(args) -> int:
    manifest, results, notes, base_label, target_label, commits, _raw, _lock = compute_plan(args, False)
    report = write_report(
        Path(args.report_dir), manifest, results, notes, base_label, target_label, commits, False
    )
    print(f"base {base_label} -> target {target_label}")
    print_summary(results, notes, report)
    return EXIT_CONFLICTS if any(r.status == CONFLICT for r in results) else EXIT_OK


def cmd_apply(args) -> int:
    root = root_of(args)
    manifest, results, notes, base_label, target_label, commits, ours_raw, lock = compute_plan(args, True)
    write_results(root, results, ours_raw, normalize=args.normalize)
    report = write_report(
        Path(args.report_dir), manifest, results, notes, base_label, target_label, commits, True
    )
    conflicts = [r for r in results if r.status == CONFLICT]
    print(f"base {base_label} -> target {target_label}")
    print_summary(results, notes, report)
    if conflicts and not args.update_lock:
        print(
            f"{len(conflicts)} conflict(s) left untouched; the lock file was NOT moved. Resolve them, "
            "then run the 'lock' command to record the new upstream commit."
        )
        return EXIT_CONFLICTS
    print(f"lock file written: {write_lock(args.module, lock, root)}")
    return EXIT_OK


def cmd_lock(args) -> int:
    root = root_of(args)
    manifest = load_manifest(args.module, root)
    repo, ref = open_upstream(args, manifest)
    with UpstreamSource(repo, manifest["upstream"]["path"], ref) as target:
        adapted, _ = adapt_tree(manifest, target, root)
        lock = build_lock(manifest, target, adapted, dt.date.today().isoformat())
    print(f"lock file written: {write_lock(args.module, lock, root)} (commit {lock['upstream']['commit']})")
    return EXIT_OK


def cmd_status(args) -> int:
    root = root_of(args)
    manifest = load_manifest(args.module, root)
    repo, ref = open_upstream(args, manifest)
    lock = load_lock(args.module, root)
    solution = manifest["upstream"]["path"]
    with UpstreamSource(repo, solution, ref) as target:
        version = upstream_version(manifest, target)
        print(f"module        : {args.module}")
        print(f"upstream      : {manifest['upstream']['repository']} / {solution}")
        print(f"target        : {target.describe()} (version {version})")
        if not lock:
            print("locked commit : none - run 'baseline' to find the commit FOS was derived from")
            return EXIT_BEHIND if args.check else EXIT_OK
        locked = lock["upstream"]
        print(f"locked commit : {locked['commit']} (version {locked.get('version')}, synced {locked.get('synced_at')})")
        if target.commit == locked["commit"]:
            print("status        : up to date")
            return EXIT_OK
        descendant = target.commit and git(
            repo, "merge-base", "--is-ancestor", locked["commit"], target.commit, check=False
        ).returncode == 0
        if not descendant:
            print("status        : the target is not a descendant of the locked commit (older ref or rewritten history)")
            return EXIT_OK
        commits = commit_lines(repo, solution, locked["commit"], target.commit)
        if not commits:
            print(f"status        : up to date (no upstream commit touches {solution} since the locked commit)")
            return EXIT_OK
        print(f"status        : upstream is {len(commits)} commit(s) ahead for this solution")
        for line in commits[:15]:
            print(f"  {line}")
        if len(commits) > 15:
            print(f"  ... {len(commits) - 15} more")
        return EXIT_BEHIND if args.check else EXIT_OK


def cmd_baseline(args) -> int:
    """Find the upstream commit whose adapted files are closest to the FOS files."""
    root = root_of(args)
    manifest = load_manifest(args.module, root)
    repo, ref = open_upstream(args, manifest)
    solution = manifest["upstream"]["path"]
    ours_raw = read_fos_tree(manifest, root)
    ours = {p: normalize_ours(p, b) for p, b in ours_raw.items()}
    commits = git_text(
        repo, "log", "--format=%H", f"-n{args.limit}", ref or "HEAD", "--", solution
    ).splitlines()
    rows = []
    for commit in commits:
        with UpstreamSource(repo, solution, commit) as source:
            adapted, _ = adapt_tree(manifest, source, root)
            version = upstream_version(manifest, source)
        same = sum(1 for p, c in adapted.items() if ours.get(p) == c)
        differ = sum(1 for p, c in adapted.items() if p in ours and ours[p] != c)
        missing = sum(1 for p in adapted if p not in ours)
        subject = git_text(repo, "log", "-1", "--format=%ad %s", "--date=short", commit)
        rows.append((same, differ, missing, commit, version, subject))
    rows.sort(key=lambda r: (-r[0], r[1] + r[2]))
    print(f"{'identical':>9} {'differ':>6} {'missing':>7}  commit      version     subject")
    for same, differ, missing, commit, version, subject in rows[:args.top]:
        print(f"{same:9d} {differ:6d} {missing:7d}  {commit[:10]}  {str(version):10s}  {subject[:70]}")
    return EXIT_OK


def fos_customizations(manifest: dict, lock: dict, root: Path) -> tuple[list[str], list[str]]:
    """FOS files that differ from the adapted upstream recorded in the lock, and files that are missing."""
    current = {
        path: hashlib.sha256(normalize_ours(path, content)).hexdigest()
        for path, content in read_fos_tree(manifest, root).items()
    }
    customized = sorted(p for p, digest in lock["files"].items() if p in current and current[p] != digest)
    missing = sorted(p for p in lock["files"] if p not in current)
    return customized, missing


def cmd_verify(args) -> int:
    """Check the FOS files against the adapted upstream recorded in the lock file.

    Offline by default (hashes in the lock). With --upstream-repo it also detects adapter rule drift:
    the adapter output for the locked commit must still match the lock.
    """
    root = root_of(args)
    manifest = load_manifest(args.module, root)
    lock = load_lock(args.module, root)
    if not lock:
        raise SyncError("no lock file; run apply or lock first")
    customized, missing = fos_customizations(manifest, lock, root)
    declared = {entry["path"] for entry in manifest.get("customizations", [])}
    undeclared = sorted(set(customized) - declared)
    stale = sorted(declared - set(customized))
    print(f"locked commit {lock['upstream']['commit'][:10]} (version {lock['upstream'].get('version')}): {len(lock['files'])} files")
    print(f"  declared FOS customizations : {len(declared & set(customized))}")
    for path in sorted(declared & set(customized)):
        print(f"    {path}")
    print(f"  undeclared differences      : {len(undeclared)}")
    for path in undeclared:
        print(f"    {path}")
    print(f"  stale declarations          : {len(stale)}")
    for path in stale:
        print(f"    {path}")
    print(f"  missing in FOS              : {len(missing)}")
    for path in missing:
        print(f"    {path}")

    drift: list[str] = []
    repo_arg = args.upstream_repo or os.environ.get("FOS_UPSTREAM_REPO")
    if repo_arg:
        repo = Path(repo_arg).resolve()
        with UpstreamSource(repo, manifest["upstream"]["path"], lock["upstream"]["commit"]) as source:
            adapted, _ = adapt_tree(manifest, source, root)
        drift = [
            p for p, c in adapted.items()
            if lock["files"].get(p) != hashlib.sha256(c).hexdigest()
        ]
        print(f"  adapter rule drift          : {len(drift)}")
        for path in drift[:20]:
            print(f"    {path}")
    return EXIT_CONFLICTS if undeclared or stale or missing or drift else EXIT_OK


def cmd_resolve(args) -> int:
    """Take the adapted upstream version of one file (drops a FOS customization or settles a conflict)."""
    root = root_of(args)
    manifest = load_manifest(args.module, root)
    repo, ref = open_upstream(args, manifest)
    with UpstreamSource(repo, manifest["upstream"]["path"], ref) as source:
        adapted, _ = adapt_tree(manifest, source, root)
    path = args.path.replace("\\", "/")
    matches = [p for p in adapted if p == path] or [p for p in adapted if path in p]
    if len(matches) != 1:
        raise SyncError(f"'{path}' matches {len(matches)} adapted files; give a longer path")
    path = matches[0]
    existing = read_fos_file(root, path)
    content = adapted[path]
    if existing is not None and b"\r\n" in existing and not is_binary_path(path):
        content = content.replace(b"\n", b"\r\n")
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    print(f"{path}: replaced with the adapted upstream version")
    return EXIT_OK


def cmd_diff(args) -> int:
    """Show how one FOS file differs from the adapted upstream (BASE or the target)."""
    root = root_of(args)
    manifest = load_manifest(args.module, root)
    repo, ref = open_upstream(args, manifest)
    lock = load_lock(args.module, root)
    solution = manifest["upstream"]["path"]
    wanted = args.against
    with UpstreamSource(repo, solution, ref if wanted == "target" else base_commit(args, lock)) as source:
        adapted, _ = adapt_tree(manifest, source, root)
    path = args.path.replace("\\", "/")
    if path not in adapted:
        matches = [p for p in adapted if path in p]
        if len(matches) != 1:
            raise SyncError(f"'{path}' matches {len(matches)} adapted files; give a longer path")
        path = matches[0]
    current = read_fos_file(root, path)
    ours = normalize_ours(path, current) if current is not None else b""
    print(f"# {path}: adapted upstream ({wanted}) -> FOS")
    for line in difflib_lines(adapted[path], ours, f"UPSTREAM-ADAPTED ({wanted})", "FOS"):
        print(line)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p, report=False):
        p.add_argument("--module", required=True, help="module id under cicd/modules")
        p.add_argument("--upstream-repo", help="local clone of the upstream repository (or FOS_UPSTREAM_REPO)")
        p.add_argument("--ref", help="upstream ref or commit to sync to (default: manifest ref); WORKTREE reads the files as they are on disk")
        p.add_argument("--repo-root", help=argparse.SUPPRESS)
        if report:
            p.add_argument("--base", help="upstream commit FOS was last synchronized with (default: lock file)")
            p.add_argument("--report-dir", default=None, help="where to write the report (default: tmp/upstream-sync/<module>)")

    p = sub.add_parser("diff", help="explain one file: adapted upstream versus the FOS file")
    add_common(p, report=True)
    p.add_argument("--path", required=True, help="FOS path (or a unique part of it)")
    p.add_argument("--against", choices=["base", "target"], default="base", help="which upstream revision to compare with")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("status", help="compare the pinned commit with the upstream target")
    add_common(p)
    p.add_argument("--check", action="store_true", help="exit with 3 when upstream is ahead")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("plan", help="dry run: classify every file and write the report")
    add_common(p, report=True)
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("apply", help="write safe updates and merges, report conflicts")
    add_common(p, report=True)
    p.add_argument("--update-lock", action="store_true", help="move the lock file even if conflicts remain")
    p.add_argument("--normalize", action="store_true", help="also rewrite files that only differ in layout (key order, run metadata)")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("baseline", help="find the upstream commit FOS was derived from")
    add_common(p)
    p.add_argument("--limit", type=int, default=40, help="commits to examine")
    p.add_argument("--top", type=int, default=8, help="rows to print")
    p.set_defaults(func=cmd_baseline)

    p = sub.add_parser("lock", help="record the upstream target as synchronized (after resolving conflicts)")
    add_common(p)
    p.set_defaults(func=cmd_lock)

    p = sub.add_parser("verify", help="list FOS customizations (offline) and detect adapter rule drift (with --upstream-repo)")
    add_common(p)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("resolve", help="replace one FOS file with the adapted upstream version")
    add_common(p)
    p.add_argument("--path", required=True, help="FOS path (or a unique part of it)")
    p.set_defaults(func=cmd_resolve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "report_dir", "unset") is None:
        args.report_dir = str(root_of(args) / "tmp" / "upstream-sync" / args.module)
    try:
        return args.func(args)
    except SyncError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
