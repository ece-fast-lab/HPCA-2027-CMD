#!/usr/bin/env python3
"""Offline plot entry point for Figure 13b."""
from pathlib import Path
import os
import sys

runner = Path(__file__).resolve().parents[2] / 'software/cmdp/app_runner.py'
args = sys.argv[1:] or ['--help']
if not any(arg.split('=', 1)[0] in ('-h', '--help', '--reference') for arg in args):
    args.insert(0, '--plot')
os.execv(sys.executable, [sys.executable, '-B', str(runner), '13b', *args])
