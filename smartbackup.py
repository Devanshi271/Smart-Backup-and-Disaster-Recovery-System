#!/usr/bin/env python3
"""
Smart Backup and Disaster Recovery System
-----------------------------------------
Automated, versioned backups for Linux using:
  * rsync   - efficient snapshots (unchanged files are hard-linked via --link-dest)
  * SHA-256 - integrity verification and change detection
  * SQLite  - backup history, per-file metadata, logs
  * cron    - scheduled automation

Usage examples:
  ./smartbackup.py backup  --source ~/Documents --dest /mnt/backups
  ./smartbackup.py list
  ./smartbackup.py history --file notes/todo.txt
  ./smartbackup.py verify  --id 3
  ./smartbackup.py restore --id 3 --file notes/todo.txt --target ~/restored
  ./smartbackup.py restore --id 3 --target ~/restored          # whole snapshot
  ./smartbackup.py logs --limit 20
  ./smartbackup.py schedule --source ~/Documents --dest /mnt/backups --cron "0 2 * * *"
"""

import argparse
import hashlib
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

APP_DIR = Path(os.environ.get("SMARTBACKUP_HOME", Path.home() / ".smartbackup"))
DB_PATH = APP_DIR / "backups.db"
LOG_PATH = APP_DIR / "smartbackup.log"

SCHEMA = """
CREATE TABLE IF NOT EXISTS backups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    source      TEXT NOT NULL,
    snapshot    TEXT NOT NULL,
    status      TEXT NOT NULL,
    total_files INTEGER DEFAULT 0,
    new_files   INTEGER DEFAULT 0,
    modified    INTEGER DEFAULT 0,
    deleted     INTEGER DEFAULT 0,
    total_bytes INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS files (
    backup_id INTEGER NOT NULL REFERENCES backups(id) ON DELETE CASCADE,
    relpath   TEXT NOT NULL,
    sha256    TEXT NOT NULL,
    size      INTEGER NOT NULL,
    mtime     REAL NOT NULL,
    change    TEXT NOT NULL,           -- new | modified | unchanged
    PRIMARY KEY (backup_id, relpath)
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_path ON files(relpath);
"""


# ----------------------------------------------------------------- helpers
def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect():
    APP_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def setup_logging():
    APP_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=LOG_PATH,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )


def log(conn, level, message):
    getattr(logging, level.lower())(message)
    conn.execute("INSERT INTO events (ts, level, message) VALUES (?,?,?)",
                 (now(), level.upper(), message))
    conn.commit()
    print(f"[{level.upper()}] {message}")


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def walk_files(root):
    root = Path(root)
    for p in root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            yield p, str(p.relative_to(root))


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def get_backup(conn, backup_id):
    row = conn.execute("SELECT * FROM backups WHERE id=?", (backup_id,)).fetchone()
    if not row:
        sys.exit(f"No backup with id {backup_id}")
    return row


