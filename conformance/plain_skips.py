"""Tests that need the buldoz.v1 extension, skipped in the extension-off run
(BULDOZ_TEST_EXTENSION=off, step 17). Keys are pytest node-id prefixes
(relative to the repository root); each reason names what a plain provider
lacks (05 § Operation mapping). Mirrored in docs/plan/step17-plain.md
§ Extension-only tests; the degraded behaviour itself is tested by WP-*
(conformance/plain)."""

from __future__ import annotations

CHILDREN = "no children_of fallback: exclusive collections are not listed through their parent (WP-05)"
CODEC = "one ownership codec per plain provider (the overlay's): no per-instance codec from WhoAmI"
TOKEN = "no client token on a plain provider (WP-09: EN-30)"
AIMD = "no op families or rate limits from Describe: plain providers get the concurrency cap only (WP-06)"
ETAG = "no etag precondition on a plain provider: a concurrent change is not detected at apply (WP-09)"
EVENTS = "no change events from a plain provider: freshness is max_age only (WP-09: EN-41, DR-05)"
BY_IDS = "by_ids is one ReadResource per row, not a batched list (WP-09: EN-40)"
STEPS = "no composite steps on a plain provider: the whole resource is one ApplyResourceChange (WP-04)"
LRO = "no LRO token from a plain provider: nothing to resume, recover lists by markers (WP-03)"
LEASE = ("a plain provider waits inside its call (internal polling): the engine cannot stop it at the lease "
         "deadline")
UNOWNED = "no unowned_since selector on a plain provider: no orphan-suspect listing"
KMS = "stack keys wrapped by a backend KMS need a Buldoz provider (kms wrap/unwrap have no tfplugin fallback)"
SINKS = "secret sinks need a Buldoz provider (put_secret / secret_meta have no tfplugin fallback)"
SECRETS = ("the suite's program reads db_password from the fake's secret store: get_secret has no tfplugin "
           "fallback (secret stores need a Buldoz provider); per-phase instances: WP-07")
BLOCKING = ("a plain provider waits inside its call (internal polling): a run abort cannot stop the call "
            "already running")
EXTENSION_KIT = "the contract kit's extension checks drive buldoz.v1 RPCs (CF-02; plain_check_* run in plain mode)"
OWNED_TYPES = "no owned_types index on a plain provider (05 § Operation mapping): rebuild lists every type"
TAGLESS_KEY = ("a lost create of a tagless type whose identity the provider generates: a plain provider finds it "
               "by markers or identity only, not by natural key (05 § identify: client-token recovery lost)")
READ_BY_IDENTITY = ("the overlay's identity of the type is its natural key: a plain provider reads the object by "
                    "identity at once, so no search lags (the test's premise)")
READ_BACK = ("a plain provider reads the object back after its update (as Terraform providers do): the lagging "
             "update result (`lag results`) never reaches the engine")
NEXT_RUN_LAG = ("a plain provider reads the object back after its write (as Terraform providers do): that read, "
                "and the apply's settle reads after it (EN-45), take the fake's lagging reads before the next run")
SIM = ("every seed draws extension-only features (secret sinks of fake:Secretive, LRO polls and C3 crashes of "
       "fake:Slow, composite steps, client tokens), judged by the extension's invariants. Plain mode: WP-* and "
       "the engine suites")
PERMISSIONS = ("the permissions capability (Permissions, RenderPermissionDocuments, CheckPermissions) is a "
               "buldoz.v1 service: a plain provider is taken at overlay level (PM-11), nothing renders or enforces")
ENTRY_HASH = ("a plain provider reports no registry entry hash (the engine builds its entries): nothing to "
              "compare (05 § describe)")
FUNCTION_HASH = ("a plain provider lists no function entry hash (the engine builds its entries from the "
                 "recording): nothing to compare (20 § Hash check)")
FUNCTION_EXTENSION = "compares the plain path with the extension's CallFunctions (FN-10)"
RETRIES_INSIDE = ("a plain provider sends a throttled call again inside (05 § Errors in fallback, WP-16): the "
                  "engine never sees the injected throttles whose retries the test counts")
PROGRESS = ("no Progress from a plain provider (05 § observe, silence timeout): its listing keeps the call "
            "timeout as a whole")

