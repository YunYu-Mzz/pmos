"""Review a frozen export of the legacy work table, never an active database."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
from pathlib import Path
import re

from ..adapters import jibei as jb
from ..contracts import TaskIdentity
from ..faults import Fault
from .jibei import catalog


def bounded(path, limit):
    if (path.resolve() != path.absolute() or not path.is_file() or path.stat().st_size > limit):
        raise ValueError("bounded_regular_file_required")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("bounded_regular_file_required")
    return raw


def original(root, row, *, binding=False):
    path = row.get("raw_path")
    if not isinstance(path, str) or not re.fullmatch(
            r"state/(?:attempts|queue_attempts|window_attempts|member_attempts)/[0-9a-f]{64}/(?:response\.body|response[-_][0-9]+\.body)", path):
        raise ValueError("unreviewed_original_location")
    target = root / path
    if binding:
        return jb.strict_json(bounded(target.with_name("native_binding.json"), 2*1024**2))
    return bounded(target, 64*1024**2)


def review(snapshot, expected_sha, root, account_alias):
    if not isinstance(account_alias, str) or not account_alias.strip():
        raise ValueError("account_alias_required")
    raw = bounded(snapshot, 64*1024**2)
    if sha256(raw).hexdigest() != expected_sha:
        raise ValueError("work_export_sha256_changed")
    rows = jb.strict_json(raw)
    if not isinstance(rows, list):
        raise ValueError("work_export_list_required")
    menus = catalog()
    indexed = {}
    states = Counter()
    consumed_files = set()
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("source_id"), str) or r.get("source_id") not in menus or not all(
                isinstance(r.get(k), str) for k in ("kind","scope_json","identity","status")):
            raise ValueError("invalid_exported_work_row")
        source = menus[r["source_id"]]
        scope = jb.work_scope(r, source)
        if r["identity"] in indexed:
            raise ValueError("duplicate_work_identity")
        indexed[r["identity"]] = r
        states[r["status"]] += 1
        if r["kind"] == "attachment" and r["status"] != "pending":
            if not isinstance(scope.get("fileId"), str) or not scope["fileId"]:
                raise ValueError("consumed_attachment_missing_id")
            consumed_files.add(scope["fileId"])

    verified, pending, blocked = Counter(), Counter(), Counter()
    results = []
    # Parent lists are verified before their children; hold only SHA references
    # and listed scopes, never retain every response body in memory.
    parents = {}
    for r in sorted(rows, key=lambda x: x["kind"] == "attachment" or x["status"] == "pending"):
        key = r["identity"]
        source = menus[r["source_id"]]
        try:
            if r["kind"] == "attachment":
                parent_key = r["parent_identity"]
                parent, listed = indexed.get(parent_key), parents.get(parent_key)
                if listed is None or key not in listed:
                    raise ValueError("own_verified_parent_listing_required")
                scope = listed[key]
                identity = TaskIdentity("jibei", account_alias, source["id"], {"kind":"snapshot","anchor":"undated"},
                                        {"file_id":scope["fileId"]}, operation="attachment")
                if r["status"] == "saved":
                    jb.replay_attachment(r, source, original(root, r), parent, listed)
                    verified["attachment_container"] += 1
                elif r["status"] == "pending" and scope["fileId"] not in consumed_files and not r.get("error"):
                    jb.attachment_request(r, source, parent, listed, consumed_files)
                    pending["listed_attachment_reference"] += 1
                else:
                    raise ValueError("file_state_or_cross_menu_consumed")
            else:
                scope, n, _ = jb.page_scope(r, source)
                identity = TaskIdentity("jibei", account_alias, source["id"], {"kind":"snapshot","anchor":"undated"},
                                        {"native_work_sha256":key}, page=n, operation="listing")
                if r["status"] in {"saved","empty"}:
                    receipt = jb.strict_json(r["receipt_json"])
                    binding = original(root, r, binding=True) if isinstance(receipt.get("identity"), dict) else None
                    parsed = jb.replay_page(r, source, original(root, r), binding=binding)
                    listed = jb.listed_files(r, source, parsed)
                    parents[key] = listed
                    verified[r["kind"]] += 1
                elif r["status"] == "pending" and r.get("parent_identity") in parents:
                    parent = indexed[r["parent_identity"]]
                    jb.next_publication_request(r, source, parent, original(root, parent), original(root, parent, binding=True))
                    pending["native_successor_request_built"] += 1
                else:
                    raise ValueError("retained_state_or_parent_blocks_continuation")
            results.append({"old_key":key,"dataset":source["id"],"old_state":r["status"],"task_key":identity.key,
                            "file_key":identity.file_key})
        except (KeyError, TypeError, ValueError, Fault, OSError, AttributeError) as exc:
            # Do not echo private paths, field values or response text.
            code = str(exc) if isinstance(exc, ValueError) else ""
            code = code if re.fullmatch("[a-z_]{1,72}", code) else "unverified_input_or_original"
            blocked[code] += 1
            results.append({"old_key":key,"dataset":source["id"],"old_state":r["status"],"hold":code})
    return {"rows":len(rows),"states":dict(states),"replayed":dict(verified),"pending_references":dict(pending),
            "held":dict(blocked),"records":results,"source_sha256":expected_sha,"dispatch_allowed":False,"website_requests":0}
