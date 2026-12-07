"""Reads __version__ from tapo_desktop.py and writes version.iss for Inno Setup. Prints the version."""
import os
import re
import sys

here = os.path.dirname(os.path.abspath(__file__))
try:
    with open(os.path.join(here, "tapo_desktop.py"), encoding="utf-8") as f:
        text = f.read()
except OSError as e:
    sys.exit(f"write_version: cannot read tapo_desktop.py ({e})")
m = re.search(r'^__version__\s*=\s*["\']([0-9]+(?:\.[0-9]+)*)["\']', text, re.M)
if not m:
    sys.exit('write_version: no  __version__ = "x.y.z"  line found in tapo_desktop.py')
ver = m.group(1)
with open(os.path.join(here, "version.iss"), "w", encoding="ascii", newline="\r\n") as f:
    f.write(f'#define AppVersion "{ver}"\n')
print(ver)
