"""Standalone project entry point for the hftbacktest A-S comparison."""
import runpy
from pathlib import Path
import sys

here = Path(__file__).resolve().parent
sys.argv = [str(here / "run_hft.py")]
runpy.run_path(str(here / "run_hft.py"), run_name="__main__")
