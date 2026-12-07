"""Check Git index blobs (the files to commit) without printing matched secrets."""
import re
import subprocess
import sys
from pathlib import Path

PATTERNS = [
    re.compile(rb"\b\d{5,}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(rb"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]
FORBIDDEN = {".env", "config.env", "pairing.json", "data", "secrets", "backups", ".venv"}


def main():
    names = list(filter(None, subprocess.check_output(["git", "ls-files", "-z"]).decode("utf-8").split("\0")))
    if not names:
        print("No tracked files to scan. Stage the intended public files first.")
        return 1
    failed = []
    for name in filter(None, names):
        path = Path(name)
        if (any(part in FORBIDDEN for part in path.parts)
                or path.name.startswith(".env.") and path.name != ".env.example"
                or path.suffix in {".db", ".sqlite", ".session", ".log"}):
            failed.append(name)
            continue
        blob = subprocess.check_output(["git", "show", f":{name}"])
        if any(pattern.search(blob) for pattern in PATTERNS):
            failed.append(name)
    if failed:
        print("Potential secrets/private files detected; values suppressed:")
        for name in failed:
            print(name)
        return 1
    print("Tracked files: no recognized secret patterns or private runtime files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
