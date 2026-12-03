"""Code-owned registration for the shared sampling and production gates."""
from dataclasses import dataclass
from importlib import import_module
from types import MappingProxyType

NAVIGATION_KEY = "_pmos_navigation"
REQUEST_OUTSIDE_SCOPE = "sampling_request_outside_scope"
OPTION_LIST_EMPTY_FAULT = "heilongjiang_query_option_list_empty"
OPTION_NOT_LISTED_FAULT = "heilongjiang_query_option_not_listed"
OPTION_CONTROL_CHANGED = "heilongjiang_query_option_control_changed"
QUERY_HOOK_UNAVAILABLE = "production_query_hook_unavailable"


@dataclass(frozen=True)
class OptionListRetry:
    datasets: frozenset[str]
    days: int
    interval_seconds: int
    max_retries: int


@dataclass(frozen=True)
class GateRegistration:
    decoder_module: str
    navigation_class: str
    instance_directory: str
    navigation_stages: int = 6
    sampling_navigation: bool = False
    navigation_default: bool = True
    legacy_navigation_key: str | None = None
    reviewed_disclosure_navigation: bool = False
    decoder_bridge: str | None = None
    bind_empty_period: bool = False
    quarantine_reasons: frozenset[str] = frozenset()
    accept_consumed_quarantine: bool = False
    accept_any_decoder_quarantine: bool = False
    pause_consumed_with_original: bool = False
    navigation_business_status_allowlist: frozenset[tuple[str, str]] = frozenset()
    navigation_auth_paths: frozenset[str] = frozenset()
    navigation_tolerate_side_business_status: bool = False
    production_preparation_faults: frozenset[str] = frozenset()
    production_unsent_retry_faults: frozenset[str] = frozenset()
    production_recent_first_datasets: frozenset[str] = frozenset()
    production_recent_first_days: int = 0
    release_hold_resets_unsent_streak: bool = False
    production_empty_response_retry_datasets: frozenset[str] = frozenset()
    # GATE-92: the worker itself releases a proven empty answer once per identity,
    # at most this many per rolling hour (0 = only the manual review).
    production_empty_response_auto_retry_per_hour: int = 0
    production_suppress_initial_defaults: bool = False
    production_reject_unhooked_foreign_datasets: bool = False
    production_target_start_timeout_seconds: float | None = None
    production_guard_request_gone_limit: int | None = None
    production_entry_remount_max_seconds: int | None = None
    production_legacy_default_remount_max_seconds: int | None = None
    production_entry_drain_seconds: float | None = None
    production_legacy_default_unsent_retry_datasets: frozenset[str] = frozenset()
    production_option_list_empty_limit: int | None = None
    production_reuse_empty_option_list: bool = False
    production_option_list_retry: OptionListRetry | None = None
    production_scoped_options: bool = False
    production_multi_field_options: bool = False
    production_directory_scans: frozenset[str] = frozenset()
    production_candidate_runs: bool = False
    production_directory_evidence: bool = False
    production_menu_observation: bool = False
    navigation_inspection_script: str | None = None
    navigation_inspection_directory_snapshots: bool = False
    navigation_inspection_target_prefixes: tuple[str, ...] = ()
    production_query_hook_script: str | None = None
    directory_file: bool = False
    production_directory_files: frozenset[str] = frozenset()
    production_early_rechecks: bool = False
    production_directory_ownership: bool = False
    production_directory_configured_zeros: frozenset[str] = frozenset()
    shared_directory_paths: frozenset[str] = frozenset()
    production_directory_empty_configurations: frozenset[str] = frozenset()
    production_last_scope_datasets: frozenset[str] = frozenset()
    production_last_default_datasets: frozenset[str] = frozenset()

    def navigation(self):
        module_name, class_name = self.navigation_class.split(":")
        try:
            module = import_module(module_name)
        except ImportError:
            raise ValueError("province_navigation_unavailable:" + self.instance_directory) from None
        navigator = getattr(module, class_name, None)
        if not all(callable(value) for value in (getattr(navigator, "ensure_frame", None),
                                                  getattr(module, "navigation_plan", None),
                                                  getattr(module, "same_route", None))):
            raise ValueError("province_navigation_interface_invalid:" + self.instance_directory)
        return module, navigator

    def plan(self, spec):
        module, _ = self.navigation()
        return module.navigation_plan(spec)

    def select_frame(self, page, province, gate):
        _, navigator = self.navigation()
        if self.reviewed_disclosure_navigation:
            from .browser.disclosure_navigation import reviewed_disclosure_navigator

            navigator = reviewed_disclosure_navigator(navigator)
        select = navigator(page, province, gate).ensure_frame
        if self.legacy_navigation_key is None:
            return select

        async def select_legacy(request):
            # The province's existing navigator still reads its original key and
            # augments the same request with the wire pager fields.
            request[self.legacy_navigation_key] = request[NAVIGATION_KEY]
            try:
                return await select(request)
            finally:
                request.pop(self.legacy_navigation_key, None)

        return select_legacy

    def same_route(self, url, expected, origin):
        module, _ = self.navigation()
        return module.same_route(url, expected, origin)

    def preparation_stages(self, request):
        # Each stage uses the province policy's existing request timeout.
        return self.navigation_stages if request.get(NAVIGATION_KEY) else 3


