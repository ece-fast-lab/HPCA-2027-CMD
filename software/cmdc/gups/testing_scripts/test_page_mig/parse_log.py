#!/usr/bin/env python3
"""Extract migration timing counters from a captured kernel log.

The original ``parse_log.py /path/log_time`` interface and Name,Value CSV
remain supported. Versioned frames are validated before any output is written.
Legacy logs retain the old suffix-based selection, explicitly marked unsafe.
"""

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path


NUMBER = re.compile(r"\b([A-Za-z_]\w*):\s*(\d+)\b")

# Legacy elapsed counters are nanoseconds. Event counts deliberately differ:
# a folio attempt, a check, a batch and a successfully migrated page are not
# interchangeable denominators.
LEGACY_COUNTS = {
    "offload_all": "successful_base_pages",
    "offload_unmap_loop": "batches",
    "offload_new_folio": "allocation_attempts",
    "offload_trylock_src": "trylock_attempts",
    "offload_test_mlock_src": "mlock_checks",
    "offload_test_wb_src": "writeback_checks",
    "offload_get_src_vma": "anon_vma_attempts",
    "offload_new_record": "metadata_records",
    "offload_try_mig": "try_to_migrate_calls",
    "offload_unmap_call": "folio_prepare_attempts",
    "offload_unmap_flush": "flush_calls",
    "offload_move_loop": "batches",
    "offload_move_call": "ordinary_folio_move_attempts",
    "offload_move_copy": "folio_move_attempts",
    "offload_add_dst_lru": "folios",
    "offload_lru_add_drain": "drain_calls",
    "offload_move_remove_pte": "remap_calls",
    "offload_move_unlock_dst": "folios",
    "offload_move_unlock_src": "folios",
    "offload_migrate_folio_done": "folios",
    "offload_move_clean_call": "cleanup_calls",
    "offload_move_clean_loop": "cleanup_loops",
    "offload_issue": "legacy_fpga_issues",
    "offload_postwork_check_done": "legacy_fpga_completion_checks",
}


class ParseError(ValueError):
    """The input does not contain a usable timing snapshot."""


@dataclass
class Snapshot:
    counters: dict = field(default_factory=dict)
    timing: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


def parse_legacy(lines, cpus):
    """Preserve the historical selection; no reliable framing exists here."""
    counters = defaultdict(int)
    selected = lines[-3 * cpus:]
    matched = 0
    for line in selected:
        pairs = NUMBER.findall(line)
        if pairs:
            matched += 1
        for key, value in pairs:
            counters[key] += int(value)
    if not any(key.endswith("_accu") for key in counters):
        raise ParseError("no migration timing counters found")
    warning = (
        "Unframed legacy log: selected the last %d lines for %d CPUs. "
        "Completeness, duplicate snapshots, and CPU-local timestamp corruption "
        "cannot be validated; these values are raw historical counters."
    ) % (3 * cpus, cpus)
    return Snapshot(dict(counters), [], {
        "format": "legacy", "status": "legacy_unvalidated",
        "legacy_cpus": cpus, "selected_lines": len(selected),
        "matched_lines": matched, "warnings": [warning],
    })


MARKER = "MIGRATE_TIMING "
ATTR = re.compile(r"([A-Za-z_]\w*)=([A-Za-z_0-9]+)")
COUNTER = re.compile(r"([A-Za-z_]\w*):\s*(\d+)")
U64_MAX = (1 << 64) - 1


def parse_attributes(payload, required, counter=False):
    attributes = {}
    for match in ATTR.finditer(payload):
        key, value = match.groups()
        if key in attributes:
            raise ParseError("duplicate metadata key: " + key)
        attributes[key] = value
    remainder = ATTR.sub("", payload)
    if counter:
        remainder = COUNTER.sub("", remainder)
    if remainder.strip():
        raise ParseError("malformed timing record: " + payload)
    if set(attributes) != set(required):
        raise ParseError("unexpected or missing metadata: " + payload)
    return attributes


def natural(attributes, key):
    value = attributes[key]
    if not value.isdigit():
        raise ParseError("%s must be an unsigned integer" % key)
    return int(value)


