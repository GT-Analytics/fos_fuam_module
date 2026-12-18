"""Export selected or folder-based raw module definitions with Fabric CLI."""

import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath

if __package__:
    from .release.fabric_api import FabricAPIError, list_records
else:
    from release.fabric_api import FabricAPIError, list_records


class FolderExportError(ValueError):
    pass


def unique_named(records, name, kind):
    matches = [record for record in records if record["displayName"] == name]
    if len(matches) != 1:
        raise FolderExportError(f"Expected exactly one {kind} named {name!r}, found {len(matches)}.")
    return matches[0]


def item_definitions(workspace, folder_id):
    items = {
        item["id"]: item
        for item in list_records(f"{workspace}/items", {"rootFolderId": folder_id, "recursive": "true"})
    }
    parent_by_database = {}
    eventhouses = {item["id"] for item in items.values() if item["type"] == "Eventhouse"}
    if eventhouses:
        for database in list_records(f"{workspace}/kqlDatabases"):
            parent_id = database.get("properties", {}).get("parentEventhouseItemId")
            if parent_id in eventhouses:
                # Child databases need not have their own workspace folder assignment.
                items.setdefault(database["id"], database)
                parent_by_database[database["id"]] = parent_id
    return items, parent_by_database


def definition_path(name):
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.as_posix() != name
        or path.is_absolute()
        or any(
            part in (".", "..") or part.casefold() == ".git"
            or re.search(r'[\\:<>"|?*\x00-\x1f]', part)
            or part.endswith((" ", "."))
            or PureWindowsPath(part).is_reserved()
            for part in path.parts
        )
    ):
        raise FolderExportError(f"Unsafe Fabric definition part path: {name!r}")
    return path


def export_item(output, workspace_name, item_name):
    output.mkdir(parents=True, exist_ok=True)
    command = ["fab", "export", f"{workspace_name}.Workspace/{item_name}", "-o", str(output), "-f"]
    result = subprocess.run(
        command, capture_output=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=600,
    )
    if result.returncode:
        raise FolderExportError(
            f"{item_name}: Fabric CLI export exited with {result.returncode}.\n"
            f"stdout: {result.stdout.strip()}\nstderr: {result.stderr.strip()}"
        )
    target = output / item_name
    if not target.is_dir() or not any(path.is_file() for path in target.rglob("*")):
        raise FolderExportError(f"{item_name}: Fabric CLI exported no definition files.")
    if item_name.endswith(".Notebook") and not (target / "notebook-content.ipynb").is_file():
        raise FolderExportError(f"{item_name}: Fabric CLI did not export notebook-content.ipynb.")


def export_folder(repo_root: Path, module_id: str, workspace_name: str, folder_name: str) -> None:
    workspace_id = unique_named(list_records("workspaces"), workspace_name, "workspace")["id"]
    workspace = f"workspaces/{uuid.UUID(workspace_id)}"
    folders = list_records(f"{workspace}/folders")
    folder = unique_named(
        [entry for entry in folders if not entry.get("parentFolderId")], folder_name, "root folder"
    )
    folder_id = str(uuid.UUID(folder["id"]))
    scope = {folder_id}
    while True:
        children = {entry["id"] for entry in folders if entry.get("parentFolderId") in scope}
        if children <= scope:
            break
        scope.update(children)

    items, parent_by_database = item_definitions(workspace, folder_id)
    if not items:
        raise FolderExportError(f"No Fabric items found in {workspace_name}/{folder_name}.")
    inventory = {
        "workspace": workspace_name,
        "rootFolderId": folder_id,
        "folders": [
            {key: entry[key] for key in ("id", "displayName", "parentFolderId") if key in entry}
            for entry in sorted(folders, key=lambda entry: (entry["displayName"], entry["id"]))
            if entry["id"] in scope
        ],
        "items": [],
    }
    export_definitions(repo_root, module_id, workspace_name, items, parent_by_database, inventory, scope=scope)


