"""Prepare private full-option overlays from reviewed native lists."""

from copy import deepcopy
from dataclasses import replace
from itertools import product
from pathlib import Path

from pmos.spec import DatasetSpec, SpecError


ROOT = Path(__file__).resolve().parent
CHANNELS = frozenset({"HL022", "HL030"})
NODES = frozenset({"HL024", "HL025", "HL062", "HL063"})


def _values(values, count):
    if (not isinstance(values, list) or len(values) != count
            or any(type(value) is not str or not value.strip() for value in values)
            or len(set(values)) != count):
        raise SpecError("heilongjiang_large_table_option_evidence_invalid")
    return values


def build_production_spec(dataset, values, *, data_types=None):
    """Keep the default request, then bind each reviewed native choice exactly."""
    if dataset not in CHANNELS | NODES:
        raise SpecError("heilongjiang_large_table_dataset_unreviewed")
    channel = dataset in CHANNELS
    if not channel and data_types is not None:
        raise SpecError("heilongjiang_large_table_unexpected_data_types")
    base = DatasetSpec.load(ROOT / "datasets" / f"{dataset}.json")
    request = deepcopy(base.request)
    prepare = request.get("prepare", [])
    wire = {"corridor", "dataType"} if channel else {"name"}
    date_keys = {"date", "mdate"} if channel else {"date"}
    if (base.status != "enabled" or base.scopes or base.period["kind"] != "day"
            or request["transport"] != "component" or "pagination" in request
            or set(request.get("match_request_body", {})) != date_keys or len(prepare) != 1
            or prepare[0].get("script") != "heilongjiang_bind_query"
            or any(base.source["binding_evidence"]["query_fields"].get(key) != "string" for key in wire)):
        raise SpecError("heilongjiang_large_table_base_contract_changed")
    binding = prepare[0]["args"]
    templates = {key: "{scope[" + key + "]}" for key in sorted(wire)}
    if channel:
        types = _values(data_types, 2)
        values = _values(values, 113)
        scopes = [{"corridor": corridor, "dataType": kind} for corridor, kind in product(values, types)]
        binding.update(prepareChannelScope=templates, channelTypeValues=list(types))
    else:
        scopes = [{"name": value} for value in _values(values, 705)]
        binding["prepareOptionValue"] = templates["name"]
        if dataset == "HL063" and (binding.get("dateOptionValueField") != "NAME"
                or binding.get("dateOptionListPath") != request["path"] + "NameList"):
            raise SpecError("heilongjiang_large_table_dated_list_unbound")
    request["match_request_body"].update(templates)
    spec = replace(base, path=None, scopes=scopes, keep_unscoped_legacy=True,
                   scoped_request={key: request[key] for key in ("prepare", "match_request_body")})
    spec.check()
    return spec
