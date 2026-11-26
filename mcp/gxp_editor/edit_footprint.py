"""Read-only change diagnostics; never authorize, limit or block an edit."""
from __future__ import annotations

from copy import deepcopy

from .hashing import sha256_json


POLICY_VERSION = 1


def build_edit_footprint(changes):
    """Count native identities, not leaf changes or regenerated source lines."""
    identities = {key: set() for key in (
        "groups_added", "groups_deleted", "groups_modified", "groups_moved",
        "nodes_added", "nodes_deleted", "nodes_modified", "nodes_moved")}
    locations = []
    for change in changes:
        group, node = change.get("group_key", ""), change.get("node_key", "")
        path = (change.get("field_path") or "").lstrip("/")
        whole = not path if node else path == "$group"
        kind = ("added" if whole and not change["before_present"] else
                "deleted" if whole and not change["after_present"] else
                "moved" if path in {"$order", "actionData/$order"} else "modified")
        # Global canvas metadata is not an action group. It remains in the
        # position list, without inventing a changed native group identity.
        group_metadata = path == "$group" or node or bool(group and path.split("/", 1)[0] != group)
        if group_metadata:
            bucket = ("nodes_" if node else "groups_") + kind
            identities[bucket].add((group, node))
        elif path == "actionData/$order":
            identities["groups_moved"].update((target["group_key"], "") for target in change.get("targets", []))
        if not node and path == "$group":
            for side, bucket in (("after", "nodes_added"), ("before", "nodes_deleted")):
                value = change.get(side)
                if isinstance(value, dict):
                    identities[bucket].update((group, child["key"]) for child in value.get("data", []))
        locations.append({"group_key": group, "node_key": node, "field_path": change.get("field_path", ""),
                          "kind": kind, "requirement_ids": deepcopy(change.get("requirement_ids", [])),
                          "impact": change.get("impact", "")})
    return {"policy_version": POLICY_VERSION,
            "counts": {key: len(values) for key, values in identities.items()}, "changes": locations}


def validate_edit_footprint(footprint, changes):
    """Validate diagnostic integrity only; counts have no acceptance threshold."""
    if (type(footprint) is not dict or type(footprint.get("policy_version")) is not int
            or footprint.get("policy_version") != POLICY_VERSION
            or sha256_json(footprint) != sha256_json(build_edit_footprint(changes))):
        raise ValueError("改动足迹与实际画布差异不一致。")
    return footprint
