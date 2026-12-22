"""Puts this version on the website: python tools/publish.py "What's new" ["Another improvement"]

Uploads whichever installers for this version are in dist/. The file that tells installed
copies about the version goes last, once the server's copies are verified.
Needs publish.local.json (not in git): {"server": "user@host", "folder": "/path/of/the/site"}
"""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
VERSION = json.loads((ROOT / "wails.json").read_text(encoding="utf-8"))["info"]["productVersion"]
INSTALLERS = {"windows": ("win32-x64", f"LMStudioConfig-Setup-{VERSION}-windows-x64.exe"),
              "mac": ("darwin-arm64", f"LMStudioConfig-{VERSION}-macos-arm64.dmg")}
improvements = sys.argv[1:] or sys.exit(__doc__)
place = json.loads((ROOT / "publish.local.json").read_text(encoding="utf-8"))
SERVER, FOLDER = place["server"], place["folder"]


def remote(command):
    return subprocess.run(["ssh", SERVER, command], check=True, capture_output=True, text=True).stdout


def upload(path, to):
    """Under a temporary name first, so visitors never get half a file."""
    subprocess.run(["scp", "-q", str(path), f"{SERVER}:{FOLDER}/{to}.part"], check=True)
    remote(f"chmod 644 {FOLDER}/{to}.part && mv {FOLDER}/{to}.part {FOLDER}/{to}")


page = (ROOT / "site/index.html").read_text(encoding="utf-8")
found = {}
for name, (system, file) in INSTALLERS.items():
    path = ROOT / "dist" / file
    if not path.exists():
        print(f"{name}: no {file}, so the page keeps saying it is coming")
        continue
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    there = f"sha256sum {FOLDER}/releases/{file} 2>/dev/null | cut -c1-64"
    if remote(there).strip() != sha:
        upload(path, f"releases/{file}")
    if remote(there).strip() != sha:
        sys.exit(f"{file} arrived damaged")
    found[system] = {"size": path.stat().st_size, "sha256": sha}
    link = (f'<a class="button" href="/releases/{file}">Download for {name.title()}</a> '
            f'<span class="soft">{VERSION}, {path.stat().st_size / 1e6:.0f} MB</span>')
    page = re.sub(f"<!--{name}-->.*?<!--/{name}-->", link, page)
    print(f"{name}: {file} is on the server")

with tempfile.TemporaryDirectory() as d:
    Path(d, "index.html").write_text(page, encoding="utf-8", newline="\n")
    Path(d, "latest-release.json").write_text(
        json.dumps({"version": VERSION, "improvements": improvements, "installers": found}, indent=2), encoding="utf-8")
    for file in ("icon.png", "favicon.ico", "card.png", "reports.webp"):
        upload(ROOT / "site" / file, file)
    upload(Path(d, "index.html"), "index.html")
    upload(Path(d, "latest-release.json"), "latest-release.json")
print(f"Published {VERSION}")
