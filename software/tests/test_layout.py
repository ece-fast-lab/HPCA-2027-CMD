"""Check the packaged locations used by the setup scripts without host access."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
SW = ROOT / "software"
SCRIPTS = ROOT / "scripts"
DATA = ROOT / "assets"


def check():
    for directory in ("assets", "hardware", "kernel", "scripts", "software"):
        assert (ROOT / directory).is_dir(), directory
    assert not (SCRIPTS / "lib").exists()
    for f in DATA.rglob("*"):
        if f.is_file():
            assert not f.stat().st_mode & 0o111, f
    for f in SCRIPTS.rglob("*"):
        assert f.suffix not in (".c", ".cpp", ".cc", ".h", ".hpp", ".ko", ".jar", ".csv"), f
    setup = SCRIPTS / "setup"
    for name in ("build-helpers.sh", "cmdp-system.sh", "system.sh", "verify.sh",
                 "common/stage-helpers.py", "diagnostics/test_type2_page_copy.sh",
                 "cmdp/build-cmdp.sh", "cmdp/build-cmdp-apps.sh",
                 "cmdc/fig11-platform.sh", "cmdc/setup_m5_dsa.py", "cmdc/setup_dsa.sh",
                 "cmdc/setup_cpu.py", "cmdc/setup_type2.py"):
        assert (setup / name).is_file(), name
    assert (ROOT / "kernel/build-kernel.sh").is_file()
    for name in ("cpu_frequency.py", "setup_static_m5.sh", "static_m5_mmio.py"):
        assert (setup / "cmdc" / name).is_file(), name
        assert not (SCRIPTS / "exp-10d/setup" / name).exists(), name
    for name in ("env.sh", "cgconfig.conf", "redis.conf", "test_p10.json",
                 "core_pqos/set_1t_llc.sh", "core_pqos/set_mcd_llc.sh"):
        assert (SW / "cmdc/config" / name).is_file(), name
    for name in ("cmdc/kmods/kmod_batch_mig/page_migrate.c", "cmdc/gups/gups-opt.c",
                 "cmdp/kmod/buff_test.c", "cmdp/kmod/cmdp_local.c", "cmdp/benchmark.cpp",
                 "cmdp/apps/application.cpp", "pcm/pcm-memory-daemon", "ycsb/bin/ycsb.sh",
                 "gapbs/src/bc.cc", "gapbs/src/bfs.cc", "gapbs/src/cc.cc"):
        assert (SW / name).is_file(), name
    for name in ("ycsb/dump.rdb", "ycsb/workloads/workloadau", "ycsb/workloads/workloadcu",
                 "cmdp/fid1.programmer.json", "cmdp/inputs.json"):
        assert (DATA / name).is_file(), name
    # The Redis helper uses YCSB_DATA as soon as the shell sources it.
    db = SW / "cmdc/testing_scripts/db_bench"
    for name in ("start_redis_preload.sh", "query_redis.sh"):
        sources = [line for line in (db / name).read_text().splitlines()
                   if line.lstrip().startswith("source ")]
        env = next(i for i, line in enumerate(sources) if "/config/env.sh" in line)
        helper = next(i for i, line in enumerate(sources) if "/func_redis_ycsb.sh" in line)
        assert env < helper, f"{name} must load env.sh before the Redis helper"
    release = "6.11.0-mig-offload-no-dbg-snc-type2-ab"
    mgr = SW / "kernel-helpers" / release / "exp-10d/m5_manager"
    assert b"\x00software/pcm/pcm-memory-daemon\x00" in mgr.read_bytes(), mgr
    sys.path.insert(0, str(SCRIPTS))
    import run_cmdp
    run_cmdp.setup.verify_sources()
    run_cmdp.setup.verify_sources(cxl_only=True)
    assert run_cmdp.RECEIPT == DATA / "cmdp/fid1.programmer.json"
    print("Checked software, setup, dataset and prebuilt manager paths.")


if __name__ == "__main__":
    check()
