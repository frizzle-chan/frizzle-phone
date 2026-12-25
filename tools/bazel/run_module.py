"""Run an installed module as `python -m` would: run_module.py <module> [args...]"""

import runpy
import sys

sys.argv = sys.argv[1:]
runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
