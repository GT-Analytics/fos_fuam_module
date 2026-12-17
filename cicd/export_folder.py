"""Export an inventory and unmodified Fabric definitions for a folder-based module."""

import base64
import binascii
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath


class FolderExportError(ValueError):
    pass


def fabric_api(endpoint, method="get", params=None, *, body=None):
    command = ["fab", "api", endpoint, "-X", method, "--output_format", "text", "--show_headers"]
    if params:
        command.extend(["-P", ",".join(f"{key}={value}" for key, value in params.items())])
    with tempfile.TemporaryDirectory() as temp:
        if body is not None:
            path = Path(temp, "request.json")
            path.write_text(json.dumps(body), encoding="utf-8")
            command.extend(["-i", str(path)])
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=600,
        )
    if result.returncode:
        detail = result.stderr.strip()
        raise FolderExportError(f"{endpoint}: Fabric CLI exited with {result.returncode}. {detail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise FolderExportError(f"{endpoint}: Fabric CLI did not return JSON.") from error


def completed_body(endpoint, response):
    if response.get("status_code") != 200 or not isinstance(response.get("text"), dict):
        body = response.get("text")
        code = body.get("errorCode") if isinstance(body, dict) else None
        raise FolderExportError(f"{endpoint}: expected HTTP 200, got {response.get('status_code')} ({code or 'no error code'}).")
    return response["text"]


def list_records(endpoint, params=None):
    params = dict(params or {})
    records = []
    seen = set()
    while True:
        page = completed_body(endpoint, fabric_api(endpoint, params=params))
        if not isinstance(page.get("value"), list):
            raise FolderExportError(f"{endpoint}: expected a list of Fabric records.")
        records.extend(page["value"])
        token = page.get("continuationToken")
        if not token:
            return records
        if token in seen or "," in token:
            raise FolderExportError(f"{endpoint}: Fabric returned an unusable continuation token.")
        seen.add(token)
        params["continuationToken"] = token


def get_definition(endpoint):
    response = fabric_api(endpoint, "post")
    if response.get("status_code") != 202:
        return completed_body(endpoint, response)
    result_endpoint = f"{wait_for_operation(endpoint, response)}/result"
    return completed_body(result_endpoint, fabric_api(result_endpoint))


def wait_for_operation(endpoint, response):
    headers = {key.lower(): value for key, value in response.get("headers", {}).items()}
    try:
        operation = f"operations/{uuid.UUID(headers['x-ms-operation-id'])}"
    except (KeyError, ValueError) as error:
        raise FolderExportError(f"{endpoint}: Fabric accepted the request without a valid operation ID.") from error
    deadline = time.monotonic() + 600
    while True:
        retry_after = headers.get("retry-after", "5")
        delay = max(1, int(retry_after)) if str(retry_after).isdigit() else 5
        if time.monotonic() + delay >= deadline:
            raise FolderExportError(f"{endpoint}: timed out waiting for {operation}.")
        time.sleep(delay)
        response = fabric_api(operation)
        status = completed_body(operation, response).get("status")
        if status == "Succeeded":
            return operation
        if status not in {"NotStarted", "Running", "Undefined"}:
            raise FolderExportError(f"{endpoint}: Fabric operation {operation} ended with status {status!r}.")
        headers = {key.lower(): value for key, value in response.get("headers", {}).items()}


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


def write_parts(target, response):
    parts = response.get("definition", {}).get("parts")
    if not parts:
        raise FolderExportError("Fabric returned no definition parts.")
    seen = set()
    for part in parts:
        path = definition_path(part["path"])
        key = path.as_posix().casefold()
        if key in seen or part["payloadType"] != "InlineBase64":
            raise FolderExportError(f"Duplicate or unsupported Fabric definition part: {path}")
        seen.add(key)
        try:
            data = base64.b64decode(part["payload"], validate=True)
        except binascii.Error as error:
            raise FolderExportError(f"Invalid Base64 for Fabric definition part: {path}") from error
        output = target.joinpath(*path.parts)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as file:
            file.write(data)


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
            if not item_folder_id and parent_id:
                item_folder_id = items[parent_id].get("folderId")
            item_folder_id = item_folder_id or folder_id
            if item_folder_id not in scope:
                raise FolderExportError(f"Fabric returned an item outside the requested folder: {item['displayName']!r}")
            collection = "reflexes" if item_type == "Reflex" else "items"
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
                response = get_definition(f"{workspace}/{collection}/{item_id}/getDefinition")
                write_parts(definitions.joinpath(*relative.parts), response)
            except FolderExportError as error:
                raise FolderExportError(f"{item['displayName']} ({item_type}): {error}") from error
            entry = {
                "id": item_id,
                "displayName": item["displayName"],
                "type": item_type,
                "folderId": item_folder_id,
                "definition": relative.as_posix(),
            }
            if parent_id:
                entry["parentEventhouseItemId"] = parent_id
            inventory["items"].append(entry)

        payload = staging / "inventory.json"
        payload.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        source = repo_root / "src" / "modules" / module_id
        catalog = repo_root / "config" / "modules" / module_id / "inventory.json"
        source.parent.mkdir(parents=True, exist_ok=True)
        if source.exists():
            source.replace(staging / "previous-definitions")
        definitions.replace(source)
        payload.replace(catalog)
    print(f"Exported {len(items)} item definitions from {workspace_name}/{folder_name}.")
