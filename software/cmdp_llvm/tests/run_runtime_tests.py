#!/usr/bin/env python3
"""Validate thread-local registrations and the compiler's guarded branch."""

import argparse
import os
from pathlib import Path
import re
import subprocess


def main():
    args = argparse.ArgumentParser()
    for name in ("plugin", "runtime", "include", "work-dir"):
        args.add_argument("--" + name, type=Path, required=True)
    config = args.parse_args()
    work = config.work_dir
    work.mkdir(exist_ok=True, parents=True)
    clang = ["clang++-14", "-std=c++17", "-O2", "-I", config.include]
    for name, phases, errors in [
        ("runtime_cases", [1, 0, 1, 1, 0, 0, 1], 8),
        ("guard_cases", [1, 0, 1, 0, 0, 0, 0], 0),
    ]:
        source = Path(__file__).with_name(name + ".cpp")
        if name == "guard_cases":
            baseline = work / "guard.ll"
            subprocess.run([*clang, "-emit-llvm", "-S", source, "-o", baseline],
                           check=True)
            source = work / "guard.transformed.ll"
            subprocess.run(["opt-14", f"-load-pass-plugin={config.plugin}",
                            "-passes=cmdp,verify", "-S", baseline, "-o", source],
                           check=True)
        executable = work / name
        subprocess.run([*clang, source, config.runtime, "-pthread", "-o", executable],
                       check=True)
        run = subprocess.run([executable], check=True, capture_output=True,
                             text=True, env=dict(os.environ, CMDP_TRACE="1"))
        (work / (name + ".trace")).write_text(run.stderr)
        counts = [int(v) for v in re.findall(r"phase end, hints=(\d+)", run.stderr)]
        if counts != phases or run.stderr.count("invalid hint") != errors:
            raise SystemExit(f"{name}: unexpected trace\n{run.stderr}")
        print(name, "passed", counts, "invalid requests", errors)

    matrix = Path(__file__).with_name("guard_matrix.cpp")
    probe = work / "matrix.ll"
    transformed = work / "matrix.transformed.ll"
    subprocess.run([*clang, "-emit-llvm", "-S", matrix, "-o", probe], check=True)
    subprocess.run(["opt-14", f"-load-pass-plugin={config.plugin}",
                    "-passes=cmdp,verify", "-S", probe, "-o", transformed],
                   check=True)
    executable = work / "guard_matrix"
    subprocess.run([*clang, "-DCMDP_COUNTER", matrix, transformed, "-o", executable],
                   check=True)
    subprocess.run([executable], check=True)


if __name__ == "__main__":
    main()
