#!/usr/bin/env python3
"""Summarize the Figure 10 sweep named on the command line."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'software/cmdc/testing_scripts/test_page_mig'))
from collect_p99_99 import main


if __name__ == '__main__':
    main()
