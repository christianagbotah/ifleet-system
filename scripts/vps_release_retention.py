#!/usr/bin/env python3
"""Fleetivo retention: dry-run by default; only deployment-managed immutable releases."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request

REPO = "christianagbotah/ifleet-system"
ROOT = Path("/home/lightworld/deployments/ifleetpro/releases")
LOCK = Path("/run/lock/ifleetpro-deploy.lock")
ID = re.compile(r"[0-9a-f]{40}")
SHA = re.compile(r"[0-9a-f]{64}")
ENVIRONMENTS = ("production", "demo")
CONFIG_ROOTS = ("/etc/systemd/system", "/usr/lib/systemd/system",
                "/etc/nginx", "/etc/cron.d", "/var/spool/cron",
                "/home/lightworld/shared/ops", "/etc/supervisord.d")
PROTECTED_NAMES = {".env", ".git", "uploads", "upload", "db", "backups",
                   "logs", "data", "secrets", "credentials", "hooks.json"}
def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def trusted(path, directory=False):
    st = path.lstat()
    require(not path.is_symlink() and st.st_uid == 0 and not st.st_mode & 0o022,
            "untrusted path: " + str(path))
    require(stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode),
            "unexpected path type: " + str(path))
    require(directory or st.st_nlink == 1, "hard-linked file: " + str(path))

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def load_state(root):
    trusted(root, True)
    trusted(root / "state.json")
    state = json.loads((root / "state.json").read_text())
    require(state.get("schema") == 1, "unsupported state")
    records = state["releases"]
    require(isinstance(records, dict) and all(ID.fullmatch(i) for i in records),
            "invalid release identifiers")
    keep = {state["current"], state["previous"]}
    require(len(keep) == 2 and keep <= records.keys(), "two known-good releases required")
    for ident in keep:
        require(records[ident].get("health_verified") is True and
                records[ident].get("rollback_compatible") is True,
                "missing health/rollback certification")
    for ident, reason in state.get("exceptions", {}).items():
        require(ident in records and isinstance(reason, str) and reason.strip(),
                "invalid retention exception")
        keep.add(ident)
    for name in ("current", "previous"):
        link = root / name
        require(link.is_symlink() and os.readlink(link) == state[name],
                "pointer disagrees with state: " + name)
    return state, keep

def mount_paths():
    paths = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        raw = line.split()[4]
        paths.append(Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), raw)))
    return paths

def verify_tree(root, ident, record):
    path = root / ident
    require(ID.fullmatch(ident) and path.resolve() == path, "invalid release path")
    trusted(path, True)
    require(not any(m == path or path in m.parents for m in mount_paths()), "mounted release")
    expected = record["files"]
    require(isinstance(expected, dict) and expected, "missing immutable file manifest")
    actual = {}
    for directory, dirs, files in os.walk(path, followlinks=False):
        base = Path(directory)
        trusted(base, True)
        for name in dirs + files:
            entry = base / name
            require(name.lower() not in PROTECTED_NAMES and
                    not name.lower().startswith(".env") and
                    not name.lower().endswith((".db", ".sqlite", ".sqlite3", ".sql", ".pem", ".key")),
                    "protected content: " + str(entry))
            if name in dirs:
                trusted(entry, True)
            else:
                trusted(entry)
                relative = entry.relative_to(path).as_posix()
                actual[relative] = digest(entry)
    require(actual == expected, "release contents differ from verified manifest")
    return path

def referenced(path):
    target = str(path)
    def matches(value):
        return value == target or target + "/" in value
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            entries = [proc / x for x in ("cwd", "root", "exe")]
            entries.extend((proc / "fd").iterdir())
            for entry in entries:
                try:
                    if matches(os.readlink(entry)):
                        return True
                except FileNotFoundError:
                    pass
            for name in ("cmdline", "maps"):
                if matches((proc / name).read_bytes().decode(errors="replace")):
                    return True
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            raise RuntimeError("cannot inspect process dependencies")
    for directory in CONFIG_ROOTS:
        if not Path(directory).exists():
            continue
        result = subprocess.run(["grep", "-rFl", "--", target, directory],
                                capture_output=True, text=True, timeout=30)
        require(result.returncode in (0, 1), "service reference scan incomplete")
        if result.returncode == 0:
            return True
    return False

def verify_remote(ident, record):
    tag = record["tag"]
    asset = record["asset"]
    expected = record["sha256"]
    require(tag == "fleetivo-" + ident and asset == "fleetivo-runtime-" + ident + ".tar.gz"
            and SHA.fullmatch(expected), "invalid release receipt")
    api = "https://api.github.com/repos/" + REPO + "/releases/tags/" + tag
    req = urllib.request.Request(api, headers={"User-Agent": "fleetivo-retention",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as response:
        release = json.load(response)
    require(not release["draft"] and not release["prerelease"] and
            release["tag_name"] == tag, "not a published production release")
    assets = [a for a in release["assets"] if a["name"] == asset and a["state"] == "uploaded"]
    require(len(assets) == 1 and assets[0].get("digest") == "sha256:" + expected,
            "GitHub asset digest does not match receipt")
    url = "https://github.com/" + REPO + "/releases/download/" + tag + "/" + asset
    require(assets[0]["browser_download_url"] == url, "unexpected artifact URL")
    h = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(url, timeout=60) as response:
        for block in iter(lambda: response.read(1024 * 1024), b""):
            size += len(block)
            require(size <= assets[0]["size"], "artifact exceeds declared size")
            h.update(block)
    require(size == assets[0]["size"] and h.hexdigest() == expected,
            "downloaded artifact failed integrity verification")

def emit(event, **values):
    print(json.dumps({"time": int(time.time()), "event": event, **values}), flush=True)

def maintain(root, apply=False):
    if not root.exists():
        emit("unmanaged_environment", path=str(root))
        return
    state, keep = load_state(root)
    records = state["releases"]
    # All retained releases must be intact and recoverable before any removal.
    for ident in sorted(keep):
        verify_tree(root, ident, records[ident])
        if apply:
            verify_remote(ident, records[ident])
    # Unknown directories are never removed. Every recorded release is checked independently.
    for ident, record in sorted(records.items()):
        if ident in keep:
            emit("retained", release=ident)
            continue
        path = root / ident
        if not path.exists():
            emit("already_absent", release=ident)
            continue
        path = verify_tree(root, ident, record)
        if referenced(path):
            emit("active_dependency", release=ident)
            continue
        if not apply:
            emit("candidate_pending_remote_verification", release=ident)
            continue
        verify_remote(ident, record)
        # Recheck state, content and active dependency under the same deployment lock.
        fresh, fresh_keep = load_state(root)
        require(fresh == state and ident not in fresh_keep, "deployment state changed")
        verify_tree(root, ident, record)
        require(not referenced(path), "release became active")
        size = sum(st.st_blocks * 512 for d, dirs, files in os.walk(path)
                   for st in [Path(d).stat()] + [(Path(d) / n).stat() for n in files])
        shutil.rmtree(path)
        emit("removed", release=ident, allocated_bytes=size)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="remove verified obsolete managed releases")
    parser.add_argument("--environment", choices=ENVIRONMENTS)
    args = parser.parse_args()
    require(os.geteuid() == 0, "root is required for complete dependency inspection")
    os.umask(0o077)
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = shutil.disk_usage("/").free
        for env in (args.environment,) if args.environment else ENVIRONMENTS:
            maintain(ROOT / env, args.apply)
        emit("summary", dry_run=not args.apply, available_before=before,
             available_after=shutil.disk_usage("/").free)
if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit("blocked", reason=str(exc))
        sys.exit(1)