# ----------------------------------------------------------------- backup
def cmd_backup(args):
    if shutil.which("rsync") is None:
        sys.exit("rsync is not installed. Install it with: sudo apt install rsync")

    source = Path(args.source).expanduser().resolve()
    dest = Path(args.dest).expanduser().resolve()
    if not source.is_dir():
        sys.exit(f"Source is not a directory: {source}")
    dest.mkdir(parents=True, exist_ok=True)

    conn = connect()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    snapshot = dest / f"snapshot-{stamp}"

    # previous successful backup of this source -> used for hard-linking and diffing
    prev = conn.execute(
        "SELECT * FROM backups WHERE source=? AND status='success' ORDER BY id DESC LIMIT 1",
        (str(source),)).fetchone()
    prev_hashes = {}
    if prev:
        for r in conn.execute("SELECT relpath, sha256 FROM files WHERE backup_id=?", (prev["id"],)):
            prev_hashes[r["relpath"]] = r["sha256"]

    cur = conn.execute(
        "INSERT INTO backups (created_at, source, snapshot, status) VALUES (?,?,?, 'running')",
        (now(), str(source), str(snapshot)))
    backup_id = cur.lastrowid
    conn.commit()
    log(conn, "info", f"Backup #{backup_id} started: {source} -> {snapshot}")

    cmd = ["rsync", "-a", "--delete"]
    for pattern in args.exclude or []:
        cmd += ["--exclude", pattern]
    if prev and Path(prev["snapshot"]).is_dir():
        cmd += ["--link-dest", prev["snapshot"]]  # unchanged files become hard links
    cmd += [f"{source}/", f"{snapshot}/"]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        conn.execute("UPDATE backups SET status='failed' WHERE id=?", (backup_id,))
        conn.commit()
        log(conn, "error", f"Backup #{backup_id} failed: {result.stderr.strip()}")
        sys.exit(1)

    # Checksum every file in the new snapshot and classify the change
    new = modified = total_bytes = count = 0
    rows = []
    for path, rel in walk_files(snapshot):
        digest = sha256_file(path)
        st = path.stat()
        if rel not in prev_hashes:
            change = "new"; new += 1
        elif prev_hashes[rel] != digest:
            change = "modified"; modified += 1
        else:
            change = "unchanged"
        rows.append((backup_id, rel, digest, st.st_size, st.st_mtime, change))
        total_bytes += st.st_size
        count += 1
    deleted = len(set(prev_hashes) - {r[1] for r in rows})

    conn.executemany("INSERT INTO files VALUES (?,?,?,?,?,?)", rows)
    conn.execute(
        """UPDATE backups SET status='success', total_files=?, new_files=?, modified=?,
           deleted=?, total_bytes=? WHERE id=?""",
        (count, new, modified, deleted, total_bytes, backup_id))
    conn.commit()
    log(conn, "info",
        f"Backup #{backup_id} complete: {count} files ({human(total_bytes)}), "
        f"{new} new, {modified} modified, {deleted} deleted")

    if args.keep:
        apply_retention(conn, str(source), args.keep)


def apply_retention(conn, source, keep):
    old = conn.execute(
        "SELECT * FROM backups WHERE source=? AND status='success' ORDER BY id DESC LIMIT -1 OFFSET ?",
        (source, keep)).fetchall()
    for b in old:
        shutil.rmtree(b["snapshot"], ignore_errors=True)
        conn.execute("DELETE FROM backups WHERE id=?", (b["id"],))
        log(conn, "info", f"Retention: removed old backup #{b['id']}")
    conn.commit()


# ----------------------------------------------------------------- list / history / logs
def cmd_list(args):
    conn = connect()
    rows = conn.execute("SELECT * FROM backups ORDER BY id DESC").fetchall()
    if not rows:
        print("No backups yet.")
        return
    print(f"{'ID':>4}  {'Date':19}  {'Status':8}  {'Files':>6}  {'Size':>9}  {'New':>4} {'Mod':>4} {'Del':>4}  Source")
    for r in rows:
        print(f"{r['id']:>4}  {r['created_at']:19}  {r['status']:8}  {r['total_files']:>6}  "
              f"{human(r['total_bytes']):>9}  {r['new_files']:>4} {r['modified']:>4} {r['deleted']:>4}  {r['source']}")


def cmd_history(args):
    conn = connect()
    rows = conn.execute(
        """SELECT b.id, b.created_at, f.sha256, f.size, f.change
           FROM files f JOIN backups b ON b.id=f.backup_id
           WHERE f.relpath=? ORDER BY b.id""", (args.file,)).fetchall()
    if not rows:
        print(f"No history for '{args.file}'")
        return
    print(f"History of {args.file}")
    for r in rows:
        print(f"  backup #{r['id']:<3} {r['created_at']}  {r['change']:9} "
              f"{human(r['size']):>9}  {r['sha256'][:16]}...")


def cmd_logs(args):
    conn = connect()
    rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (args.limit,)).fetchall()
    for r in reversed(rows):
        print(f"{r['ts']} [{r['level']}] {r['message']}")


