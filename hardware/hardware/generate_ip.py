#!/usr/bin/env python3
"""Generate the Quartus synthesis files needed by cxltyp2_ed."""
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
PROJECT = 'cxltyp2_ed'


def main():
    qsf = (ROOT / (PROJECT + '.qsf')).read_text()
    assignments = re.findall(r'^set_global_assignment -name (?:IP|QSYS|QIP)_FILE (\S+)', qsf, re.M)
    if not assignments:
        sys.exit('No IP assignments in the project settings')
    configs = []
    outputs = []
    for name in assignments:
        path = Path(name)
        if path.suffix == '.qip':
            config = path.parent.parent / (path.stem + '.ip')
        else:
            config = path
        if not (ROOT / config).is_file():
            sys.exit(f'Missing IP configuration {config}')
        configs.append(str(config))
        outputs.append(config.parent / config.stem / (config.stem + '.qip'))
    tool = shutil.which('qsys-generate')
    if not tool:
        sys.exit('Add the Quartus Pro 25.3 qsys/bin directory to PATH')
    print(f'Generating {len(configs)} IP blocks for {PROJECT}', flush=True)
    cmd = [tool, configs[0], *('--batch=' + path for path in configs[1:]),
           '--synthesis=VERILOG', '--quartus-project=' + PROJECT + '.qpf',
           '--rev=' + PROJECT, '--parallel=4']
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode:
        sys.exit(result.returncode)
    missing = [str(p) for p in outputs if not (ROOT / p).is_file()]
    if missing:
        sys.exit('Missing generated files\n' + '\n'.join(missing))
    print(f'Found all {len(outputs)} generated QIP files')


if __name__ == '__main__':
    main()
