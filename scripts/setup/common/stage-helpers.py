#!/usr/bin/env python3
"""Verify and install packaged helpers for the active kernel. No module is loaded."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

AE = Path(__file__).resolve().parents[3]
SOFTWARE = AE/'software'
TYPE2 = '6.11.0-mig-offload-no-dbg-snc-type2-ab'
GUPS = ('gups64-r','m5_manager','page_migrate.ko','binaries.sha256')
CMDP = ('buff_test.ko','cmdp_local.ko')


def check(path, digest):
    if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f'Invalid packaged helper {path}')


def stage(group):
    release = os.uname().release
    if release != TYPE2:
        raise ValueError(f'Packaged {group} helpers require {TYPE2}, found {release}')
    source = SOFTWARE/'kernel-helpers'/release/group
    if group == 'cmdp':
        names, target = CMDP, AE/'build/cmdp/kmod'/release
    else:
        names, target = GUPS, AE/'build/exp-10d'
    if target.is_symlink():
        raise ValueError(f'Unexpected link at {target}')
    # A deliberate 10d source build owns its local manifest. The caller
    # verifies every staged binary against that manifest before use.
    if group == 'exp-10d' and (target/'binaries.sha256').is_file():
        return
    digests = dict(row.split('  ',1)[::-1] for row in (SOFTWARE/'SHA256SUMS').read_text().splitlines())
    for name in names:
        path = source/name
        check(path,digests.get('./'+str(path.relative_to(SOFTWARE))))
        if name.endswith('.ko'):
            for field, expected in [('vermagic',release), ('name',path.stem)]:
                info = subprocess.check_output(['modinfo','-F',field,path],text=True).split()
                if not info or info[0] != expected:
                    raise ValueError(f'Unexpected {field} in {path}')
    target.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target) as tmp:
        # Install the GUPS checksum manifest last so an interrupted stage is recoverable.
        for name in names:
            path = source/name
            draft = Path(tmp)/name
            shutil.copyfile(path,draft)
            draft.chmod(0o755 if name in ('gups64-r','m5_manager') else 0o644)
            check(draft,digests['./'+str(path.relative_to(SOFTWARE))])
            draft.replace(target/name)
    print(f'Staged {group} helpers in {target}',flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('group',choices=['exp-10d','cmdp'])
    try:
        stage(parser.parse_args().group)
    except (OSError,ValueError,subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc))
