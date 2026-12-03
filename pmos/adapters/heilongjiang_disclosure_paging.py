"""Reconcile already-bound pages of one Heilongjiang disclosure query, offline."""

from dataclasses import dataclass, field
import re

from ..contracts import ParsedArtifact
from ..faults import Fault


SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class BoundDisclosurePage:
    """Caller-verified provenance for a page from `decode_disclosure_page`.

    The scope binds the menu, effective filters, ordering, channel and query
    instance. The caller must verify the original, receipt, request sequence
    and settled UI pager before passing them here. Hash format alone is not
    proof of that binding. Sequences are comparable within the query instance.
    """

    scope_sha256: str
    source_sha256: str
    receipt_sha256: str
    request_sequence: int
    ui_page: int
    ui_page_size: int
    ui_total: int
    artifact: ParsedArtifact = field(repr=False)


@dataclass(frozen=True)
class DisclosureQueryCoverage:
    state: str
    page_size: int
    pages_seen: int
    rows_seen: int
    source_total: int | None
    remaining_pages: int | None
    remaining_rows: int | None


def _fault(reason):
    return Fault(f"heilongjiang_disclosure_query_{reason}", "site_data")


def reconcile_disclosure_query(pages: tuple[BoundDisclosurePage, ...]) -> DisclosureQueryCoverage:
    """Count coverage for one fixed query without concatenating or deduplicating rows.

    A missing page is a gap. Replayed pages, changed totals and repeated record
    identities invalidate the group. A UI empty result with no source total
    remains unknown. The result grants no collection or period acceptance.
    """
    if not isinstance(pages, tuple) or not pages:
        raise _fault("bound_first_page_required")
    scope = size = total = expected_pages = None
    seen_sources, seen_guids = set(), set()
    previous_page, previous_sequence, rows_seen = 0, 0, 0
    for item in pages:
        if (not isinstance(item, BoundDisclosurePage) or not isinstance(item.artifact, ParsedArtifact)
                or not all(isinstance(h, str) and SHA256.fullmatch(h) for h in
                           (item.scope_sha256, item.source_sha256, item.receipt_sha256))
                or type(item.request_sequence) is not int or item.request_sequence <= previous_sequence
                or type(item.ui_page) is not int or item.ui_page < 1
                or type(item.ui_page_size) is not int or item.ui_page_size < 1
                or type(item.ui_total) is not int or item.ui_total < 0):
            raise _fault("page_provenance_invalid")
        artifact = item.artifact
        pager = artifact.pagination
        if (not isinstance(pager, dict) or artifact.semantic_state != "disclosure_directory_source_fields_only"
                or pager.get("page") != item.ui_page or pager.get("page_size") != item.ui_page_size
                or "reported_total" not in pager or type(artifact.rows) is not list
                or artifact.empty is not (not artifact.rows)):
            raise _fault("ui_page_mismatch")

        if item.ui_page <= previous_page or item.source_sha256 in seen_sources:
            raise _fault("replayed_or_unordered_page")
        page_total = pager["reported_total"]
        if page_total is not None and type(page_total) is not int:
            raise _fault("ui_total_mismatch")
        if not previous_page:
            if item.ui_page != 1:
                raise _fault("bound_first_page_required")
            scope, size, total = item.scope_sha256, item.ui_page_size, page_total
        if (item.scope_sha256, item.ui_page_size, page_total) != (scope, size, total):
            raise _fault("scope_or_total_changed")

        if total is None:
            if (len(pages) != 1 or item.ui_total != 0 or artifact.rows
                    or pager.get("total_basis") != "absent_in_source_ui_empty_verified"):
                raise _fault("source_total_unknown")
            return DisclosureQueryCoverage("source_total_unknown", size, 1, 0, None, None, None)
        if total != item.ui_total or pager.get("total_basis") != "source_total":
            raise _fault("ui_total_mismatch")
        expected_pages = max(1, (total + size - 1) // size)
        expected_rows = min(size, max(0, total - (item.ui_page - 1) * size))
        if (item.ui_page > expected_pages or len(artifact.rows) != expected_rows
                or pager.get("expected_pages") != expected_pages
                or pager.get("selected_page_complete") is not True):
            raise _fault("page_count_mismatch")
        for row in artifact.rows:
            guid = row.get("guid") if type(row) is dict else None
            if type(guid) is not str or not guid.strip():
                raise _fault("record_identity_missing")
            if guid in seen_guids:
                raise _fault("repeated_record_identity")
            seen_guids.add(guid)
        rows_seen += len(artifact.rows)
        seen_sources.add(item.source_sha256)
        previous_page, previous_sequence = item.ui_page, item.request_sequence

    pages_missing = expected_pages - len(pages)
    return DisclosureQueryCoverage("missing_pages" if pages_missing else "covered_for_current_query",
                                   size, len(pages), rows_seen, total, pages_missing, total - rows_seen)
