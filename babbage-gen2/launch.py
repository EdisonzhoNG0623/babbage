"""Resolve a verified Gen2 installation without depending on the working directory."""
import os
from pathlib import Path
import subprocess
import sys

if sys.version_info < (3, 11):
    sys.exit("Babbage Gen2 requires Python 3.11 or newer")
override = os.environ.get("BABBAGE_GEN2_INSTALL_DIR")
roots = [Path(override)] if override else [
    Path(__file__).resolve().parents[1],
    Path(__file__).resolve().parents[1] / "_runtime/babbage-gen2",
    Path.home() / ".local/edz-share/repo/_runtime/babbage-gen2",
]
for root in roots:
    ctl = root / "scripts/ctl.py"
    if root.is_absolute() and ctl.is_file():
        os.environ.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        sys.exit(subprocess.call([sys.executable, "-B", "-X", "utf8", str(ctl), *sys.argv[1:]]))
sys.exit("No verified Gen2 installation found. Check BABBAGE_GEN2_INSTALL_DIR.")