PROVINCE_GATES = MappingProxyType({
    "jilin": GateRegistration(
        "pmos.adapters.jilin", "pmos.browser.jilin_navigation:JilinNavigation", "jilin",
        quarantine_reasons=frozenset({"jilin_object_rows_required"}),
        production_preparation_faults=frozenset({
            REQUEST_OUTSIDE_SCOPE,
            "jilin_date_form_changed", "jilin_date_form_range_not_blank", "jilin_date_input_changed",
            "jilin_date_range_requires_preselected_bounds", "jilin_native_control_event_unbound",
            "jilin_native_date_model_changed", "jilin_native_date_model_not_stable", "jilin_native_date_picker_missing",
            "jilin_native_date_view_not_ready", "jilin_native_page_control_missing", "jilin_native_page_info_missing",
            "jilin_native_page_size_unlisted", "jilin_native_page_target_unavailable", "jilin_native_pager_state_changed",
            "jilin_page_size_requires_preselection", "jilin_unique_pager_required", "jilin_unique_query_button_required",
        }),
    ),
    "heilongjiang": GateRegistration(
        "pmos.adapters.heilongjiang", "pmos.browser.heilongjiang_navigation:HeilongjiangNavigation", "heilongjiang",
        navigation_stages=7, sampling_navigation=True, navigation_default=False,
        legacy_navigation_key="_heilongjiang_navigation", decoder_bridge="pmos.adapters.heilongjiang_gate",
        reviewed_disclosure_navigation=True,
        bind_empty_period=True,
        # Older manifests did not identify the failing stage. These codes were emitted by the decoder.
        quarantine_reasons=frozenset({
            "heilongjiang_candidate_nonempty_fields_unreviewed", "heilongjiang_small_table_plan_interval_changed",
            "heilongjiang_small_table_reviewed_profile_and_bindings_required",
        }),
        accept_consumed_quarantine=True,
        accept_any_decoder_quarantine=True,
        pause_consumed_with_original=True,
        navigation_business_status_allowlist=frozenset({
            ("/px-service-omemberregister-sncyh/powerUser/showSelfDisciplineDialog", "303"),
        }),
        navigation_auth_paths=frozenset({
            "/px-common-habit/user/menu/default",
            "/px-common-mpush/message/log/queryByUserId",
            "/px-common-authcenter/sys/user/currentUser/get",
            "/px-common-authcenter/auth/v2/menu/tree",
            "/px-service-omemberregister-sncyh/powerUser/showSelfDisciplineDialog",
            "/px-common-authcenter/auth/v2/isRegisterCsg",
        }),
        navigation_tolerate_side_business_status=True,
        production_unsent_retry_faults=frozenset({"heilongjiang_report_content_not_ready"}),
        production_recent_first_datasets=frozenset({"HL022", "HL030", "HL024", "HL025", "HL062"}),
        production_recent_first_days=3,
        release_hold_resets_unsent_streak=True,
        production_empty_response_retry_datasets=frozenset({
            "HL002", "HL006", "HL009", "HL015", "HL022", "HL024", "HL025", "HL030",
            "HL033", "HL042", "HL046", "HL051", "HL052", "HL060", "HL062",
        }),
        # User 2026-11-30: retry a proven 0-byte answer automatically once; a second one waits for review.
        production_empty_response_auto_retry_per_hour=6,
        production_suppress_initial_defaults=True,
        production_reject_unhooked_foreign_datasets=True,
        production_target_start_timeout_seconds=120,
        production_guard_request_gone_limit=3,
        production_entry_remount_max_seconds=6 * 60,
        production_legacy_default_remount_max_seconds=10 * 60,
        production_entry_drain_seconds=10,
        production_legacy_default_unsent_retry_datasets=frozenset({"HL030"}),
        production_option_list_empty_limit=30,
        production_reuse_empty_option_list=True,
        production_option_list_retry=OptionListRetry(
            frozenset({"HL014", "HL022", "HL030", "HL044", "HL045", "HL046", "HL047", "HL048", "HL049", "HL050",
                       "HL051", "HL052", "HL060", "HL061", "HL063"}),
            days=3, interval_seconds=6 * 3600, max_retries=4),
        production_scoped_options=True,
        production_multi_field_options=True,
        production_directory_scans=frozenset({"HL236"}),
        production_candidate_runs=True,
        production_directory_evidence=True,
        production_menu_observation=True,
        navigation_inspection_script="heilongjiang_inspect_directory",
        navigation_inspection_directory_snapshots=True,
        navigation_inspection_target_prefixes=("/px-settlement-infpubquery/ipDisclosureApply/getData",),
        production_query_hook_script="heilongjiang_bind_query",
        directory_file=True,
        production_directory_files=frozenset({"HL236"}),
        production_early_rechecks=True,
        production_last_scope_datasets=frozenset({"HL024", "HL025", "HL062"}),
        production_last_default_datasets=frozenset({"HL005", "HL006", "HL007", "HL008", "HL009"}),
        production_directory_ownership=True,
        production_directory_configured_zeros=frozenset({"HL178", "HL231", "HL233", "HL283", "HL290"}),
        shared_directory_paths=frozenset({
            "/px-settlement-infpubquery/ipDisclosureApply/getData",
            "/px-settlement-infpubquery/ipDisclosureApply/getDataJY",
            "/px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply",
        }),
        # HL-5j: neither the retained configuration nor the menu tree supplies
        # a column for these nine datasets. Only their explicit empty-listing
        # contracts may run until the new column is independently reviewed.
        production_directory_empty_configurations=frozenset({
            "HL098", "HL174", "HL175", "HL176", "HL177", "HL180", "HL182", "HL183", "HL184",
        }),
        production_preparation_faults=frozenset({
            REQUEST_OUTSIDE_SCOPE, QUERY_HOOK_UNAVAILABLE,
            "component_missing", "preflight_condition_unmet", "prepare_step_timeout", "prepare_wait_timeout",
            "heilongjiang_entry_menu_not_ready", "heilongjiang_menu_ambiguous", "heilongjiang_menu_not_loaded",
            "heilongjiang_menu_open_failed", "heilongjiang_menu_tree_truncated", "heilongjiang_report_content_not_ready",
            "heilongjiang_report_frame_ambiguous", "heilongjiang_report_frame_not_ready",
            "heilongjiang_report_selection_not_ready",
            "heilongjiang_query_button_not_unique", "heilongjiang_query_component_missing",
            "heilongjiang_query_date_control_changed", "heilongjiang_query_menu_changed",
            "heilongjiang_query_page_size_unavailable", "heilongjiang_query_pager_not_unique",
            "heilongjiang_query_route_changed", "heilongjiang_query_view_not_unique",
            OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT, "heilongjiang_query_option_list_not_confirmed",
            OPTION_CONTROL_CHANGED, "heilongjiang_query_view_changed",
        }),
    ),
})
SAMPLING_PROVINCES = PRODUCTION_PROVINCES = frozenset(PROVINCE_GATES)


def registration(province):
    try:
        return PROVINCE_GATES[province]
    except KeyError:
        raise ValueError("province_gate_not_registered:" + province) from None
