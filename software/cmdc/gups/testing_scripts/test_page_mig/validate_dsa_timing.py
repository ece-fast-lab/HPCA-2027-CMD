#!/usr/bin/env python3
"""Parse and validate one DSA benchmark run, selecting DAMON or m5 counters.

Writes log_time.csv, log_time_timing.csv, log_time_snapshot.json and
timing_validation.json beside each workload's captured log_time.txt.
"""

import argparse
import json
from pathlib import Path

from parse_log import ParseError, parse_lines, save_details, save_to_csv


LIFECYCLE_STAGES = ("early_prepare", "dst_map", "src_map", "descriptor_release")


def lifecycle_stages(counters, prefix):
    keys = {prefix + stage + suffix for stage in LIFECYCLE_STAGES
            for suffix in ("_accu", "_cnt")}
    present = keys.intersection(counters)
    if present and present != keys:
        raise ValueError("incomplete DSA mapping lifecycle counters: " +
                         ", ".join(sorted(keys - present)))
    return LIFECYCLE_STAGES if present else ()


def settings(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def activity(path):
    return {key: int(value) for key, value in
            (line.split() for line in path.read_text().splitlines() if line.strip())}


def validate(root, folder):
    metadata = settings(root / "run_metadata.txt")
    policy = metadata["policy"]
    if policy not in ("damo", "static_m5"):
        raise ValueError("unsupported migration policy: " + policy)
    reason = "m5" if policy == "static_m5" else "damon"
    snapshot = parse_lines((folder / "log_time.txt").read_text().splitlines(), 32)
    save_to_csv(snapshot.counters, folder / "log_time.csv")
    save_details(snapshot, folder / "log_time_timing.csv")
    (folder / "log_time_snapshot.json").write_text(json.dumps(snapshot.metadata, indent=2) + "\n")
    raw = snapshot.counters
    prefix = "dsa_" + reason + "_"

    def n(name):
        return int(raw[prefix + name])

    summary = json.loads((folder / "copy_summary.json").read_text())
    profile = settings(folder / "profile_metadata.txt")
    batch = metadata["batch_size"]
    chunk = metadata["chunk_pages"]
    mode = metadata.get('mode')
    if mode not in ('4', '84'):
        raise ValueError('unsupported measured DSA mode: ' + str(mode))
    baseline = mode == '4'
    checks = {
        "requested_policy": profile.get("policy") == policy,
        "requested_chunk": profile.get("dsa_chunk_pages") == chunk,
        "requested_outer_batch": int(batch) in range(32, 513, 32),
        "requested_dsa_mode": mode in ('4', '84'),
        "profile_copy_mode": profile.get('copy_mode', '84') == mode,
        "profile_exit_zero": (folder / "profile_exit_status").read_text().strip() == "0",
        "copy_summary_valid": summary.get("valid") is True,
        "version_2_complete_snapshot": snapshot.metadata.get("format") == "MIGRATE_TIMING"
            and snapshot.metadata.get("version") == 2
            and snapshot.metadata.get("status") == "validated_frame"
            and not snapshot.metadata.get("warnings"),
        "positive_dsa_pages": n("dsa_pages") > 0,
        "no_cpu_or_cxl_copies_in_provider": n("cpu_pages") == n("cxl_pages") == 0,
        "no_fallback_or_copy_errors": n("fallback_batches") == n("fallback_pages")
            == n("copy_errors") == n("prepare_failures") == 0,
        "all_submitted_pages_completed": n("submitted_pages") == n("dsa_pages"),
        "all_submitted_chunks_succeeded": n("submitted_chunks") == n("completed_chunks")
            == n("success_chunks") > 0,
        "no_failed_or_unsubmitted_chunks": n("error_chunks") == n("unsubmitted_chunks") == 0,
        "ready_plus_polled_equals_completed": n("ready_chunks") + n("polled_chunks") == n("completed_chunks"),
        "per_folio_wait_and_remap_counts": n("wait_cnt") == n("remap_cnt") == n("dsa_pages"),
    }
    for phase in ("before", "loaded", "after"):
        actual = settings(folder / ("migration_settings_" + phase + ".txt"))
        expected = {"cxl_migrate_mode": "1", "cxl_offload_mode": mode,
                    "offload_migrate_batch_size": batch, "dsa_chunk_pages": chunk}
        checks["selectors_" + phase] = all(actual.get(key) == value for key, value in expected.items())
    if policy == "static_m5":
        checks["static_m5_chunk_32"] = chunk == "32"
        checks["manager_exit_zero"] = (folder / "manager_exit_status").read_text().strip() == "0"
        states = {}
        for phase in ("before", "loaded", "after"):
            state = json.loads((folder / ("static_m5_" + phase + ".json")).read_text())
            states[phase] = state
            checks["static_m5_safe_" + phase] = state.get("valid") is True and all(
                state["csr"][index] == 0 for index in ("8", "9", "24", "27"))
            if baseline:
                checks['baseline_queue_capacity_' + phase] = int(
                    state.get('dsa_queue', {}).get('max_batch_size', 0)) >= int(batch)
        checks["tracker_produced_pfns"] = states["after"]["csr"]["3"] > states["before"]["csr"]["3"]
    for stage in ("submit_chunk", "chunk_wait", "dma_cleanup", "observed_latency"):
        checks[stage + "_count_once_per_chunk"] = n(stage + "_cnt") == n("completed_chunks")
    required = ("batch", "unmap_prep", "unmap", "tlb_flush", "prepare", "submit", "wait",
                "release", "remap", "cleanup", "acquire", "reserve", "map_build",
                "submit_chunk", "chunk_wait", "dma_cleanup", "observed_latency")
    checks["required_stage_samples_present"] = all(
        n(stage + "_cnt") > 0 and n(stage + "_accu") > 0
        for stage in required if not (baseline and stage == 'unmap'))
    extended = lifecycle_stages(raw, prefix)
    if extended:
        checks["mapping_lifecycle_stage_samples_present"] = all(
            n(stage + "_cnt") > 0 and n(stage + "_accu") > 0
            for stage in extended if not (baseline and stage == 'early_prepare'))
        checks["mapping_attempts_cover_copied_pages"] = (
            min(n("dst_map_cnt"), n("src_map_cnt")) >= n("dsa_pages"))
        # Early upper-bound reservations may include pairs later excluded.
        checks["descriptor_releases_cover_completed_chunks"] = (
            n("descriptor_release_cnt") >= n("completed_chunks"))
        checks["early_prepare_nested_in_prepare"] = (
            n("early_prepare_accu") <= n("prepare_accu") and
            n("early_prepare_cnt") <= n("prepare_cnt"))
        units = {row["stage"]: row["count_unit"] for row in snapshot.timing
                 if row["backend"] == "dsa" and row["reason"] == reason}
        expected_units = (("early_prepare", "call"), ("dst_map", "page"),
                          ("src_map", "page"), ("descriptor_release", "descriptor"))
        checks["mapping_lifecycle_count_units"] = all(
            units.get(stage) == unit for stage, unit in expected_units)
    if baseline:
        checks['baseline_lifecycle_counters_present'] = bool(extended)
        checks['baseline_no_split_unmap'] = n('unmap_cnt') == n('unmap_accu') == 0
        checks['baseline_no_early_prepare'] = bool(extended) and n('early_prepare_cnt') == n('early_prepare_accu') == 0
        checks['baseline_one_group_per_provider_request'] = (
            n('submitted_chunks') == n('submit_cnt') == n('prepare_cnt') == n('acquire_cnt') ==
            n('reserve_cnt') == n('release_cnt'))
        checks['baseline_group_size_within_outer_batch'] = (
            0 < n('submitted_chunks') <= n('submitted_pages') <= int(batch) * n('submitted_chunks'))
        checks['baseline_one_mapping_per_copied_page'] = bool(extended) and (
            n('src_map_cnt') == n('dst_map_cnt') == n('dsa_pages'))
        checks['baseline_one_descriptor_per_group'] = bool(extended) and (
            n('descriptor_release_cnt') == n('submitted_chunks'))
    disjoint = ("unmap_prep", "unmap", "tlb_flush", "prepare", "submit", "wait", "release",
                "remap", "skipped_move", "cleanup")
    host_ns = sum(n(stage + "_accu") for stage in disjoint)
    checks["host_stages_fit_within_batch_total"] = host_ns <= n("batch_accu")
    before = activity(folder / "migrate_copy_before.txt")
    after = activity(folder / "migrate_copy_after.txt")
    delta = {key: after[key] - value for key, value in before.items()}
    checks["dsa_page_count_matches_activity_delta"] = n("dsa_pages") == delta["dsa_pages"]
    checks["no_global_cpu_cxl_fallback_or_errors"] = all(delta[key] == 0 for key in
        ("cpu_pages", "cxl_pages", "fallback_batches", "fallback_pages", "copy_errors"))
    checks["global_counters_monotonic"] = all(value >= 0 for value in delta.values())
    return {
        "result": str(folder), "policy": policy, "counter_prefix": prefix,
        "outer_batch": int(batch), "chunk_pages": int(chunk), "mode": int(mode),
        "completion_group": 'whole_eligible_batch' if baseline else 'chunk_pages',
        "average_pages_per_copy_group": n('submitted_pages') / n('submitted_chunks')
            if n('submitted_chunks') else None,
        "mapping_lifecycle": 'post_flush_full_batch_before_remap' if baseline else
            ("early_destination_pair_retirement" if extended else "legacy"),
        "passed": all(checks.values()), "checks": checks, "copy_delta": delta,
        "submitted_chunks": n("submitted_chunks"), "ready_chunks": n("ready_chunks"),
        "polled_chunks": n("polled_chunks"), "batch_total_seconds": n("batch_accu") / 1e9,
        "disjoint_host_stage_seconds": host_ns / 1e9,
        "stage_timings": [{"stage": stage, "total_ns": n(stage + "_accu"),
                           "count": n(stage + "_cnt"),
                           "average_ns": n(stage + "_accu") / n(stage + "_cnt")
                               if n(stage + "_cnt") else None}
                          for stage in required + ("skipped_move",) + extended],
        "limitations": "Validates capture/accounting, not independent data integrity. "
            "Observed latency includes queueing and delayed polling; stages include descheduling. "
            "HAPB status snapshots require a previously verified quiescent setup." +
            (" Baseline mapping, waiting and provider release precede remap; "
             "early_prepare and split unmap are intentionally zero. " if baseline else
             (" prepare includes early_prepare; map_build spans both phases. " if extended else "")) +
            (
             "dma_cleanup sums pair unmapping and descriptor release across wait/release; "
             "do not subtract it entirely from wait or add descriptor_release to it." if extended else ""),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="runner directory containing run_metadata.txt")
    parser.add_argument("--result-dir", type=Path, help="validate only this workload directory")
    args = parser.parse_args()
    folders = [args.result_dir] if args.result_dir else sorted(args.root.glob("[ac]u_iter*"))
    if not folders:
        parser.error("no workload directories found")
    failed = False
    for folder in folders:
        try:
            report = validate(args.root, folder)
        except (OSError, ValueError, KeyError, ParseError) as error:
            report = {"result": str(folder), "passed": False, "error": str(error)}
        (folder / "timing_validation.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, sort_keys=True))
        failed |= not report["passed"]
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
