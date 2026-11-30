"""Issue-detail field preferences and Jira value formatting."""

import json
import re
from typing import Any


STANDARD_FIELDS = (
    ("summary", "Summary"),
    ("project", "Project"),
    ("issuetype", "Type"),
    ("status", "Status"),
    ("priority", "Priority"),
    ("description", "Description"),
    ("updated", "Updated"),
    ("labels", "Labels"),
)

DETAIL_FIELDS = (("key", "Key"),) + STANDARD_FIELDS


def parse_type_config(value: Any) -> dict[str, dict[str, Any]]:
    if (
        not isinstance(value, dict) or set(value) != {"version", "issue_types"}
        or type(value["version"]) is not int or value["version"] != 2
        or not isinstance(value["issue_types"], list)
    ):
        raise ValueError("Expected a version 2 per-issue-type field configuration.")
    result: dict[str, dict[str, Any]] = {}
    allowed = {field_id for field_id, _ in DETAIL_FIELDS}
    for item in value["issue_types"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "name", "standard_fields", "custom_fields"}
            or not isinstance(item["id"], str) or not item["id"].strip()
            or not isinstance(item["name"], str) or not item["name"].strip()
            or item["id"] in result
            or not isinstance(item["standard_fields"], list)
            or any(not isinstance(field, str) or field not in allowed for field in item["standard_fields"])
            or len(item["standard_fields"]) != len(set(item["standard_fields"]))
        ):
            raise ValueError("Each issue type needs a unique ID, name and valid standard fields.")
        custom = parse_field_config({"version": 1, "custom_fields": item["custom_fields"]})
        result[item["id"]] = {
            "id": item["id"], "name": item["name"].strip(),
            "standard_fields": list(item["standard_fields"]), "custom_fields": custom,
        }
    return result


def type_config(types: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {"version": 2, "issue_types": list(types.values())}


def fields_for_type(types: dict[str, dict[str, Any]], type_id: str) -> tuple[set[str], list[dict[str, str]]]:
    selected = types.get(type_id)
    if selected is None:
        return {field_id for field_id, _ in DETAIL_FIELDS}, []
    return set(selected["standard_fields"]), selected["custom_fields"]


def parse_field_config(value: Any) -> list[dict[str, str]]:
    if (
        not isinstance(value, dict) or set(value) != {"version", "custom_fields"}
        or type(value["version"]) is not int or value["version"] != 1
    ):
        raise ValueError("Expected a version 1 PyJira issue field configuration.")
    fields = value["custom_fields"]
    if not isinstance(fields, list):
        raise ValueError("Custom fields must be a list.")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for field in fields:
        if (
            not isinstance(field, dict) or set(field) != {"id", "name"}
            or not isinstance(field["id"], str) or not re.fullmatch(r"customfield_\d+", field["id"])
            or not isinstance(field["name"], str) or not field["name"].strip()
            or field["id"] in seen
        ):
            raise ValueError("Each custom field needs a unique Jira custom field ID and a name.")
        seen.add(field["id"])
        result.append({"id": field["id"], "name": field["name"].strip()})
    return result


def field_config(fields: list[dict[str, str]]) -> dict[str, Any]:
    return {"version": 1, "custom_fields": fields}


def format_field_value(value: Any) -> str:
    if value is None or value == "" or value == []:
        return "Not set"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, list):
        return ", ".join(format_field_value(item) for item in value)
    if isinstance(value, dict):
        if value.get("type") == "doc" and isinstance(value.get("content"), list):
            return _format_document(value).strip() or "Not set"
        for key in ("displayName", "name", "value"):
            if isinstance(value.get(key), (str, int, float)) and value[key] != "":
                text = str(value[key])
                if value.get("child"):
                    text += " / " + format_field_value(value["child"])
                return text
    return json.dumps(value, ensure_ascii=False, indent=2)


def _format_document(node: Any) -> str:
    if not isinstance(node, dict):
        return json.dumps(node, ensure_ascii=False)
    node_type = node.get("type")
    if node_type == "text":
        return str(node.get("text", ""))
    if node_type == "hardBreak":
        return "\n"
    if node_type in ("mention", "emoji"):
        attrs = node.get("attrs") or {}
        return str(attrs.get("text") or attrs.get("shortName") or f"[{node_type}]")
    content = node.get("content")
    if not isinstance(content, list):
        return f"[{node_type or 'unknown content'}]"
    text = "".join(_format_document(child) for child in content)
    if node_type in ("paragraph", "heading", "listItem", "blockquote", "codeBlock"):
        return text + "\n"
    return text
