"""Build a private, isolated SDK runtime from the build environment."""
from importlib import metadata
from pathlib import Path
import sys
import zipfile

root = Path(__file__).resolve().parents[1]
base = Path(sys.base_prefix)
packages = "lmstudio anyio certifi h11 httpcore httpx httpx-ws idna msgspec typing_extensions wsproto"
if sys.platform != "win32" or sys.version_info[:2] != (3, 14):
    raise SystemExit("Build the Windows SDK archive with 64-bit CPython 3.14")
with zipfile.ZipFile(root / "worker.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for name in ("python.exe", "python314.dll", "python3.dll", "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt"):
        z.write(base / name, name)
    z.writestr("python314._pth", "Lib\nDLLs\npackages\n.\n")
    for p in (base / "DLLs").iterdir():
        if p.suffix in (".dll", ".pyd") and not p.name.startswith(("_test", "tcl", "tk", "_tk", "_ctypes_test")):
            z.write(p, p.relative_to(base))
    for p in (base / "Lib").rglob("*.py"):
        if not set(p.relative_to(base).parts) & {"site-packages", "test", "tests", "tkinter", "idlelib", "ensurepip", "venv", "turtledemo"}:
            z.write(p, p.relative_to(base))
    for name in packages.split():
        dist = metadata.distribution(name)
        for p in dist.files:
            if ".." not in p.parts and p.suffix not in (".pyc", ".pyi") and p.name not in ("direct_url.json", "RECORD"):
                z.write(dist.locate_file(p), "packages/" + p.as_posix())
    for p in (root / "lmconfig").glob("*.py"):
        z.write(p, p.relative_to(root))
    z.write(root / "tools" / "sdk_worker.py", "sdk_worker.py")
    z.write(root / "lmconfig" / "catalogue.json", "lmconfig/catalogue.json")
    z.write(root / "LICENSE", "LICENSE-lmconfig")
