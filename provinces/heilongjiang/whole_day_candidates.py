"""Build fixed-day experiments without adding them to the production catalogue."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from pmos.spec import DatasetSpec, SpecError


ROOT = Path(__file__).resolve().parent
DAY = "2026-10-31"
NODES = frozenset({"HL024", "HL025", "HL062", "HL063"})
CHANNELS = frozenset({"HL022", "HL030"})


def build_candidate(dataset: str, *, empty_string: bool = False, reviewed_data_type: str | None = None) -> DatasetSpec:
    """Return one hypothesis; the channel type must come from same-day evidence."""
    if dataset not in NODES | CHANNELS or type(empty_string) is not bool:
        raise SpecError("heilongjiang_whole_day_candidate_unreviewed")
    channel = dataset in CHANNELS
    if channel and (type(reviewed_data_type) is not str or not reviewed_data_type.strip()):
        raise SpecError("heilongjiang_whole_day_channel_type_evidence_required")
    if not channel and reviewed_data_type is not None:
        raise SpecError("heilongjiang_whole_day_unexpected_channel_type")
    base = DatasetSpec.load(ROOT / "datasets" / f"{dataset}.json")
    field = "corridor" if channel else "name"
    date_fields = {"date", "mdate"} if channel else {"date"}
    request = deepcopy(base.request)
    if (base.period["kind"] != "day" or base.scopes or request["transport"] != "component"
            or "pagination" in request or set(request.get("match_request_body", ())) != date_fields
            or base.source["binding_evidence"]["query_fields"].get(field) != "string"
            or request["prepare"][0]["script"] != "heilongjiang_bind_query"):
        raise SpecError("heilongjiang_whole_day_base_contract_changed")
    alias = f"{dataset}W{'E' if empty_string else ''}"
    request["match"]["__pmosHeilongjiangDataset"] = alias
    binding = request["prepare"][0]["args"]
    binding["dataset"] = alias
    binding["prepareWholeDay"] = {"retainedDataType": reviewed_data_type} if channel else {"node": True}
    request["match_request_body"][field] = "" if empty_string else None
    if channel:
        request["match_request_body"]["dataType"] = reviewed_data_type
    source = {key: base.source[key] for key in ("menu_path", "menu_identity_sha256", "parser")}
    source["decoder_contract"] = {"profile": "whole_day_candidate"}
    source["whole_day_experiment"] = {"parent": dataset, "hypothesis": "empty_string" if empty_string else "null"}
    spec = replace(base, id=alias, name=base.name + "（整日候选）", path=None, status="candidate",
                   period={"kind": "day", "start": DAY, "end": DAY}, request=request, source=source, history=[])
    spec.check()
    return spec
