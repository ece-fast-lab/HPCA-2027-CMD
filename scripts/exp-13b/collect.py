#!/usr/bin/env python3
"""Offline collect entry point for Figure 13b."""
from pathlib import Path
import os
import sys

runner = Path(__file__).resolve().parents[2] / 'software/cmdp/app_runner.py'
os.execv(sys.executable, [sys.executable, '-B', str(runner), '13b', '--collect', *sys.argv[1:]])
