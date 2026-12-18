#!/usr/bin/env python3
"""Run one bounded MMIO-manager correctness phase after separate safe setup.

This supervisor does not configure the kernel, load modules, or write CSRs.
Only the owned manager enables/stops tracking. If that manager cannot exit or
the final idle preflight fails, the observer keeps its allocation alive. Never
force-kill that observer or treat a timeout as proof that DMA has completed.
"""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time


REPO = Path(__file__).resolve().parents[1]
BUILD = REPO.parents[1] / "build/cmdc"
sys.path.insert(0, str(REPO / "testing_scripts/test_page_mig"))
import manager_profile

COPY_KEYS = ("cpu_pages", "cxl_pages", "dsa_pages", "fallback_batches",
             "fallback_pages", "copy_errors")
CANCELLED = 0


def interrupt(signum, _frame):
    global CANCELLED
    CANCELLED = signum


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def digest(path):
    with path.open("rb") as stream:
        result = hashlib.sha256()
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(data)
    return result.hexdigest()


def read_copy_stats():
    text = Path("/proc/migrate_copy_stats").read_text()
    values = dict(line.split() for line in text.splitlines() if line.strip())
    return {key: int(values[key]) for key in COPY_KEYS}


def copy_deltas(before, after, tracking_only, mode=84, tiny_groups=None):
    selected = "cxl_pages" if mode == 82 else "dsa_pages"
    delta = {key: after[key] - before[key] for key in COPY_KEYS}
    errors = []
    if any(value < 0 for value in delta.values()):
        errors.append("copy counters decreased")
    if mode == 0:
        # Ordinary CPU migration bypasses migrate_copy.c. Actual promotion is
        # checked independently by the observer's contents and NUMA placement.
        errors.extend(key + " changed during ordinary CPU migration"
                      for key, value in delta.items() if value)
        return delta, errors
    permitted = {selected}
    if mode == 82 and not tracking_only:
        permitted.update(('cpu_pages', 'fallback_batches', 'fallback_pages'))
        if (tiny_groups is None or tiny_groups < 0 or delta['fallback_batches'] != tiny_groups or
                delta['cpu_pages'] != delta['fallback_pages'] or
                not tiny_groups <= delta['fallback_pages'] <= 3*tiny_groups):
            errors.append('Type2 fallback is not explained by kernel groups below four pages')
    for key in COPY_KEYS:
        if key not in permitted and delta[key]:
            errors.append(key + " changed")
    if tracking_only and delta[selected]:
        errors.append("tracking-only phase recorded selected-backend copies")
    if not tracking_only and delta[selected] <= 0:
        errors.append("promotion phase recorded no selected-backend copies")
    return delta, errors


def observer_result(text, tracking_only):
    """Require the observer's final content check and actual NUMA placement."""
    matches = re.findall(
        r"^(PASS|FAIL) observer expect=(no-migration|promotion) pages=(\d+) "
        r"node0=(\d+) node2=(\d+) reads=(\d+) full_sweeps=(\d+) contents=(\S+)$",
        text, re.MULTILINE)
    if len(matches) != 1:
        return None, ["observer final contents/placement report missing or duplicated"]
    status, expectation, pages, node0, node2, reads, sweeps, contents = matches[0]
    result = dict(zip(("pages", "node0", "node2", "reads", "full_sweeps"),
                      map(int, (pages, node0, node2, reads, sweeps))))
    result.update(status=status, expectation=expectation, contents=contents)
    expected = "no-migration" if tracking_only else "promotion"
    errors = []
    if status != "PASS" or contents != "verified" or expectation != expected:
        errors.append("observer contents or expected placement did not pass")
    if (result["pages"] <= 0 or result["node0"] + result["node2"] != result["pages"] or
            result["reads"] <= 0 or result["full_sweeps"] <= 0):
        errors.append("observer placement/read totals are invalid")
    if tracking_only and result["node0"] != 0:
        errors.append("tracking-only observer pages were promoted")
    if not tracking_only and result["node0"] <= 0:
        errors.append("promotion observer recorded no pages on node 0")
    return result, errors


def type2_timing_snapshot(output):
    """Dump current counters without resetting stats or clearing the log."""
    sys.path.insert(0, str(REPO/'testing_scripts/test_page_mig'))
    from parse_log import parse_lines
    Path('/proc/hppb_ctrl').read_text()
    log = subprocess.check_output(['dmesg', '--color=never'], text=True)
    output.write_text(log)
    return parse_lines(log.splitlines(), 32).counters


