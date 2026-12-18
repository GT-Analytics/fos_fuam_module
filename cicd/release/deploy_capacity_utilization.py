"""Deploy Capacity Utilization from the FOS notebook, or validate an export locally."""

import argparse
import base64
import json
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

if __package__:
    from .fabric_api import completed_body, fabric_api, list_records, wait_for_operation
else:
    from fabric_api import completed_body, fabric_api, list_records, wait_for_operation


MODULE = "capacity-utilization"
INVENTORY_FILE = "capacity_utilization_inventory.json"
TYPES = ("Eventhouse", "KQLDatabase", "Eventstream", "Notebook", "DataPipeline", "KQLDashboard")
CAPACITY_TYPES = {"FabricCapacityOverviewEvents", "FabricCapacityOperationEvents"}
REQUIRED_PARTS = {
    "Eventhouse": {"EventhouseProperties.json"},
    "KQLDatabase": {"DatabaseProperties.json", "DatabaseSchema.kql"},
    "Eventstream": {"eventstream.json", "eventstreamProperties.json"},
    "Notebook": set(),
    "DataPipeline": {"pipeline-content.json"},
    "KQLDashboard": {"RealTimeDashboard.json"},
}


def validate_export(root):
    config = root / "config" / "modules" / MODULE
    order = json.loads((config / "deployment_order.json").read_text(encoding="utf-8"))
    if sum(entry["name"] == "FOS.Workspace" for entry in order) != 1:
        raise ValueError("Capacity Utilization needs one FOS.Workspace deployment entry.")
    inventory = json.loads((config / "inventory.json").read_text(encoding="utf-8"))
    source = root / "src" / "modules" / MODULE

    def read_parts(name):
        folder = source / name
        return {
            path.relative_to(folder).as_posix(): path.read_bytes()
            for path in folder.rglob("*")
            if path.is_file()
        }

    prepare_payload(inventory, [entry for entry in order if entry["name"] != "FOS.Workspace"], read_parts)


def read_payload(inventory, order, read_parts):
    items = inventory["items"]
    expected_names = [f"{item['displayName']}.{item['type']}" for item in items]
    if len(items) != len(TYPES) or set(item["type"] for item in items) != set(TYPES):
        raise ValueError("Capacity Utilization needs one exported item of each supported type.")
    if len(order) != len(items) or {entry["name"] for entry in order} != set(expected_names):
        raise ValueError("Capacity Utilization inventory and deployment order differ; review the new export.")
    if tuple(entry["name"].rsplit(".", 1)[-1] for entry in order) != TYPES:
        raise ValueError("Capacity Utilization deployment order does not match the import dependencies.")

    definitions = {}
    for item in items:
        kind = item["type"]
        name = f"{item['displayName']}.{kind}"
        if item["definition"] != name or any(char in name for char in "\\/:"):
            raise ValueError(f"Unexpected definition path for {name!r}.")
        parts = {
            path: content for path, content in read_parts(name).items()
            if path.rsplit("/", 1)[-1] not in {".platform", ".schedules"}
        }
        missing = REQUIRED_PARTS[kind] - parts.keys()
        if kind == "Notebook" and not {"notebook-content.ipynb", "notebook-content.py"} & parts.keys():
            missing.add("notebook-content.ipynb")
        if missing:
            raise ValueError(f"{name}: missing definition parts {sorted(missing)}.")
        definitions[kind] = (item, parts)
    return definitions


def write_json(parts, name, value):
    parts[name] = json.dumps(value, ensure_ascii=False).encode("utf-8")


def bind_eventstream(parts, workspace_id, database_id, capacity_id):
    stream = json.loads(parts["eventstream.json"])
    sources = stream["sources"]
    if {source["type"] for source in sources} != CAPACITY_TYPES or stream.get("operators"):
        raise ValueError("Unsupported Capacity Utilization Eventstream topology; review the exported sources and operators.")
    targets = [destination for destination in stream["destinations"] if destination["type"] == "Eventhouse"]
    if len(targets) != 1 or any(d["type"] not in {"Eventhouse", "CustomEndpoint"} for d in stream["destinations"]):
        raise ValueError("Expected one Eventhouse destination and no external destinations.")
    if len(stream["streams"]) != 1 or stream["streams"][0]["type"] != "DefaultStream":
        raise ValueError("Expected a single default stream in Capacity Utilization.")
    default_stream = stream["streams"][0]
    if any([entry["name"] for entry in destination["inputNodes"]] != [default_stream["name"]]
           for destination in stream["destinations"]):
        raise ValueError("Each Capacity Utilization destination must consume the default stream.")
    selected = {}
    for source in sources:
        kind = source["type"]
        if kind not in selected or source["properties"]["capacityId"] == capacity_id:
            selected[kind] = source
    for kind, source in selected.items():
        source["name"] = kind
        source["properties"]["capacityId"] = capacity_id
    stream["sources"] = list(selected.values())
    default_stream["inputNodes"] = [{"name": source["name"]} for source in stream["sources"]]
    targets[0]["properties"].update(workspaceId=workspace_id, itemId=database_id)
    write_json(parts, "eventstream.json", stream)


