"""Build component candidates and release overlays from reviewed option values.

The supervisor supplies the complete values already bound to the day. Callers
retain the source evidence and exact values in private storage. This module
returns specs; it does not contact the website or change the production ledger.
"""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

from pmos import periods
from pmos.spec import DatasetSpec, SpecError


ROOT = Path(__file__).resolve().parent


def build_candidate(dataset: str, day: str, values: list[str]) -> DatasetSpec:
    contracts = json.loads((ROOT / "small_table_option_contracts.json").read_text(encoding="utf-8"))
    if dataset not in contracts:
        raise SpecError("heilongjiang_option_dataset_unreviewed")
    if periods.parse("day", day).isoformat() != day:
        raise SpecError("heilongjiang_option_day_invalid")
    if (not isinstance(values, list) or not values
            or any(type(value) is not str or not value.strip() for value in values)
            or len(set(values)) != len(values)):
        raise SpecError("heilongjiang_option_values_invalid")

    base = DatasetSpec.load(ROOT / "datasets" / f"{dataset}.json")
    contract = contracts[dataset]
    request = deepcopy(base.request)
    binding = request["prepare"][0]["args"]
    wire_field = contract["wire_field"]
    observed_wire_type = contract.get("observed_wire_type", "string")
    if (base.scopes and not base.keep_unscoped_legacy or base.period["kind"] != "day" or request["transport"] != "component"
            or "pagination" in request or request["prepare"][0]["script"] != "heilongjiang_bind_query"
            or base.source["binding_evidence"]["query_fields"].get(wire_field) != observed_wire_type
            or wire_field in request["match_request_body"]):
        raise SpecError("heilongjiang_option_base_contract_changed")

    option_template = "{scope[" + wire_field + "]}"
    binding["prepareOptionValue"] = option_template
    request["match_request_body"][wire_field] = option_template
    if "list_suffix" in contract:
        binding["dateOptionListPath"] = request["path"] + contract["list_suffix"]
        binding["dateOptionValueField"] = contract["list_value_field"]

    source = deepcopy(base.source)
    source.pop("scoped_decoder_contract", None)
    if dataset == "HL060":
        reviewed = source["decoder_contract"]["reviewed_profile"]
        reviewed["profiles"][reviewed["menus"][dataset]]["choice_field"] = "NAME"
    if contract.get("scoped_decoder") == "quarter_hour_numeric_strings":
        # The reviewed selected response and its table header run from 00:15 to 24:00.
        fields = [f"v{minute // 60:02d}{minute % 60:02d}" for minute in range(15, 1441, 15)]
        source["decoder_contract"] = {
            "profile": "flat", "field_sets": [fields], "string_fields": fields,
            "finite_numeric_fields": fields, "source_sha256": contract["scoped_decoder_source_sha256"],
        }
    candidate = DatasetSpec(
        id=base.id, name=base.name, status="candidate", period={**base.period, "start": day, "end": day},
        request=request, response=base.response, scopes=[{wire_field: value} for value in values],
        source=source, history=base.history,
    )
    candidate.check()
    return candidate


def build_production_spec(dataset: str, day: str, values: list[str]) -> DatasetSpec:
    """Build a private overlay that keeps the deployed default request intact."""
    candidate = build_candidate(dataset, day, values)
    base = DatasetSpec.load(ROOT / "datasets" / f"{dataset}.json")
    if base.status != "enabled":
        raise SpecError("heilongjiang_option_base_not_enabled")
    source = dict(base.source)
    if candidate.source["decoder_contract"] != base.source["decoder_contract"]:
        source["scoped_decoder_contract"] = candidate.source["decoder_contract"]
    updated = replace(
        base, path=None, keep_unscoped_legacy=True, scopes=candidate.scopes, source=source,
        scoped_request={key: candidate.request[key] for key in ("prepare", "match_request_body")},
    )
    updated.check()
    return updated
