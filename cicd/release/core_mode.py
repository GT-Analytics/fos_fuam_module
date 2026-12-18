"""Prepare workspace-scoped Core pipelines without changing the admin exports."""

import copy
import json
import uuid


def fos_id(name):
    return str(uuid.uuid3(uuid.NAMESPACE_DNS, "FOS" + name))


def expression(value):
    return {"value": value, "type": "Expression"}


def dependency(name, *conditions):
    return {"activity": name, "dependencyConditions": list(conditions or ("Succeeded",))}


def configure_core_mode(output_root, config, order, mode):
    jobs = config.get("post_deployment", {}).get("jobs", [])
    for job in jobs:
        if job["item"] == "Init_FOS_Core_Lakehouse_Tables.Notebook":
            job.setdefault("parameters", {})["core_api_mode"] = {"type": "String", "value": mode}
    config["core_api_mode"] = mode
    if mode == "admin":
        return

    src = output_root / "src"
    original = json.loads(
        (src / "Load_Items_E2E.DataPipeline" / "pipeline-content.json").read_text(encoding="utf-8")
    )
    copy_template = next(a for a in original["properties"]["activities"] if a["type"] == "Copy")
    connection_name = "fos fabric-service-api workspace"
    config["connections"].pop("pbi_connection")
    config["connection_specs"].pop("pbi_connection")
    config["connections"]["fabric_connection"] = connection_name
    config["connection_specs"]["fabric_connection"]["base_url"] = "https://api.fabric.microsoft.com/v1"
    old_connections = {"fos pbi-service-api admin", "fos fabric-service-api admin"}
    order[:] = [entry for entry in order if entry["name"] not in old_connections]
    order.insert(1, {"name": connection_name, "fos_id": fos_id(connection_name)})

    def copy_activity(name, url, directory, filename, after=()):
        activity = copy.deepcopy(copy_template)
        activity.update(name=name, dependsOn=[dependency(item) for item in after])
        activity["policy"]["retry"] = 3
        props = activity["typeProperties"]
        source = props["source"]
        source["paginationRules"] = {"AbsoluteUrl": "$.continuationUri"}
        source["datasetSettings"]["typeProperties"]["relativeUrl"] = url
        source["datasetSettings"]["externalReferences"]["connection"] = fos_id(connection_name)
        location = props["sink"]["datasetSettings"]["typeProperties"]["location"]
        location.update(folderPath=directory, fileName=filename)
        return activity

    def transfer(notebook_name, directory, after, **parameters):
        params = {
            "core_api_mode": {"value": "workspace", "type": "string"},
            "raw_directory": {
                "value": expression(f"@concat('Files/',{directory['value'][1:]})"),
                "type": "string",
            },
            "collection_run_id": {"value": expression("@pipeline().RunId"), "type": "string"},
            "display_data": {"value": expression("@pipeline().parameters.display_data"), "type": "bool"},
        }
        params.update(parameters)
        return {
            "name": "Transfer Core snapshot",
            "type": "TridentNotebook",
            "dependsOn": [dependency(item) for item in after],
            "policy": {"timeout": "0.12:00:00", "retry": 0, "secureInput": False, "secureOutput": False},
            "typeProperties": {
                "notebookId": fos_id(notebook_name + ".Notebook"),
                "workspaceId": fos_id("FOS.Workspace"),
                "parameters": params,
                "sessionTag": "fos",
            },
        }

    def write_pipeline(name, activities, parameters=None, variables=None):
        folder = src / (name + ".DataPipeline")
        folder.mkdir(exist_ok=True)
        properties = {
            "activities": activities,
            "parameters": {"display_data": {"type": "bool", "defaultValue": False}},
        }
        properties["parameters"].update(parameters or {})
        if variables:
            properties["variables"] = variables
        (folder / "pipeline-content.json").write_text(
            json.dumps({"properties": properties}, indent=4), encoding="utf-8"
        )
        if not (folder / ".platform").exists():
            (folder / ".platform").write_text(json.dumps({
                "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/platformProperties/2.0.0/schema.json",
                "metadata": {"type": "DataPipeline", "displayName": name},
                "config": {"version": "2.0", "logicalId": fos_id(name + ".DataPipeline")},
            }, indent=4), encoding="utf-8")

    def raw_directory(entity):
        return expression(f"@concat('raw/core_workspace/{entity}/',pipeline().RunId)")

    workspaces_raw = raw_directory("workspaces")
    write_pipeline("Load_PBI_Workspaces_E2E", [
        copy_activity("Get workspaces", "workspaces", workspaces_raw, "workspaces.json"),
        transfer("02_Transfer_Workspaces_Unit", workspaces_raw, ["Get workspaces"]),
    ])

    capacities_raw = raw_directory("capacities")
    write_pipeline("Load_Capacities_E2E", [
        copy_activity("Get workspaces", "workspaces", capacities_raw, "workspaces.json"),
        {
            "name": "Optional capacity details",
            "type": "IfCondition",
            "dependsOn": [dependency("Get workspaces")],
            "typeProperties": {
                "expression": expression("@pipeline().parameters.include_capacity_details"),
                "ifTrueActivities": [
                    copy_activity("Get capacity details", "capacities", capacities_raw, "capacities.json"),
                ],
                "ifFalseActivities": [],
            },
        },
        transfer(
            "01_Transfer_Capacities_Unit", capacities_raw, ["Optional capacity details"],
            include_capacity_details={
                "value": expression("@pipeline().parameters.include_capacity_details"), "type": "bool",
            },
        ),
    ], parameters={"include_capacity_details": {"type": "bool", "defaultValue": False}})

    page_pipeline = "Load_Core_Workspace_Items_Page"
    write_pipeline(page_pipeline, [{
        "name": "For each workspace",
        "type": "ForEach",
        "dependsOn": [],
        "typeProperties": {
            "items": expression("@pipeline().parameters.workspaces"),
            "isSequential": True,
            "activities": [copy_activity(
                "Get workspace items",
                expression("@concat('workspaces/',item().id,'/items')"),
                expression("@pipeline().parameters.raw_directory"),
                expression("@concat(item().id,'.json')"),
            )],
        },
    }], parameters={
        "workspaces": {"type": "array"},
        "raw_directory": {"type": "string"},
    })
    child_name = page_pipeline + ".DataPipeline"
    index = next(i for i, entry in enumerate(order) if entry["name"] == "Load_Items_E2E.DataPipeline")
    order.insert(index, {"name": child_name, "fos_id": fos_id(child_name)})
    core_folder = next(folder for folder in config["folders"] if folder["name"] == "Core")
    items_folder = next(folder for folder in core_folder["folders"] if folder["name"] == "Active Items")
    items_folder["items"].insert(0, child_name)

    items_raw = raw_directory("active_items")
    rest_dataset = copy_activity("unused", "workspaces", items_raw, "")["typeProperties"]["source"]["datasetSettings"]
    rest_dataset["typeProperties"]["relativeUrl"] = expression("@variables('next_workspace_url')")
    page = {
        "name": "Get workspace page",
        "type": "Lookup",
        "dependsOn": [],
        "policy": {"timeout": "0.00:10:00", "retry": 3, "retryIntervalInSeconds": 30},
        "typeProperties": {
            "source": {
                "type": "RestSource", "requestMethod": "GET", "httpRequestTimeout": "00:01:40",
                "paginationRules": {"supportRFC5988": "false"},
            },
            "firstRowOnly": True,
            "datasetSettings": rest_dataset,
        },
    }

    def set_variable(name, variable, value, after, conditions=("Succeeded",)):
        return {
            "name": name, "type": "SetVariable",
            "dependsOn": [dependency(after, *conditions)],
            "typeProperties": {"variableName": variable, "value": value},
        }

    page_value = "activity('Get workspace page').output.firstRow"
    loop = {
        "name": "Collect all workspace pages",
        "type": "Until",
        "dependsOn": [dependency("Refresh workspaces")],
        "typeProperties": {
            "expression": expression("@or(equals(variables('next_workspace_url'),''),variables('page_failed'))"),
            "timeout": "0.12:00:00",
            "activities": [
                page,
                {
                    "name": "Collect workspace items",
                    "type": "ExecutePipeline",
                    "dependsOn": [dependency(page["name"])],
                    "typeProperties": {
                        "pipeline": {"referenceName": fos_id(child_name), "type": "PipelineReference"},
                        "waitOnCompletion": True,
                        "parameters": {
                            "workspaces": expression(f"@{page_value}.value"),
                            "raw_directory": items_raw,
                        },
                    },
                },
                set_variable(
                    "Check empty scope", "updated_empty_scope",
                    expression(f"@and(variables('empty_scope'),empty({page_value}.value))"),
                    "Collect workspace items",
                ),
                set_variable(
                    "Save empty scope", "empty_scope",
                    expression("@variables('updated_empty_scope')"), "Check empty scope",
                ),
                set_variable(
                    "Next workspace page", "next_workspace_url",
                    expression(
                        f"@if(contains({page_value},'continuationUri'),"
                        f"replace({page_value}.continuationUri,'https://api.fabric.microsoft.com/v1/',''),'')"
                    ), "Save empty scope",
                ),
                set_variable(
                    "Stop failed page", "page_failed", True,
                    "Next workspace page", ("Failed", "Skipped"),
                ),
            ],
        },
    }
    write_pipeline("Load_Items_E2E", [
        {
            "name": "Refresh workspaces", "type": "ExecutePipeline", "dependsOn": [],
            "typeProperties": {
                "pipeline": {
                    "referenceName": fos_id("Load_PBI_Workspaces_E2E.DataPipeline"), "type": "PipelineReference",
                },
                "waitOnCompletion": True,
                "parameters": {"display_data": expression("@pipeline().parameters.display_data")},
            },
        },
        loop,
        {
            "name": "Check collection succeeded", "type": "IfCondition",
            "dependsOn": [dependency(loop["name"])],
            "typeProperties": {
                "expression": expression("@variables('page_failed')"),
                "ifTrueActivities": [{
                    "name": "Fail incomplete inventory", "type": "Fail", "dependsOn": [],
                    "typeProperties": {
                        "errorCode": "CoreWorkspaceCollectionFailed",
                        "message": "A workspace page or item request failed. The item inventory was not updated.",
                    },
                }],
                "ifFalseActivities": [],
            },
        },
        transfer(
            "01_Transfer_Active_Items_Unit", items_raw, ["Check collection succeeded"],
            empty_scope={"value": expression("@variables('empty_scope')"), "type": "bool"},
        ),
    ], variables={
        "next_workspace_url": {"type": "String", "defaultValue": "workspaces"},
        "empty_scope": {"type": "Boolean", "defaultValue": True},
        "updated_empty_scope": {"type": "Boolean", "defaultValue": True},
        "page_failed": {"type": "Boolean", "defaultValue": False},
    })

    # In workspace mode Load_Items_E2E already refreshes workspaces before paging items.
    core_path = src / "Load_Core_E2E.DataPipeline" / "pipeline-content.json"
    core = json.loads(core_path.read_text(encoding="utf-8"))
    core_activities = core["properties"]["activities"]
    core_activities[:] = [activity for activity in core_activities if activity["name"] != "Load Workspaces"]
    next(activity for activity in core_activities if activity["name"] == "Load Active Items")["dependsOn"] = [
        dependency("Load Capacities")
    ]
    core_path.write_text(json.dumps(core, indent=4), encoding="utf-8")