def export_items(repo_root: Path, module_id: str, workspace_name: str, names) -> None:
    if not isinstance(names, list) or not names or any(not isinstance(name, str) for name in names):
        raise FolderExportError("items must be a nonempty list of display-name.type strings.")
    if len({name.casefold() for name in names}) != len(names):
        raise FolderExportError("Duplicate entries in items.")
    for name in names:
        relative = definition_path(name)
        if len(relative.parts) != 1 or "." not in name:
            raise FolderExportError(f"Expected display-name.type in items: {name!r}")
    workspace_id = unique_named(list_records("workspaces"), workspace_name, "workspace")["id"]
    workspace = f"workspaces/{uuid.UUID(workspace_id)}"
    records = {item["id"]: item for item in list_records(f"{workspace}/items")}
    parent_by_database = {}
    if any(name.endswith(".KQLDatabase") for name in names):
        for database in list_records(f"{workspace}/kqlDatabases"):
            records[database["id"]] = {**records.get(database["id"], {}), **database, "type": "KQLDatabase"}
            parent_id = database.get("properties", {}).get("parentEventhouseItemId")
            if parent_id:
                parent_by_database[database["id"]] = parent_id
    items = {}
    for name in names:
        display_name, kind = name.rsplit(".", 1)
        item = unique_named([item for item in records.values() if item["type"] == kind], display_name, kind)
        items[item["id"]] = item
    order = [
        {"name": name, "fos_id": str(uuid.uuid3(uuid.NAMESPACE_DNS, "FOS" + name))}
        for name in ["FOS.Workspace", *names]
    ]
    export_definitions(
        repo_root, module_id, workspace_name, items, parent_by_database,
        {"workspace": workspace_name, "items": []}, deployment_order=order,
    )


def export_definitions(
    repo_root, module_id, workspace_name, items, parent_by_database, inventory, *, scope=None, deployment_order=None
):
    folder_id = inventory.get("rootFolderId")
    with tempfile.TemporaryDirectory(prefix="fabric-export-", dir=repo_root) as temp:
        staging = Path(temp)
        definitions = staging / "definitions"
        source_names = set()
        for item in sorted(items.values(), key=lambda entry: (entry["displayName"], entry["type"], entry["id"])):
            item_id = str(uuid.UUID(item["id"]))
            item_type = item["type"]
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", item_type):
                raise FolderExportError(f"Invalid Fabric item type: {item_type!r}")
            parent_id = parent_by_database.get(item["id"])
            item_folder_id = item.get("folderId")
            if not item_folder_id and parent_id in items:
                item_folder_id = items[parent_id].get("folderId")
            item_folder_id = item_folder_id or folder_id
            if scope is not None and item_folder_id not in scope:
                raise FolderExportError(f"Fabric returned an item outside the requested folder: {item['displayName']!r}")
            display_name = item["displayName"]
            relative = definition_path(f"{display_name}.{item_type}")
            if not display_name.strip() or len(relative.parts) != 1:
                raise FolderExportError(f"Fabric item name cannot be used as a single source folder: {display_name!r}")
            name_key = relative.name.casefold()
            if name_key in source_names:
                raise FolderExportError(f"Duplicate source folder {relative.name!r}; rename one of the items in Fabric.")
            source_names.add(name_key)
            print(f"Exporting {item['displayName']} ({item_type})", flush=True)
            try:
                export_item(definitions, workspace_name, relative.name)
            except (FabricAPIError, FolderExportError) as error:
                raise FolderExportError(f"{item['displayName']} ({item_type}): {error}") from error
            entry = {
                "id": item_id,
                "displayName": item["displayName"],
                "type": item_type,
                "definition": relative.as_posix(),
            }
            if item_folder_id:
                entry["folderId"] = item_folder_id
            if parent_id:
                entry["parentEventhouseItemId"] = parent_id
            inventory["items"].append(entry)

        payload = staging / "inventory.json"
        payload.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if deployment_order is not None:
            order_file = staging / "deployment_order.json"
            order_file.write_text(json.dumps(deployment_order, indent=2) + "\n", encoding="utf-8")
        source = repo_root / "src" / "modules" / module_id
        catalog = repo_root / "config" / "modules" / module_id / "inventory.json"
        source.parent.mkdir(parents=True, exist_ok=True)
        if source.exists():
            source.replace(staging / "previous-definitions")
        definitions.replace(source)
        payload.replace(catalog)
        if deployment_order is not None:
            order_file.replace(catalog.with_name("deployment_order.json"))
    print(f"Exported {len(items)} item definitions from {workspace_name}.")