def require_no_other_experiment():
    names = {name[:15] for name in ("m5_manager", "m5_observe",
                                   "m5_migration_check", "redis-server")}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            name = (proc / "comm").read_text().strip()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if name in names or name.startswith("kdamond"):
            raise RuntimeError(f"another experiment is active: {name} pid={proc.name}")
    patterns = ("/sys/kernel/mm/damon/admin/kdamonds/*/state",
                "/sys/module/damon_*/parameters/enabled",
                "/sys/module/damon_*/parameters/enable",
                "/sys/kernel/debug/damon/monitor_on*",
                "/sys/kernel/debug/damon/*/monitor_on")
    for pattern in patterns:
        for path in Path("/").glob(pattern.lstrip("/")):
            value = path.read_text().strip()
            if value not in ("off", "N", "n", "0"):
                raise RuntimeError(f"DAMON is not idle: {path}={value}")


def preflight(args, output, timeout=10):
    command = [sys.executable,
               str(REPO / "testing_scripts/test_page_mig/check_static_m5.py"),
               "--require-idle", "--module-path", str(args.module_path),
               "--mode", str(args.mode), "--batch-size", str(args.batch_size)]
    checked = subprocess.run(command, capture_output=True, text=True,
                             timeout=timeout)
    output.write_text(checked.stdout)
    output.with_suffix(".stderr").write_text(checked.stderr)
    if checked.returncode:
        raise RuntimeError(f"idle preflight failed; see {output}")
    report = json.loads(checked.stdout)
    if not report.get("valid") or any(report["csr"][str(i)] for i in (8, 24, 27)):
        raise RuntimeError("CSR8/24/27 or static_m5 preflight is not idle")
    batch = int(Path("/proc/offload_migrate_batch_size").read_text())
    if batch != args.batch_size:
        raise RuntimeError(f"expected outer batch {args.batch_size}, found {batch}; no setting changed")
    report["outer_batch_size"] = batch
    return report


def wait_log(process, path, marker, timeout, other=None):
    deadline = time.monotonic() + timeout
    while True:
        if CANCELLED:
            raise RuntimeError(f"supervisor interrupted by signal {CANCELLED}")
        content = path.read_text()
        if marker in content:
            return content
        if process.poll() is not None:
            raise RuntimeError(f"pid {process.pid} exited {process.returncode} before {marker}")
        if other is not None and other.poll() is not None:
            raise RuntimeError(f"manager exited {other.returncode} before {marker}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"timed out waiting for {marker} in {path}")
        time.sleep(0.02)


def create_gate(path):
    with path.open("x"):
        pass


def stop_manager(manager, timeout):
    if manager.poll() is None:
        manager.send_signal(signal.SIGTERM)
    try:
        return manager.wait(timeout=max(0.01, timeout))
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"manager pid={manager.pid} did not exit; no SIGKILL sent") from error


