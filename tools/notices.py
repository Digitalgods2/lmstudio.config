"""Collects the licenses of the Go modules in the app: python tools/notices.py dist/NOTICES.txt"""
import subprocess
import sys
from pathlib import Path

out = subprocess.run(["go", "list", "-deps", "-tags", "bundled,desktop,production", "-f", "{{with .Module}}{{.Path}}\t{{.Version}}\t{{.Dir}}{{end}}", "."],
                     check=True, capture_output=True, text=True).stdout
text = ["lmstudio.config includes the open-source parts below. Python and its packages carry their own license files.\n"]
for path, version, folder in sorted({tuple(x.split("\t")) for x in out.splitlines() if x.count("\t") == 2}):
    if not version:
        continue  # this app
    files = [p for p in Path(folder).iterdir() if p.is_file() and p.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE"))]
    if not files:
        sys.exit(f"No license found for {path}")
    text += [f"\n{'=' * 70}\n{path} {version}\n{'=' * 70}\n"] + [p.read_text("utf-8", "replace") for p in files]
goroot = Path(subprocess.run(["go", "env", "GOROOT"], check=True, capture_output=True, text=True).stdout.strip())
text += [f"\n{'=' * 70}\nGo standard library\n{'=' * 70}\n", (goroot / "LICENSE").read_text("utf-8")]
Path(sys.argv[1]).parent.mkdir(exist_ok=True)
Path(sys.argv[1]).write_text("\n".join(text), "utf-8")
