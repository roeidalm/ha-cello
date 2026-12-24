"""Check published paths and Git identities without echoing data that matches a rule."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = re.compile(
    r"(^|/)(?:\.private|\.storage|\.env(\..*)?|cello_registration\.txt|credentials\.json|"
    r"[^/]+\.(?:db|sqlite3?|log|har|key|pem|plist|pyc|zip))(?:/|$)",
    re.I,
)
RULES = {
    "email": rb"[\w.+-]+@[a-z0-9.-]+\.[a-z]{2,}\b",
    "local path": rb"/(?:Users|home)/[^/\s]+/",
    "personal endpoint": rb"https?://[^\s/]+\.(?:local|duckdns\.org|ui\.nabu\.casa)\b",
    "client registration": rb"[a-z0-9/+]{40,}={0,2}-Ver[0-9.]+",
    "authorization": rb"(?:basic|bearer)\s+[a-z0-9.+/=_-]{20,}",
    "github credential": rb"(?:gh[pousr]_|github_pat_)[a-z0-9_]{20,}",
}
PRIVATE_EMAIL = re.compile(rb"(?:noreply@github\.com|[^@\s]+@users\.noreply\.github\.com)")


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def main() -> int:
    findings = []
    files = git("ls-files", "-z").decode().split("\0")
    for name in filter(None, files):
        path = ROOT / name
        if path.is_symlink() or PRIVATE.search(name):
            findings.append(f"{name} (private path or link)")
            continue
        data = path.read_bytes().replace(b"brand/icon@2x.png", b"brand/icon.png")
        for rule, pattern in RULES.items():
            if re.search(pattern, data, re.I):
                findings.append(f"{name} ({rule})")
    for identity in git("log", "--format=%ae%n%ce", "HEAD").splitlines():
        if not PRIVATE_EMAIL.fullmatch(identity):
            findings.append("Commit contains a non-noreply email")
            break
    for finding in findings:
        print(finding)
    print(f"Privacy scan completed with {len(findings)} findings")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