# ----------------------------------------------------------------- verify / restore
def cmd_verify(args):
    conn = connect()
    b = get_backup(conn, args.id)
    snap = Path(b["snapshot"])
    if not snap.is_dir():
        sys.exit(f"Snapshot directory missing: {snap}")
    ok = bad = missing = 0
    for r in conn.execute("SELECT relpath, sha256 FROM files WHERE backup_id=?", (args.id,)):
        p = snap / r["relpath"]
        if not p.exists():
            print(f"MISSING   {r['relpath']}"); missing += 1
        elif sha256_file(p) != r["sha256"]:
            print(f"CORRUPT   {r['relpath']}"); bad += 1
        else:
            ok += 1
    verdict = "PASSED" if not (bad or missing) else "FAILED"
    log(conn, "info" if verdict == "PASSED" else "error",
        f"Verify backup #{args.id}: {verdict} (ok={ok}, corrupt={bad}, missing={missing})")
    sys.exit(0 if verdict == "PASSED" else 2)


def cmd_restore(args):
    conn = connect()
    b = get_backup(conn, args.id)
    snap = Path(b["snapshot"])
    target = Path(args.target).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)

    if args.file:
        entries = conn.execute("SELECT relpath, sha256 FROM files WHERE backup_id=? AND relpath=?",
                               (args.id, args.file)).fetchall()
        if not entries:
            sys.exit(f"'{args.file}' not found in backup #{args.id}")
    else:
        entries = conn.execute("SELECT relpath, sha256 FROM files WHERE backup_id=?", (args.id,)).fetchall()

    restored = failed = 0
    for e in entries:
        src, dst = snap / e["relpath"], target / e["relpath"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if sha256_file(dst) == e["sha256"]:   # confirm the restored copy is intact
            restored += 1
        else:
            failed += 1
            print(f"Checksum mismatch after restore: {e['relpath']}")
    log(conn, "info" if not failed else "error",
        f"Restore from backup #{args.id} to {target}: {restored} restored, {failed} failed")


# ----------------------------------------------------------------- cron
def cmd_schedule(args):
    script = Path(__file__).resolve()
    line = (f"{args.cron} {sys.executable} {script} backup --source '{args.source}' "
            f"--dest '{args.dest}' --keep {args.keep} >> {LOG_PATH} 2>&1")
    marker = f"# smartbackup:{Path(args.source).expanduser().resolve()}"
    existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    lines = existing.splitlines()
    # drop any previous job for the same source
    cleaned, skip = [], False
    for ln in lines:
        if skip:
            skip = False
            continue
        if ln.strip() == marker:
            skip = True
            continue
        cleaned.append(ln)
    cleaned += [marker, line]
    subprocess.run(["crontab", "-"], input="\n".join(cleaned) + "\n", text=True, check=True)
    print(f"Scheduled: {line}")


# ----------------------------------------------------------------- CLI
def build_parser():
    p = argparse.ArgumentParser(description="Smart Backup and Disaster Recovery System")
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("backup", help="create a new versioned backup")
    b.add_argument("--source", required=True)
    b.add_argument("--dest", required=True)
    b.add_argument("--exclude", action="append", help="rsync exclude pattern (repeatable)")
    b.add_argument("--keep", type=int, default=0, help="keep only the newest N backups (0 = keep all)")
    b.set_defaults(func=cmd_backup)

    sub.add_parser("list", help="list all backups").set_defaults(func=cmd_list)

    h = sub.add_parser("history", help="show every stored version of a file")
    h.add_argument("--file", required=True, help="path relative to the backup source")
    h.set_defaults(func=cmd_history)

    v = sub.add_parser("verify", help="re-check a backup's SHA-256 checksums")
    v.add_argument("--id", type=int, required=True)
    v.set_defaults(func=cmd_verify)

    r = sub.add_parser("restore", help="restore a file or a whole snapshot")
    r.add_argument("--id", type=int, required=True)
    r.add_argument("--file", help="single file to restore (relative path); omit for everything")
    r.add_argument("--target", required=True)
    r.set_defaults(func=cmd_restore)

    lg = sub.add_parser("logs", help="show recent log events")
    lg.add_argument("--limit", type=int, default=20)
    lg.set_defaults(func=cmd_logs)

    s = sub.add_parser("schedule", help="install a cron job")
    s.add_argument("--source", required=True)
    s.add_argument("--dest", required=True)
    s.add_argument("--cron", default="0 2 * * *", help='cron expression (default: daily 2 AM)')
    s.add_argument("--keep", type=int, default=7)
    s.set_defaults(func=cmd_schedule)
    return p


if __name__ == "__main__":
    setup_logging()
    args = build_parser().parse_args()
    args.func(args)
