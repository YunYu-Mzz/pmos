"""Explicit, lazy decoder wiring for new-province sampling and production."""
from collections import defaultdict
from copy import deepcopy
import hashlib
from importlib import import_module
from types import MappingProxyType

from .faults import Fault

SAMPLING_DECODERS = MappingProxyType({"jilin": "pmos.adapters.jilin"})
MAX_PAGE_SET_BYTES = 64 * 1024 * 1024


def load_decoder(province):
    from .cli import PRODUCTION_PROVINCES, SAMPLING_PROVINCES
    if province not in SAMPLING_PROVINCES | PRODUCTION_PROVINCES or province not in SAMPLING_DECODERS:
        raise ValueError("sampling_decoder_not_registered")
    try:
        module = import_module(SAMPLING_DECODERS[province])
    except ImportError:
        raise ValueError("sampling_decoder_unavailable:" + province) from None
    if not callable(getattr(module, "decode", None)) or not callable(getattr(module, "decode_pages", None)):
        raise ValueError("sampling_decoder_interface_invalid")
    return module


class SampleDecoder:
    def __init__(self, module, selections):
        self.module = module
        self.selected_pages = defaultdict(set)
        for item in selections:
            if item.page is not None:
                self.selected_pages[self._key(item)].add(item.page)
        self.pages = defaultdict(dict)
        self.buffered_bytes = 0
        self.disabled_groups = set()
        self.aggregate = None

    @staticmethod
    def _key(item):
        return item.spec.id, item.period, item.dimensions_key

    @staticmethod
    def validate_contract(item):
        contract = item.spec.source.get("decoder_contract")
        if not isinstance(contract, dict) or not contract or contract.get("shape") == "unreviewed":
            raise ValueError("sampling_decoder_contract_required")

    def select(self, item):
        self.item = item
        self.aggregate = None

    def decode(self, raw):
        item = self.item
        contract = deepcopy(item.spec.source["decoder_contract"])
        contract.pop("source_sha256", None)  # Reconnaissance SHA is not this new original.
        contract["expected_period"] = item.period
        if item.page is not None:
            contract.update(request_page=item.page, request_page_size=item.spec.request["pagination"].get("page_size", 20))
        try:
            parsed = self.module.decode(raw, contract)
            if not callable(getattr(parsed, "summary", None)):
                raise ValueError()
            if item.page is not None:
                self._merge_pages(item, raw, contract)
            return parsed
        except Fault:
            raise
        except Exception:
            raise Fault("sampling_decode_failed", "site_data") from None

    def _merge_pages(self, item, raw, contract):
        key = self._key(item)
        selected = self.selected_pages[key]
        if key in self.disabled_groups or max(selected) != len(selected):
            # decode_pages numbers receipts from 1. Sparse selections stay page samples.
            return
        pages = self.pages[key]
        if self.buffered_bytes + len(raw) > MAX_PAGE_SET_BYTES:
            self.disabled_groups.add(key)
            self.buffered_bytes -= sum(len(row["raw"]) for row in self.pages.pop(key).values())
            return
        pages[item.page] = {"raw": raw, "sha256": hashlib.sha256(raw).hexdigest()}
        self.buffered_bytes += len(raw)
        if pages.keys() != selected:
            return
        contract.pop("request_page")
        try:
            merged = self.module.decode_pages([pages[n] for n in sorted(pages)], contract)
            self.aggregate = merged.summary()
        finally:
            self.buffered_bytes -= sum(len(row["raw"]) for row in self.pages.pop(key).values())
