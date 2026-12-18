"""Exercise only the scratch cgroup before launching any GUPS workload."""
import argparse
import os
import tempfile
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'software/cmdc/gups'))
from reclaim_reset import MASK, reset, require
from sweep import topology, require_idle_workloads, lock, put, note, check_idle, AE

if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    topo=cli.add_mutually_exclusive_group()
    topo.add_argument('--snc2',action='store_true',default=True)
    topo.add_argument('--snc-off',dest='snc2',action='store_false')
    snc2=cli.parse_args().snc2
    os.environ['CMD_GUPS_CXL_NODE']='2' if snc2 else '1'
    with lock('hpca2027-cmd-ae-rerun.lock'), lock('hpca2027-cmd-ae.lock'), lock('page_mig_testing.lock'):
        topology()
        require_idle_workloads()
        check_idle()
        destination=AE/'results'/('exp-10d-snc2' if snc2 else 'exp-10d')
        destination.mkdir(parents=True,exist_ok=True)
        folder=Path(tempfile.mkdtemp(prefix='reset-probe-',dir=destination))
        folder.chmod(0o755)
        prior=MASK.read_text().strip()
        try:
            put(MASK, '0x0000')
            report=reset(folder,note)
            require(report['passed'], 'reset probe failed')
        finally:
            put(MASK,prior)
            note(f'Restored MGLRU to {prior}. Probe saved to {folder}')
