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
ENTRY_HASH = ("a plain provider reports no registry entry hash (the engine builds its entries): nothing to "
              "compare (05 § describe)")

SKIPS: dict[str, str] = {
    "conformance/engine/test_adopt.py::test_en10_exclusive_collection_extra_child_is_drift": CHILDREN,
    "conformance/engine/test_engine.py::test_en15_codec_per_profile[gcp]": CODEC,
    "conformance/engine/test_engine.py::test_en16_one_encoding_per_backend": CODEC,
    "conformance/engine/test_errors.py::test_en30_transient_retried_with_the_same_client_token": TOKEN,
    "conformance/engine/test_errors.py::test_en31_throttled_family_adapts_and_respects_max_inflight": AIMD,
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
    "conformance/backend/test_contract_kit.py::test_extension_off_makes_every_extension_rpc_unimplemented":
        "switches the extension off itself (WP-06)",
    "conformance/sensitive/test_secrets.py::test_sc04_sink_written_before_row": SINKS,
    "conformance/sensitive/test_secrets.py::test_sc10_per_stack_decrypt_rights": KMS,
    "conformance/remote/test_remote.py::test_rv06_generated_secret_needs_decrypt_rights_on_the_producer_key": KMS,
    "conformance/remote/test_remote.py::test_rv10_publishing_through_a_secret_store": SINKS,
    "conformance/engine/test_registry_match.py::test_en54_provider_serving_another_entry": ENTRY_HASH,
    "conformance/engine/test_registry_match.py::test_en54_rows_of_removed_resources_count": ENTRY_HASH,
    "conformance/planfile/test_planfile.py::test_en54_": ENTRY_HASH,
    "conformance/rebuild/test_rebuild.py::test_en54_": ENTRY_HASH,
    "conformance/crash/test_en20.py::test_en20[C2-create-opaque]":
        TOKEN + ": a state_only object has no markers to be found by (WP-09: EN-20)",
    "conformance/crash/test_en20.py::test_en20[C4-create-opaque]":
        TOKEN + ": a state_only object has no markers to be found by (WP-09: EN-20)",
}


def reason_for(nodeid: str) -> str | None:
    for prefix, reason in SKIPS.items():
        if nodeid.startswith(prefix):
            return reason
    return None
