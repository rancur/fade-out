#!/usr/bin/env python3
"""Run pip-audit with the advisory exceptions listed in backend/pip-audit-ignore.txt.

Each exception names one advisory ID, its package and the last affected version.
The audit fails if:
  - pip-audit finds any advisory that is not listed, or
  - PyPI has a (non pre-release) version of an excepted package newer than its
    last affected version: the fix has shipped, so upgrade and delete the line.

Usage (from backend/, inside the environment to audit):
  python ../scripts/pip_audit_with_exceptions.py [extra pip-audit args...]
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

from packaging.version import InvalidVersion, Version

IGNORE_FILE = Path(__file__).resolve().parent.parent / "backend" / "pip-audit-ignore.txt"


def load_exceptions(path: Path) -> list[tuple[str, str, str]]:
    entries = []
    for lineno, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 3:
            sys.exit(f"{path.name}:{lineno}: expected '<ID> <package> <last affected version>', got {line!r}")
        entries.append((parts[0], parts[1], parts[2]))
    return entries


def latest_release(package: str) -> Version | None:
    url = f"https://pypi.org/pypi/{package}/json"
    with urllib.request.urlopen(url, timeout=20) as resp:
        releases = json.load(resp)["releases"]
    versions = []
    for v, files in releases.items():
        try:
            ver = Version(v)
        except InvalidVersion:
            continue
        if not ver.is_prerelease and any(not f.get("yanked") for f in files):
            versions.append(ver)
    return max(versions) if versions else None


def main() -> int:
    exceptions = load_exceptions(IGNORE_FILE) if IGNORE_FILE.exists() else []
    stale = []
    for vuln_id, package, last_affected in exceptions:
        latest = latest_release(package)
        if latest is not None and latest > Version(last_affected):
            stale.append(f"{vuln_id}: {package} {latest} is on PyPI (last affected {last_affected}). "
                         f"Upgrade {package} and remove the exception from {IGNORE_FILE.name} "
                         f"and SECURITY-EXCEPTIONS.md.")
        else:
            print(f"audit exception {vuln_id} ({package} <= {last_affected}): no fixed release on PyPI yet")
    if stale:
        print("Audit exception(s) outlived their fix:", *stale, sep="\n  ", file=sys.stderr)
        return 1

    cmd = [sys.executable, "-m", "pip_audit", *sys.argv[1:]]
    for vuln_id, _, _ in exceptions:
        cmd += ["--ignore-vuln", vuln_id]
    print("+", " ".join(cmd), flush=True)
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
