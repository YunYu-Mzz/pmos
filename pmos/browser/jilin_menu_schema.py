"""Strict, value-free validation for Jilin's native menu tree response."""

from __future__ import annotations


MENU_RESPONSE_KEYS = frozenset({"data", "message", "status"})
MENU_NODE_KEYS = frozenset({
    "count", "explanationIllustration", "guid", "infoCode", "infoCodeChiphertext",
    "informationTypeName", "isDelete", "isFile", "isMenu", "isRemind", "isSpot",
    "isSupportRemind", "label", "menuId", "menuShortIntroduction", "network", "openWay",
    "orderId", "parent", "pid", "publishMember", "showDate", "statistics", "tips",
    "uploadDepartment", "uploadDepartmentId", "viewname", "viewnameChiphertext", "children",
})
MENU_TREE_MAX_DEPTH = 8


def _keys(value):
    return sorted(value) if isinstance(value, dict) else []


def _node_keys(nodes):
    found = set()
    for node in nodes:
        if isinstance(node, dict):
            found.update(node)
            children = node.get("children")
            if isinstance(children, list):
                found.update(_node_keys(children))
    return sorted(found)


def _validate_node(node, depth, max_depth, state):
    if not isinstance(node, dict):
        raise ValueError("menu_tree_node_not_object")
    state["node_keys"].update(node)
    unknown = set(node) - MENU_NODE_KEYS
    if unknown:
        raise ValueError("menu_tree_unknown_keys:" + ",".join(sorted(unknown)))
    state["max_depth"] = max(state["max_depth"], depth)
    children = node.get("children")
    if children is None:
        return
    if not isinstance(children, list):
        raise ValueError("menu_tree_children_not_list")
    if depth >= max_depth and children:
        raise ValueError("menu_tree_depth_exceeded")
    for child in children:
        _validate_node(child, depth + 1, max_depth, state)


def validate_menu_tree_response(value, *, max_depth=MENU_TREE_MAX_DEPTH):
    """Validate the response and return only its structural key skeleton.

    No response values are returned. This keeps diagnostics useful without
    retaining menu labels, identifiers, or personnel fields.
    """
    if type(max_depth) is not int or max_depth < 1:
        raise ValueError("menu_tree_max_depth_invalid")
    if not isinstance(value, dict) or set(value) != MENU_RESPONSE_KEYS:
        raise ValueError("menu_tree_response_keys_invalid")
    nodes = value["data"]
    if not isinstance(nodes, list):
        raise ValueError("menu_tree_data_not_list")
    state = {"node_keys": set(), "max_depth": 0}
    for node in nodes:
        _validate_node(node, 1, max_depth, state)
    return {"response_keys": sorted(value), "node_keys": sorted(state["node_keys"]),
            "max_depth": state["max_depth"], "root_count": len(nodes)}


def menu_tree_key_skeleton(value):
    """Return a bounded key-only diagnostic for malformed responses."""
    if not isinstance(value, dict):
        return {"response_keys": [], "node_keys": [], "max_depth": 0, "root_count": None}
    nodes = value.get("data")
    return {"response_keys": _keys(value), "node_keys": _node_keys(nodes) if isinstance(nodes, list) else [],
            "max_depth": 0, "root_count": len(nodes) if isinstance(nodes, list) else None}