def parse_frame(lines):
    # Select the newest BEGIN by log order. An incomplete newest frame must
    # fail rather than silently reporting a stale, earlier complete snapshot.
    markers = [line.split(MARKER, 1)[1] for line in lines if MARKER in line]
    begins = [i for i, line in enumerate(markers) if line.startswith("BEGIN ")]
    if not begins:
        raise ParseError("timing markers found without a BEGIN record")
    selected = markers[begins[-1]:]
    begin = parse_attributes(selected[0][6:],
                             ("version", "snapshot", "records", "unit"))
    if begin["version"] != "2" or begin["unit"] != "ns":
        raise ParseError("unsupported timing format/version or time unit")
    snapshot_id = natural(begin, "snapshot")
    expected = natural(begin, "records")
    counters = {}
    metadata = {}
    ended = False
    for line in selected[1:]:
        if ended:
            raise ParseError("timing records found after END")
        if line.startswith("END "):
            end = parse_attributes(line[4:], ("version", "snapshot", "records"))
            if any(end[key] != begin[key] for key in ("version", "snapshot", "records")):
                raise ParseError("END metadata does not match BEGIN")
            if len(counters) != expected:
                raise ParseError("expected %d records, received %d" % (expected, len(counters)))
            ended = True
            continue
        if not line.startswith("DATA "):
            raise ParseError("unknown timing record: " + line)
        data = parse_attributes(line[5:],
                                ("snapshot", "record", "backend", "reason", "unit", "count_unit"),
                                counter=True)
        if natural(data, "snapshot") != snapshot_id:
            raise ParseError("DATA snapshot identity does not match BEGIN")
        if natural(data, "record") != len(counters):
            raise ParseError("missing, duplicate, or out-of-order DATA record")
        matches = list(COUNTER.finditer(line))
        if len(matches) != 1:
            raise ParseError("each DATA record must contain exactly one counter")
        counter, value = matches[0].groups()
        value = int(value)
        if value > U64_MAX:
            raise ParseError("counter is outside the unsigned 64-bit range")
        if counter in counters:
            raise ParseError("duplicate counter: " + counter)
        if data["backend"] == "legacy":
            if data["reason"] != "all":
                raise ParseError("legacy record must have reason=all")
        elif data["backend"] in ("cpu", "cxl", "dsa") and data["reason"] in ("damon", "m5"):
            if not counter.startswith(data["backend"] + "_" + data["reason"] + "_"):
                raise ParseError("counter name does not match backend/reason metadata")
        else:
            raise ParseError("unsupported backend or migration reason")
        if data["unit"] != ("ns" if counter.endswith("_accu") else "count"):
            raise ParseError("counter unit does not match its name")
        counters[counter] = value
        metadata[counter] = data
    if not ended:
        raise ParseError("newest timing snapshot is incomplete (missing END)")
    rows = []
    for counter, elapsed in counters.items():
        if not counter.endswith("_accu"):
            continue
        base = counter[:-5]
        count_name = base + "_cnt"
        if count_name not in counters:
            raise ParseError("elapsed counter has no event count: " + counter)
        data = metadata[counter]
        count_data = metadata[count_name]
        if any(data[key] != count_data[key] for key in ("backend", "reason", "count_unit")):
            raise ParseError("time/count metadata disagree: " + base)
        count = counters[count_name]
        prefix = data["backend"] + "_" + data["reason"] + "_"
        stage = base[len(prefix):] if base.startswith(prefix) else base
        legacy = data["backend"] == "legacy"
        note = ("Fixed timestamp ownership; aggregate includes mixed migration scopes."
                if legacy else "Elapsed wall time; inclusive stages may overlap.")
        if stage == "observed_latency":
            note = ("Submission to software observation, including queueing and delayed polling; "
                    "overlaps chunks/remapping and is not hardware-only copy time.")
        if stage == "offload_move_copy":
            note += " Offloaded path measures metadata movement; ordinary path includes CPU copying."
        rows.append({
            "backend": data["backend"], "reason": data["reason"], "stage": stage,
            "total_ns": elapsed, "count": count, "count_unit": data["count_unit"],
            "average_ns": elapsed / count if count else "",
            "status": "validated_frame_mixed_scope" if legacy else "validated_frame",
            "notes": note,
        })
    return Snapshot(counters, rows, {
        "format": "MIGRATE_TIMING", "version": 2, "snapshot": snapshot_id,
        "records": expected, "unit": "ns", "status": "validated_frame",
        "warnings": [],
        "interpretation": "Frame validation establishes completeness, not independent timing or data-integrity validation.",
    })


def parse_lines(lines, legacy_cpus=32):
    if any(MARKER in line for line in lines):
        return parse_frame(lines)
    return parse_legacy(lines, legacy_cpus)


def legacy_timing_rows(counters, status):
    rows = []
    for key, value in counters.items():
        if not key.endswith("_accu"):
            continue
        stage = key[:-5]
        count = counters.get(stage + "_cnt")
        rows.append({
            "backend": "all", "reason": "all", "stage": stage,
            "total_ns": value, "count": "" if count is None else count,
            "count_unit": LEGACY_COUNTS.get(stage, "events"),
            "average_ns": value / count if count else "",
            "status": status,
            "notes": "Legacy CPU-local timestamps and snapshot completeness are not validated.",
        })
    return rows


def save_to_csv(data, output_file):
    """Keep Name,Value and *_avg rows consumable by existing analysis."""
    with output_file.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Name", "Value"])
        writer.writerows(data.items())
        for key, elapsed in data.items():
            if key.endswith("_accu"):
                stage = key[:-5]
                count = data.get(stage + "_cnt", 0)
                if count:
                    writer.writerow([stage + "_avg", elapsed / count])


def save_details(snapshot, output_file):
    fields = ["backend", "reason", "stage", "total_ns", "count",
              "count_unit", "average_ns", "status", "notes"]
    with output_file.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        if snapshot.metadata["format"] == "legacy":
            writer.writerows(legacy_timing_rows(snapshot.counters,
                                               snapshot.metadata["status"]))
        writer.writerows(snapshot.timing)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path,
                        help="log basename or .txt path (e.g. results/log_time)")
    parser.add_argument("--legacy-cpus", type=int, default=32,
                        help="CPU count for unframed logs only (default: 32)")
    parser.add_argument("--output-prefix", type=Path,
                        help="output basename; allows reanalysis without overwriting originals")
    args = parser.parse_args()
    if args.legacy_cpus < 1:
        parser.error("--legacy-cpus must be positive")
    source = args.log if args.log.suffix == ".txt" else Path(str(args.log) + ".txt")
    prefix = args.output_prefix or source.with_suffix("")
    try:
        snapshot = parse_lines(source.read_text().splitlines(), args.legacy_cpus)
    except (OSError, ParseError) as error:
        print("parse_log: %s" % error, file=sys.stderr)
        return 1
    for warning in snapshot.metadata.get("warnings", []):
        print("parse_log: warning: " + warning, file=sys.stderr)
    save_to_csv(snapshot.counters, Path(str(prefix) + ".csv"))
    save_details(snapshot, Path(str(prefix) + "_timing.csv"))
    Path(str(prefix) + "_snapshot.json").write_text(
        json.dumps(snapshot.metadata, indent=2) + "\n")
    print("Parsed %s: %s" % (source, snapshot.metadata["status"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
