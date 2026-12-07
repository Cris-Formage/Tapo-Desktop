"""Lists the DLLs that cryptography's _rust.pyd needs and shows which one is missing
from the PyInstaller bundle.   Run after build.bat, from this folder:

    build-venv\\Scripts\\python check_dlls.py
"""
import os
import pathlib
import sys

import pefile

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else r"dist\TapoDesktop\_internal")
targets = list(root.rglob("_rust*.pyd"))
if not targets:
    sys.exit(f"No _rust*.pyd found under {root} - did build.bat finish step 3?")

system32 = pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
bundled = {p.name.lower() for p in root.rglob("*") if p.suffix.lower() in (".dll", ".pyd")}

print("Python used for this check:", sys.version.split()[0])
print("Python/runtime DLLs in the bundle:",
      sorted(n for n in bundled if n.startswith(("python", "vcruntime", "msvcp"))))
print()
for t in targets:
    print("Checking", t)
    pe = pefile.PE(str(t))
    for entry in pe.DIRECTORY_ENTRY_IMPORT:
        name = entry.dll.decode()
        low = name.lower()
        if low.startswith(("api-ms-win-", "ext-ms-")):
            status = "ok (Windows api-set)"
        elif low in bundled:
            status = "ok (bundled)"
        elif (system32 / name).exists():
            status = "ok (System32)"
        else:
            status = "*** MISSING ***"
        print(f"  {name:32} {status}")
