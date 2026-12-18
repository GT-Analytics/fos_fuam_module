"""Fabric CLI transport for raw item definitions."""

import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path


class FabricAPIError(ValueError):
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
        raise FabricAPIError(f"{endpoint}: Fabric CLI exited with {result.returncode}. {detail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise FabricAPIError(f"{endpoint}: Fabric CLI did not return JSON.") from error


def completed_body(endpoint, response):
    if response.get("status_code") != 200 or not isinstance(response.get("text"), dict):
        body = response.get("text")
        code = body.get("errorCode") if isinstance(body, dict) else None
        raise FabricAPIError(f"{endpoint}: expected HTTP 200, got {response.get('status_code')} ({code or 'no error code'}).")
    return response["text"]


def list_records(endpoint, params=None):
    params = dict(params or {})
    records = []
    seen = set()
    while True:
        page = completed_body(endpoint, fabric_api(endpoint, params=params))
        if not isinstance(page.get("value"), list):
            raise FabricAPIError(f"{endpoint}: expected a list of Fabric records.")
        records.extend(page["value"])
        token = page.get("continuationToken")
        if not token:
            return records
        if token in seen or "," in token:
            raise FabricAPIError(f"{endpoint}: Fabric returned an unusable continuation token.")
        seen.add(token)
        params["continuationToken"] = token


def wait_for_operation(endpoint, response):
    headers = {key.lower(): value for key, value in response.get("headers", {}).items()}
    try:
        operation = f"operations/{uuid.UUID(headers['x-ms-operation-id'])}"
    except (KeyError, ValueError) as error:
        raise FabricAPIError(f"{endpoint}: Fabric accepted the request without a valid operation ID.") from error
    deadline = time.monotonic() + 600
    while True:
        retry_after = headers.get("retry-after", "5")
        delay = max(1, int(retry_after)) if str(retry_after).isdigit() else 5
        if time.monotonic() + delay >= deadline:
            raise FabricAPIError(f"{endpoint}: timed out waiting for {operation}.")
        time.sleep(delay)
        response = fabric_api(operation)
        status = completed_body(operation, response).get("status")
        if status == "Succeeded":
            return operation
        if status not in {"NotStarted", "Running", "Undefined"}:
            raise FabricAPIError(f"{endpoint}: Fabric operation {operation} ended with status {status!r}.")
        headers = {key.lower(): value for key, value in response.get("headers", {}).items()}


def get_definition(endpoint):
    response = fabric_api(endpoint, "post")
    if response.get("status_code") != 202:
        return completed_body(endpoint, response)
    result_endpoint = f"{wait_for_operation(endpoint, response)}/result"
    return completed_body(result_endpoint, fabric_api(result_endpoint))
