#!/usr/bin/env python3
"""Build a deployable archive of the safety layer: python tools/package.py

Produces dist/safety_layer.zip with a top-level ``safety_layer/`` folder that
is meant to be extracted next to ``datacenter/`` on the Datacenter VM. Shell
scripts get LF line endings and the executable bit; secrets (.env), logs, PID
files, caches and virtual environments are never included.
"""

from __future__ import annotations

import os
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist")
INCLUDE = ["safety_layer", "local-deploy", "harness", "tests", "tools", "docs", "requirements.txt",
           "pytest.ini", "DEPLOY.md", "README.md"]
SKIP_DIRS = {"__pycache__", "logs", ".pytest_cache", ".venv", ".devrun", "dist"}
SKIP_FILES = {".env", "safety.pid"}


def iter_files(path: str):
    if os.path.isfile(path):
        yield path
        return
    for directory, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            yield os.path.join(directory, name)


def main() -> None:
    os.makedirs(DIST, exist_ok=True)
    target = os.path.join(DIST, "safety_layer.zip")
    count = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for entry in INCLUDE:
            path = os.path.join(ROOT, entry)
            if not os.path.exists(path):
                continue
            for file in iter_files(path):
                name = os.path.basename(file)
                if name in SKIP_FILES or name.endswith(".pyc"):
                    continue
                rel = os.path.relpath(file, ROOT).replace(os.sep, "/")
                info = zipfile.ZipInfo(f"safety_layer/{rel}", date_time=time.localtime(os.path.getmtime(file))[:6])
                info.compress_type = zipfile.ZIP_DEFLATED
                # Mark as created on Unix, otherwise unzip ignores the permission bits.
                info.create_system = 3
                with open(file, "rb") as fh:
                    data = fh.read()
                if name.endswith((".sh", ".py", ".md", ".txt", ".ini", ".example")):
                    data = data.replace(b"\r\n", b"\n")
                if name.endswith(".sh"):
                    info.external_attr = 0o100755 << 16
                else:
                    info.external_attr = 0o100644 << 16
                zf.writestr(info, data)
                count += 1
    print(f"wrote {target} ({count} files)")


if __name__ == "__main__":
    main()