SKIPS: dict[str, str] = {
    "conformance/rebuild/test_rebuild_sweep.py::test_rb17_a_listing_that_keeps_progressing_outlasts_the_call_timeout":
        PROGRESS,
    "conformance/engine/test_adopt.py::test_en10_exclusive_collection_extra_child_is_drift": CHILDREN,
    "conformance/engine/test_engine.py::test_en15_codec_per_profile[gcp]": CODEC,
    "conformance/engine/test_engine.py::test_en16_one_encoding_per_backend": CODEC,
    "conformance/engine/test_errors.py::test_en30_transient_retried_with_the_same_client_token": TOKEN,
    "conformance/engine/test_errors.py::test_en31_throttled_family_adapts_and_respects_max_inflight": AIMD,
    "conformance/drift/test_observe_retry.py::test_en55_throttled_past_max_attempts_is_incomplete_and_strict_refuses":
        RETRIES_INSIDE,
    "conformance/rebuild/test_rebuild_sweep.py::test_rb12_throttled_listings_are_retried": RETRIES_INSIDE,
    "conformance/engine/test_errors.py::test_en33_changed_during_apply_stops_the_action": ETAG,
    "conformance/engine/test_errors.py::test_en33_foreign_change_only_retries_with_the_new_etag": ETAG,
    "conformance/drift/test_drift.py::test_dr01_drift_rows_are_reverted_or_fail_strict[exclusive_extra_child]":
        CHILDREN,
    "conformance/drift/test_drift.py::test_dr07_unverified_rows_update_without_strict_failure":
        CHILDREN + " (its stack has rules to rebuild)",
    "conformance/drift/test_freshness.py::test_en41_fresh_rows_are_not_read_stale_ones_are": BY_IDS,
    "conformance/drift/test_freshness.py::test_en41_event_invalidation_forces_a_read": EVENTS,
    "conformance/drift/test_freshness.py::test_en41_expired_event_history_makes_every_row_stale": EVENTS,
    "conformance/drift/test_freshness.py::test_dr05_auto_reads_bulk_per_type_and_non_bulk_past_max_age":
        CHILDREN + "; " + BY_IDS,
    "conformance/drift/test_freshness.py::test_en42_partial_observation_concludes_no_absence":
        BY_IDS + " (the test fails the batched by-id list)",
    "conformance/credentials/": SECRETS,
    "conformance/rebuild/test_rebuild.py::test_rb01_every_type_but_state_only_with_the_ir":
        CHILDREN + " (WP-05 rebuilds the other types)",
    "conformance/rebuild/test_rebuild.py::test_rb01_without_the_ir": CHILDREN + " (WP-05 rebuilds the other types)",
    "conformance/rebuild/test_rebuild.py::test_rb02_plan_after_rebuild_only_unverified_write_only": CHILDREN,
    "conformance/rebuild/test_rebuild.py::test_rb06_exclusive_children_through_the_parent": CHILDREN,
    "conformance/rebuild/test_rebuild.py::test_rb07_digest_addresses": CODEC + " (hashed addresses: gcp profile)",
    "conformance/rebuild/test_rebuild.py::test_rb08_address_field_restores_the_address":
        CODEC + " (hashed addresses: gcp profile)",
    "conformance/crash/test_crash.py::test_en21_untagged_object_is_an_orphan_suspect_never_deleted": UNOWNED,
    "conformance/crash/test_crash.py::test_en22_composite_crash_between_steps_resumes_the_rest": STEPS,
    "conformance/crash/test_crash.py::test_en23_failed_step_leaves_partial_and_blocks_dependents": STEPS,
    "conformance/crash/test_crash.py::test_en23_tag_call_failing_inside_create_keeps_the_object": STEPS,
    "conformance/crash/test_crash.py::test_en24_rejected_token_falls_back_to_the_journaled_identifier": LRO,
    "conformance/crash/test_crash.py::test_en25_lro_resumed_from_the_journaled_token": LRO,
    "conformance/crash/test_crash.py::test_en51_": LRO,
    "conformance/engine/test_lost_operation.py": LRO,
    "conformance/crash/test_crash.py::test_en26_no_cloud_call_after_the_lease_deadline": LEASE,
    "conformance/engine/test_lifecycle_only.py::test_en39_delete_timeout_of_a_removed_resource_comes_from_its_row":
        "a plain provider polls a long-running delete inside its call: the engine's delete deadline cannot stop "
        "it (the provider's own LRO limit does)",
    "conformance/crash/test_crash.py::test_en29_": SINKS,
    "conformance/backend/test_contract_kit.py::test_cf02_extension_mode": "tests the extension itself (CF-02)",
    "conformance/backend/test_contract_kit.py::test_cf02_permissions_check_catches_a_write_for_observe":
        "tests the extension itself (CF-02, the permissions capability)",
    "conformance/backend/test_contract_kit.py::test_extension_off_makes_every_extension_rpc_unimplemented":
        "switches the extension off itself (WP-06)",
    "conformance/sensitive/test_secrets.py::test_sc04_sink_written_before_row": SINKS,
    "conformance/project/test_pp09_secrets.py::test_pp09_sink_goes_through_the_sinks_backend_not_the_worker": SINKS,
    "conformance/sensitive/test_secrets.py::test_sc10_per_stack_decrypt_rights": KMS,
    "conformance/remote/test_remote.py::test_rv06_generated_secret_needs_decrypt_rights_on_the_producer_key": KMS,
    "conformance/remote/test_remote.py::test_rv10_publishing_through_a_secret_store": SINKS,
    "conformance/engine/test_registry_match.py::test_en54_provider_serving_another_entry": ENTRY_HASH,
    "conformance/permissions/test_provider_level.py::": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm13_plan_artifact_permissions_under_plan_hash": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_defaults_no_field_no_check_call": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm08_": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm09_": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm10_": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm14_": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_permissions_check_command": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm15_": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_policy_text_output": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm17_": PERMISSIONS,
    "conformance/permissions/test_checks.py::test_pm05_": PERMISSIONS,
    "conformance/engine/test_registry_match.py::test_en54_rows_of_removed_resources_count": ENTRY_HASH,
    "conformance/planfile/test_planfile.py::test_en54_": ENTRY_HASH,
    "conformance/rebuild/test_rebuild.py::test_en54_": ENTRY_HASH,
    "conformance/backend/test_contract_kit.py::test_cf02_lists_lagging_behind_creates_are_waited_for[check_":
        EXTENSION_KIT,
    "conformance/backend/test_contract_kit.py::test_cf02_throttled_answers_are_asked_again[check_": EXTENSION_KIT,
    "conformance/backend/test_contract_kit.py::test_cf02_every_check_deletes_what_it_created[check_": EXTENSION_KIT,
    "conformance/engine/test_errors.py::test_create_of_an_unfindable_type_made_then_failed_is_a_reported_orphan":
        UNOWNED,
    "conformance/engine/test_create_outcome.py::test_a_sink_write_failing_after_the_create_never_orphans_the_object":
        SINKS,
    "conformance/engine/test_create_outcome.py::test_a_create_whose_polls_fail_stays_open_and_is_recovered": LRO,
    "conformance/engine/test_sim_findings.py::test_f9_": SINKS,
    "conformance/engine/test_sim_findings.py::test_f15_": ETAG + " (the lost update's retry is not refused)",
    "conformance/crash/test_crash.py::test_f13_": SINKS,
    "conformance/engine/test_review_core.py::test_a_partial_composite_with_a_path_converged_outside": STEPS,
    "conformance/engine/test_review_core.py::test_a_store_consistency_error_stops_the_actions_already_running":
        BLOCKING,
    "conformance/engine/test_tagless.py::test_en47_lost_create_answer_on_a_tagless_type_is_ours": TAGLESS_KEY,
    "conformance/engine/test_lag.py::test_en44_lost_create_response_waits_for_the_lagging_list": READ_BY_IDENTITY,
    "conformance/engine/test_lag.py::test_en44_without_the_declaration_the_lagging_list_reads_as_foreign":
        READ_BY_IDENTITY,
    "conformance/engine/test_lag.py::test_en45_without_the_declaration_the_stale_read_back_is_a_suspect": READ_BACK,
    "conformance/engine/test_lag.py::test_en57_a_stale_read_right_after_the_apply_is_read_again": NEXT_RUN_LAG,
    "conformance/engine/test_lag.py::test_en57_a_plan_reads_again_too": NEXT_RUN_LAG,
    "conformance/engine/test_lag.py::test_en57_an_object_missing_right_after_its_create_is_read_again": NEXT_RUN_LAG,
    "conformance/engine/test_lag.py::test_en57_outside_the_window_the_stale_read_is_drift": NEXT_RUN_LAG,
    "conformance/engine/test_lag.py::test_en57_refresh_writes_the_settled_observation": NEXT_RUN_LAG,
    "conformance/engine/test_lag.py::test_en58_": STEPS,
    "conformance/rebuild/test_rebuild.py::test_rb15_a_lagging_owner_list_and_a_lookup_by_key[True]":
        READ_BY_IDENTITY + " (a lookup by key is a ReadResource, which `list_lag lookups` does not delay)",
    "conformance/rebuild/test_rebuild_sweep.py::test_rb10_": OWNED_TYPES,
    "conformance/rebuild/test_rebuild_sweep.py::test_rb13_": OWNED_TYPES,
    "conformance/crash/test_move_stacks.py::test_mv14_digest_markers": CODEC + " (digest markers: gcp profile)",
    "conformance/sim/": SIM,
    "conformance/crash/test_en20.py::test_en20[C2-create-opaque]":
        TOKEN + ": a state_only object has no markers to be found by (WP-09: EN-20)",
    "conformance/crash/test_en20.py::test_en20[C4-create-opaque]":
        TOKEN + ": a state_only object has no markers to be found by (WP-09: EN-20)",
    "conformance/backend/test_fn09_kit.py::test_fn09_an_impure_function_fails_the_kit[extension": EXTENSION_KIT,
    "conformance/backend/test_fn09_kit.py::test_fn09_declarations_other_than_the_bundles_fail_the_kit[extension":
        EXTENSION_KIT,
    "conformance/backend/test_fn09_kit.py::test_fn09_a_hash_other_than_the_bundles_fails_the_kit": FUNCTION_HASH,
    "conformance/functions/test_fn03_provider.py::test_fn11_": FUNCTION_HASH,
    "conformance/plain/test_fn10_call_function.py::test_fn10_the_extension_gives_the_same_values": FUNCTION_EXTENSION,
}


def reason_for(nodeid: str) -> str | None:
    for prefix, reason in SKIPS.items():
        if nodeid.startswith(prefix):
            return reason
    return None