def definition(parts, kind):
    payload = {"parts": [
        {"path": name, "payloadType": "InlineBase64", "payload": base64.b64encode(content).decode("ascii")}
        for name, content in sorted(parts.items())
    ]}
    if kind == "Notebook":
        payload["format"] = "ipynb" if "notebook-content.ipynb" in parts else "fabricGitSource"
    return payload


def bind_notebook(parts, workspace_id, lakehouse_id):
    binding = {
        "default_lakehouse": lakehouse_id,
        "default_lakehouse_name": "FOS_Lakehouse",
        "default_lakehouse_workspace_id": workspace_id,
        "known_lakehouses": [{"id": lakehouse_id}],
    }
    if "notebook-content.ipynb" in parts:
        notebook = json.loads(parts["notebook-content.ipynb"])
        notebook.setdefault("metadata", {}).setdefault("dependencies", {})["lakehouse"] = binding
        write_json(parts, "notebook-content.ipynb", notebook)
    else:
        name = "notebook-content.py"
        source = parts[name].decode("utf-8")
        metadata = re.search(r"(?m)(?:^# META [^\r\n]*(?:\r?\n|$))+", source)
        if metadata is None:
            raise ValueError("Capacity Utilization notebook is missing its Fabric metadata header.")
        header = json.loads("".join(
            line.removeprefix("# META ") for line in metadata.group().splitlines()
        ))
        header.setdefault("dependencies", {})["lakehouse"] = binding
        replacement = "".join(f"# META {line}\n" for line in json.dumps(header, indent=2).splitlines())
        parts[name] = (source[:metadata.start()] + replacement + source[metadata.end():]).encode("utf-8")


def submit(endpoint, body, *, create=False):
    response = fabric_api(endpoint, "post", body=body)
    status = response["status_code"]
    if status == 202:
        operation = wait_for_operation(endpoint, response)
        if not create:
            return None
        result_endpoint = f"{operation}/result"
        response = fabric_api(result_endpoint)
        status = response["status_code"]
    if create and status in {200, 201}:
        return str(uuid.UUID(response["text"]["id"]))
    if not create and status in {200, 204}:
        return None
    completed_body(endpoint, response)
    raise ValueError(f"{endpoint}: unexpected HTTP {status}.")


def matching_item(records, kind, names):
    found = [record for record in records if record["type"] == kind and record["displayName"] in names]
    if len(found) > 1:
        raise ValueError(f"Ambiguous target {kind}: {sorted(names)}.")
    return found[0] if found else None


def import_item(workspace, item, parts, records):
    kind, name = item["type"], item["displayName"]
    existing = matching_item(records, kind, {name})
    payload = {"definition": definition(parts, kind)}
    if existing:
        item_id = existing["id"]
        submit(f"{workspace}/items/{item_id}/updateDefinition", payload)
        return item_id
    return submit(f"{workspace}/items", {**payload, "type": kind, "displayName": name}, create=True)


def prepare_payload(inventory, order, read_parts):
    items = read_payload(inventory, order, read_parts)
    db_item, db_parts = items["KQLDatabase"]
    bind_eventstream(dict(items["Eventstream"][1]), "", db_item["id"], "")
    dashboard = json.loads(items["KQLDashboard"][1]["RealTimeDashboard.json"])
    dashboard_source, = dashboard["dataSources"]
    item_reference = dashboard_source["database"] == db_item["id"]
    named_reference = dashboard_source.get("kind") == "manual-kusto" and dashboard_source["database"] in {
        db_item["displayName"], re.sub(r"[^A-Za-z0-9._-]", "_", db_item["displayName"]),
    }
    if not item_reference and not named_reference:
        raise ValueError("Dashboard does not reference the exported Capacity Utilization database.")
    database_ids = {db_item["id"]}
    if item_reference and dashboard_source.get("databaseArtifactId"):
        database_ids.add(dashboard_source["databaseArtifactId"])
    queryset_bytes = db_parts.pop("EmbeddedRealTimeQueryset.json", None)
    queryset = None
    if queryset_bytes:
        queryset = json.loads(queryset_bytes)
        query = queryset["queryset"]
        used_sources = {tab["dataSourceId"] for tab in query["tabs"]}
        query["dataSources"] = [s for s in query["dataSources"] if s["id"] in used_sources]
        if used_sources != {s["id"] for s in query["dataSources"]} or any(
            s["databaseItemId"] not in database_ids
            for s in query["dataSources"]
        ):
            raise ValueError("The embedded KQL query set uses an external database; review its data sources.")
    pipeline_parts = items["DataPipeline"][1]
    pipeline = json.loads(pipeline_parts["pipeline-content.json"])
    activity, = pipeline["properties"]["activities"]
    if activity["type"] != "TridentNotebook" or activity["typeProperties"]["notebookId"] != items["Notebook"][0]["id"]:
        raise ValueError("The pipeline does not reference the expected Capacity Utilization notebook.")
    return items, dashboard, dashboard_source, queryset, pipeline