def supervise(args, output):
    report = {"valid": False, "phase": "tracking-only" if args.tracking_only else "promotion",
              "started_utc": utc_now(), "output": str(output), "errors": [],
              "release_created": False, "state": "preflight"}
    manager = observer = None
    manager_log = output / "manager.log"
    observer_log = output / "observer.log"
    gates = output / "gates"
    gates.mkdir(mode=0o700)
    start_gate, release_gate = gates / "start", gates / "release"
    before = after = before_copy = after_copy = None
    before_timing = after_timing = None
    hot_deadline = None
    handles = []
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)

    def status(state):
        report["state"] = state
        write_json(output / "status.json", report)

    try:
        require_no_other_experiment()
        before = preflight(args, output / "preflight_before.json")
        before_copy = read_copy_stats()
        write_json(output / "copy_before.json", before_copy)
        if args.mode == 82:
            before_timing = type2_timing_snapshot(output/'kernel_timing_before.log')
        numactl = shutil.which("numactl")
        if not numactl:
            raise RuntimeError("numactl is unavailable")
        for path in (args.manager, args.observer):
            if not path.is_file() or not os.access(path, os.X_OK):
                raise RuntimeError(f"executable is unavailable: {path}")
        observer_command = [numactl, "--physcpubind=0", str(args.observer),
                            "--megabytes", "128", "--seconds", "10",
                            "--expect-no-migration" if args.tracking_only else "--expect-promotion",
                            "--start-file", str(start_gate), "--release-file", str(release_gate)]
        manager_command = [*manager_profile.prefix(), str(args.manager),
                           *manager_profile.db_args(args.manager_policy, args.tracking_only)]
        metadata = {"kernel": os.uname().release,
                    "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                    "supervisor_pid": os.getpid(), "phase": report["phase"],
                    "outer_batch": args.batch_size, "mode": args.mode,
                    "copy_backend": "cpu" if args.mode == 0 else "cxl" if args.mode == 82 else "dsa",
                    "copy_counter_scope": "ordinary_cpu_not_counted" if args.mode == 0 else "copy_provider",
                    "observer_command": observer_command, "manager_command": manager_command,
                    "sha256": {str(path): digest(path) for path in
                               (args.manager, args.observer, args.module_path, Path(__file__).resolve())}}
        if args.mode in (4, 84):
            metadata["chunk_pages"] = 32
        elif args.mode == 82:
            metadata["completion_group_pages"] = 32
        write_json(output / "metadata.json", metadata)
        for path in (observer_log, manager_log):
            handles.append(path.open("w"))
        if CANCELLED:
            raise RuntimeError("interrupted before observer launch")
        observer = subprocess.Popen(observer_command, stdout=handles[0], stderr=subprocess.STDOUT,
                                    start_new_session=True)
        report["observer_pid"] = observer.pid
        status("observer_initializing")
        wait_log(observer, observer_log, "READY ", 30)
        status("observer_ready")
        if CANCELLED:
            raise RuntimeError("interrupted before manager launch")
        manager = subprocess.Popen(manager_command, stdout=handles[1], stderr=subprocess.STDOUT,
                                   start_new_session=True)
        report["manager_pid"] = manager.pid
        status("manager_starting")
        wait_log(manager, manager_log, "Tracker enabled:", 12)
        manager_profile.check_live(manager.pid, output, args.manager_policy, args.tracking_only)
        if observer.poll() is not None or "HOT_DONE " in observer_log.read_text():
            raise RuntimeError("observer stopped before the manager enabled tracking")
        create_gate(start_gate)
        status("hot_reads")
        hot_log = wait_log(observer, observer_log, "HOT_DONE ", 15, other=manager)
        hot_deadline = time.monotonic() + 15
        status("hot_done")
        if not re.search(r"HOT_DONE .* read_status=OK", hot_log):
            raise RuntimeError("observer hot-read interval failed")
    except Exception as error:
        report["errors"].append(str(error))
    finally:
        # Even cancellation must join the manager before freeing its sampled
        # pages. Never force-kill either owner as a response to a timeout.
        safe_to_release = manager is None
        if manager is not None:
            try:
                budget = 15 if hot_deadline is None else min(15, hot_deadline - time.monotonic() - 2)
                report["manager_exit_status"] = stop_manager(manager, budget)
                status("manager_stopped")
                after = preflight(args, output / "preflight_after.json", timeout=1.5)
                after_copy = read_copy_stats()
                write_json(output / "copy_after.json", after_copy)
                if args.mode == 82:
                    after_timing = type2_timing_snapshot(output/'kernel_timing_after.log')
                safe_to_release = True
                if report["manager_exit_status"]:
                    report["errors"].append("manager exited nonzero")
            except Exception as error:
                report["errors"].append(str(error))
        if observer is not None and observer.poll() is None:
            if safe_to_release:
                try:
                    if hot_deadline is not None and time.monotonic() >= hot_deadline:
                        report["errors"].append("observer release exceeded the 15-second window")
                    create_gate(release_gate)
                    report["release_created"] = True
                    if "HOT_DONE " not in observer_log.read_text():
                        # No manager can consume these PFNs now. Ask the owned
                        # observer to stop reading and pass its release gate.
                        observer.send_signal(signal.SIGTERM)
                    status("released")
                    report["observer_exit_status"] = observer.wait(timeout=10)
                except Exception as error:
                    report["errors"].append(f"observer cleanup: {error}")
            else:
                # Stop only workload reads. Its signal handler retains pages
                # at the release gate, including if it has not reached it yet.
                try:
                    observer.send_signal(signal.SIGTERM)
                except ProcessLookupError:
                    pass
                report["errors"].append("observer allocation retained; release gate NOT created")
        elif observer is not None:
            report["observer_exit_status"] = observer.returncode
        for handle in handles:
            handle.close()

    if CANCELLED:
        report["errors"].append(f"supervisor received signal {CANCELLED}")
    if observer is not None and report.get("observer_exit_status") != 0:
        report["errors"].append("observer did not exit successfully")
    if observer is not None and observer_log.exists():
        report["observer_validation"], errors = observer_result(
            observer_log.read_text(), args.tracking_only)
        report["errors"].extend(errors)
    if before is not None and after is not None:
        report["csr3_delta"] = after["csr"]["3"] - before["csr"]["3"]
        if report["csr3_delta"] <= 0:
            report["errors"].append("CSR3 recorded no new tracker outputs")
    if before_copy is not None and after_copy is not None:
        tiny_groups = None
        if before_timing is not None and after_timing is not None:
            tiny_groups = int(after_timing['offload_issue_too_small_cnt']) - int(before_timing['offload_issue_too_small_cnt'])
            report['tiny_group_fallback_batches'] = tiny_groups
        report["copy_delta"], errors = copy_deltas(before_copy, after_copy, args.tracking_only, args.mode, tiny_groups)
        report["errors"].extend(errors)
    if manager_log.exists():
        matches = re.findall(r"M5 counters: mmio_pfns_read=(\d+) completed_requests=(\d+) "
                             r"submitted_request_pages=(\d+)", manager_log.read_text())
        if matches:
            report["manager_counters"] = dict(zip(
                ("mmio_pfns_read", "completed_requests", "submitted_request_pages"),
                map(int, matches[-1])))
            if not report["manager_counters"]["mmio_pfns_read"]:
                report["errors"].append("manager consumed no MMIO PFNs")
            requests = report["manager_counters"]["completed_requests"]
            pages = report["manager_counters"]["submitted_request_pages"]
            if args.tracking_only and (requests or pages):
                report["errors"].append("tracking-only manager submitted migration requests")
            if not args.tracking_only and (requests <= 0 or pages <= 0):
                report["errors"].append("promotion manager completed no migration requests")
        else:
            report["errors"].append("manager final counters missing")
    report["remaining_pids"] = {name: process.pid for name, process in
                                (("manager", manager), ("observer", observer))
                                if process is not None and process.poll() is None}
    report["valid"] = not report["errors"] and bool(report.get("release_created"))
    report["finished_utc"] = utc_now()
    status("passed" if report["valid"] else "failed")
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return 0 if report["valid"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    phase = parser.add_mutually_exclusive_group(required=True)
    phase.add_argument("--tracking-only", action="store_true")
    phase.add_argument("--promotion", action="store_true")
    parser.add_argument("--output-dir", required=True, type=Path,
                        help="new result directory; must not exist (logs readable, gates private)")
    parser.add_argument("--batch-size", type=int, choices=(1, 64, 256, 512), default=64,
                        help="required existing kernel outer batch; never configured here")
    parser.add_argument('--mode', type=int, choices=(0, 4, 82, 84), default=84,
                        help='required copy selector; never configured here')
    parser.add_argument("--manager-policy", choices=("adaptive", "fixed"), default="adaptive")
    parser.add_argument("--manager", type=Path,
                        default=BUILD / "m5_manager")
    parser.add_argument("--observer", type=Path,
                        default=BUILD / "m5_observe")
    parser.add_argument("--module-path", type=Path,
                        default=BUILD / "page_migrate.ko")
    args = parser.parse_args()
    if (args.mode == 0) != (args.batch_size == 1):
        parser.error("CPU mode 0 requires batch 1; modes 4/82/84 require batch 64, 256, or 512")
    if os.geteuid() != 0:
        parser.error("run as root after safe setup and direct-helper correctness checks")
    for name in ("manager", "observer", "module_path", "output_dir"):
        setattr(args, name, getattr(args, name).resolve())
    os.umask(0o022)
    with open("/run/lock/page_mig_testing.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        output = args.output_dir
        output.parent.mkdir(parents=True, exist_ok=True)
        output.mkdir(mode=0o755)
        print(f"Smoke results: {output}", flush=True)
        return supervise(args, output)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError) as error:
        raise SystemExit(f"run_manager_smoke: {error}")
