#!/usr/bin/env python3
"""Compile and verify the CMD-P proof-analysis regression matrix."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Expected:
    name: str
    classification: str
    registers: int
    unregisters: int
    hints: int


CASES = {
    1: Expected("test.read_only", "ACCEPTED", 1, 1, 1),
    2: Expected("test.direct_store", "REJECTED", 0, 0, 0),
    3: Expected("test.alias_store", "REJECTED", 0, 0, 0),
    4: Expected("test.memset", "REJECTED", 0, 0, 0),
    5: Expected("test.memcpy", "REJECTED", 0, 0, 0),
    6: Expected("test.readonly_external", "ACCEPTED", 1, 1, 1),
    7: Expected("test.unresolved_external", "UNKNOWN", 0, 0, 0),
    8: Expected("test.indirect_call", "UNKNOWN", 0, 0, 0),
    9: Expected("test.mixed_context", "UNKNOWN", 0, 0, 0),
    10: Expected("test.other_thread_contract", "ACCEPTED", 1, 1, 1),
    11: Expected("test.boundary", "REJECTED", 0, 0, 0),
    12: Expected("test.reused_region", "ACCEPTED", 1, 1, 2),
    13: Expected("test.other_line", "REJECTED", 0, 0, 0),
    14: Expected("test.caller", "REJECTED", 0, 0, 0),
    15: Expected("test.caller", "ACCEPTED", 1, 1, 1),
    16: Expected("test.escaped", "UNKNOWN", 0, 0, 0),
    17: Expected("test.select", "UNKNOWN", 0, 0, 0),
    18: Expected("test.public", "UNKNOWN", 0, 0, 0),
    **{i: Expected("test.lifetime", "UNKNOWN", 0, 0, 0) for i in range(19, 27)},
    27: Expected("test.sibling", "REJECTED", 0, 0, 0),
    28: Expected("test.disjoint", "ACCEPTED", 1, 1, 1),
    29: Expected("test.separate_phases", "MIXED", 1, 1, 1),
    30: Expected("test.atomic", "REJECTED", 0, 0, 0),
    31: Expected("test.nested", "UNKNOWN", 0, 0, 0),
    32: Expected("test.mixed", "REJECTED", 0, 0, 0),
    33: Expected("test.a", "UNKNOWN", 1, 1, 1),
    34: Expected("test.offset", "ACCEPTED", 1, 1, 1),
    35: Expected("test.dynamic_write", "REJECTED", 0, 0, 0),
    36: Expected("", "UNKNOWN", 0, 0, 0),
    37: Expected("test.translated", "ACCEPTED", 1, 1, 1),
    38: Expected("test.a", "REJECTED", 1, 1, 1),
    39: Expected("test.release", "UNKNOWN", 0, 0, 0),
    40: Expected("test.release", "UNKNOWN", 0, 0, 0),
    41: Expected("test.early", "UNKNOWN", 0, 0, 0),
    42: Expected("test.raii", "ACCEPTED", 1, 1, 1),
    43: Expected("test.callee_store", "REJECTED", 0, 0, 0),
    44: Expected("test.subrange", "REJECTED", 0, 0, 0),
    45: Expected("test.nested_caller", "UNKNOWN", 0, 0, 0),
    46: Expected("test.second_release", "UNKNOWN", 0, 0, 0),
    47: Expected("test.unwind", "UNKNOWN", 0, 0, 0),
    48: Expected("test.arguments", "ACCEPTED", 1, 1, 1),
    49: Expected("test.arguments", "UNKNOWN", 0, 0, 0),
    50: Expected("test.arguments", "UNKNOWN", 0, 0, 0),
    51: Expected("test.arguments", "REJECTED", 0, 0, 0),
    52: Expected("test.arguments", "UNKNOWN", 0, 0, 0),
    53: Expected("test.arguments", "REJECTED", 0, 0, 0),
    54: Expected("test.arguments", "UNKNOWN", 0, 0, 0),
    55: Expected("test.arguments", "UNKNOWN", 0, 0, 0),
    56: Expected("test.guard_loop", "ACCEPTED", 1, 1, 1),
    57: Expected("test.guard_row", "ACCEPTED", 1, 1, 1),
}

EVIDENCE = {
    7: "unresolved-modref-call",
    8: "unresolved-modref-call",
    16: "unresolved-modref-call",
    17: "alias=MayAlias",
    18: "external, indirect or unknown callers",
    33: "Region test.b: ACCEPTED",
    34: "compiler-runtime-guard",
    38: "Region test.b: ACCEPTED",
    45: "phase can be nested through a caller",
    46: "unresolved-region-lifetime",
    47: "scope can be left without running its cleanup",
    48: "disjoint_stores: 1",
    49: "alias=MayAlias",
    50: "alias=MayAlias",
    51: "a reachable write overlaps",
    52: "unresolved-modref-call",
    53: "a reachable write overlaps",
    54: "alias=MayAlias",
    55: "alias=MayAlias",
    56: "guard_region_limit: loop-preheader",
    57: "guard_region_limit: at-hint",
}


def required_tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        raise SystemExit(f"required tool not found: {name}")
    return found


def run(command: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"command failed ({result.returncode}): {' '.join(command)}\n"
            f"{result.stdout}"
        )


def call_count(ir: str, name: str) -> int:
    return len(re.findall(rf"\bcall\s+void\s+@{name}\(", ir))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin", type=Path, required=True)
    parser.add_argument("--include", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()

    clang = required_tool("clang++-14")
    opt = required_tool("opt-14")
    source = Path(__file__).with_name("analysis_cases.cpp")
    args.work_dir.mkdir(parents=True, exist_ok=True)

    for number, expected in CASES.items():
        case_dir = args.work_dir / f"case_{number:02d}"
        case_dir.mkdir(parents=True, exist_ok=True)
        baseline = case_dir / "baseline.ll"
        transformed = case_dir / "transformed.ll"
        report = case_dir / "report.txt"

        run(
            [
                clang,
                "-std=c++17",
                "-O1",
                "-g",
                f"-DCMDP_TEST_CASE={number}",
                "-I",
                str(args.include),
                "-S",
                "-emit-llvm",
                str(source),
                "-o",
                str(baseline),
            ],
            case_dir,
        )
        environment = os.environ.copy()
        environment["CMDP_REPORT"] = str(report)
        run(
            [
                opt,
                f"-load-pass-plugin={args.plugin}",
                "-passes=cmdp,verify",
                "-S",
                str(baseline),
                "-o",
                str(transformed),
            ],
            case_dir,
            environment,
        )

        report_text = report.read_text(encoding="utf-8")
        expected_line = (
            f"Region {expected.name}: {expected.classification}"
        )
        if expected_line not in report_text:
            raise SystemExit(
                f"case {number}: missing '{expected_line}'\n{report_text}"
            )

        if number in EVIDENCE and EVIDENCE[number] not in report_text:
            raise SystemExit(f"case {number}: missing {EVIDENCE[number]}\n{report_text}")
        ir = transformed.read_text(encoding="utf-8")
        actual = (
            call_count(ir, "cmdp_register_region"),
            call_count(ir, "cmdp_unregister_region"),
            call_count(ir, "cmdp_hint_region"),
        )
        wanted = (
            expected.registers,
            expected.unregisters,
            expected.hints,
        )
        if actual != wanted:
            raise SystemExit(
                f"case {number}: runtime call counts {actual}, expected {wanted}"
            )
        if re.search(
            r"\bcall\s+void\s+@cmdp_(?:region_candidate|"
            r"region_candidate_end|hint_candidate)\(",
            ir,
        ):
            raise SystemExit(f"case {number}: candidate marker call remains")
        print(
            f"case {number:02d}: {expected.name} "
            f"{expected.classification} passed"
        )


if __name__ == "__main__":
    main()