def deploy(workspace_id, inventory, order, read_parts):
    items, dashboard, dashboard_source, queryset, pipeline = prepare_payload(inventory, order, read_parts)
    workspace_id = str(uuid.UUID(workspace_id))
    workspace = f"workspaces/{workspace_id}"
    workspace_record = completed_body(workspace, fabric_api(workspace))
    if not workspace_record.get("capacityId"):
        raise ValueError(f"Target workspace '{workspace_id}' is not assigned to a Fabric capacity.")
    capacity_id = str(uuid.UUID(workspace_record["capacityId"]))
    records = list_records(f"{workspace}/items")
    lakehouse = matching_item(records, "Lakehouse", {"FOS_Lakehouse"})
    if lakehouse is None:
        raise ValueError("Target FOS_Lakehouse was not found; deploy Core before Capacity Utilization.")
    bind_notebook(items["Notebook"][1], workspace_id, lakehouse["id"])
    db_item, db_parts = items["KQLDatabase"]
    db_name = re.sub(r"[^A-Za-z0-9._-]", "_", db_item["displayName"])
    existing_db = matching_item(
        list_records(f"{workspace}/kqlDatabases"), "KQLDatabase", {db_item["displayName"], db_name}
    )
    house, house_parts = items["Eventhouse"]
    if existing_db:
        existing_house = matching_item(records, "Eventhouse", {house["displayName"]})
        if not existing_house or existing_db["properties"]["parentEventhouseItemId"] != existing_house["id"]:
            raise ValueError("Target KQL database belongs to a different Eventhouse; no items were changed.")
    for kind in set(TYPES) - {"KQLDatabase"}:
        matching_item(records, kind, {items[kind][0]["displayName"]})

    print(f"Deploying Capacity Utilization into {workspace_record['displayName']}", flush=True)
    house_id = import_item(workspace, house, house_parts, records)
    properties = json.loads(db_parts["DatabaseProperties.json"])
    properties["parentEventhouseItemId"] = house_id
    write_json(db_parts, "DatabaseProperties.json", properties)
    if existing_db:
        db_id = existing_db["id"]
    else:
        db_id = submit(f"{workspace}/kqlDatabases", {
            "displayName": db_name, "definition": definition(db_parts, "KQLDatabase")
        }, create=True)
    endpoint = f"{workspace}/kqlDatabases/{db_id}"
    database = completed_body(endpoint, fabric_api(endpoint))
    query_uri = database["properties"]["queryServiceUri"]
    if urlparse(query_uri).scheme != "https" or not urlparse(query_uri).hostname:
        raise ValueError("Fabric did not return a valid query endpoint for the target database.")
    if queryset is not None:
        for source in queryset["queryset"]["dataSources"]:
            source.update(clusterUri=query_uri, databaseItemId=db_id)
        write_json(db_parts, "EmbeddedRealTimeQueryset.json", queryset)
    if existing_db or queryset is not None:
        submit(f"{endpoint}/updateDefinition", {"definition": definition(db_parts, "KQLDatabase")})

    bind_eventstream(items["Eventstream"][1], workspace_id, db_id, capacity_id)
    stream_id = import_item(workspace, *items["Eventstream"], records)
    notebook_id = import_item(workspace, *items["Notebook"], records)
    pipeline["properties"]["activities"][0]["typeProperties"].update(workspaceId=workspace_id, notebookId=notebook_id)
    write_json(items["DataPipeline"][1], "pipeline-content.json", pipeline)
    pipeline_id = import_item(workspace, *items["DataPipeline"], records)
    dashboard["dataSources"] = [{
        "kind": "manual-kusto", "id": dashboard_source["id"], "name": dashboard_source["name"],
        "scopeId": "kusto", "clusterUri": query_uri, "database": database["displayName"],
    }]
    write_json(items["KQLDashboard"][1], "RealTimeDashboard.json", dashboard)
    dashboard_id = import_item(workspace, *items["KQLDashboard"], records)
    print("Imported six items. No pipeline schedules were imported or changed.", flush=True)
    return {
        items[kind][0]["definition"]: item_id
        for kind, item_id in zip(TYPES, (house_id, db_id, stream_id, notebook_id, pipeline_id, dashboard_id))
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate", action="store_true", required=True)
    parser.parse_args()
    repo_root = Path(__file__).resolve().parents[2]
    validate_export(repo_root)
    print("Capacity Utilization inventory, deployment order, and source bindings validated.")
