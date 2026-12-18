#!/usr/bin/env python3
"""Offline collect entry point for Figure 12a."""
from pathlib import Path
import os
import sys

runner = Path(__file__).resolve().parents[2] / 'software/cmdp/runner.py'
os.execv(sys.executable, [sys.executable, '-B', str(runner), '12a', '--collect', *sys.argv[1:]])
