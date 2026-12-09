#!/usr/bin/env python3
"""
va-watch — register wake-ups with the Telegram⇄Claude bridge.

The bridge injects VA_CHAT_ID, VA_AGENT and VA_INSTANCE_DIR into every agent
turn; this tool writes rows into <instance>/watches.db that the bridge's poll
loop fires, waking the agent that registered them.

  va-watch pid <pid> "<note>" [expire_hours]    wake when that pid exits
  va-watch file <path> "<note>" [expire_hours]  wake when that file appears
  va-watch in <minutes> "<note>"                wake after a delay
  va-watch run "<note>" -- <command> [args...]  start a job detached, log its
                                                output, wake when it exits
  va-watch list                                 last 20 watches
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime

DEFAULT_EXPIRE_H = 8


def die(msg):
    print(f"va-watch: {msg}", file=sys.stderr)
    sys.exit(1)


def main(argv):
    instance_dir = os.path.expanduser(
        os.environ.get("VA_INSTANCE_DIR") or "~/.agent-bridge"
    )
    os.makedirs(instance_dir, exist_ok=True)
    db_path = os.path.join(instance_dir, "watches.db")
    if not argv:
        print(__doc__.strip())
        return 0
    cmd, args = argv[0], argv[1:]

    conn = sqlite3.connect(db_path, timeout=15)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS watches(
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             chat_id INTEGER NOT NULL,
             kind TEXT NOT NULL,
             target TEXT,
             note TEXT,
             created_at REAL,
             fire_at REAL,
             expires_at REAL,
             status TEXT DEFAULT 'pending',
             fired_at REAL,
             agent TEXT)"""
    )
    # Databases from before per-chat agent switching lack the column.
    if "agent" not in [r[1] for r in conn.execute("PRAGMA table_info(watches)")]:
        conn.execute("ALTER TABLE watches ADD COLUMN agent TEXT")

    if cmd == "list":
        rows = conn.execute(
            "SELECT id, kind, target, note, created_at, fire_at, status"
            " FROM watches ORDER BY id DESC LIMIT 20"
        ).fetchall()
        if not rows:
            print("no watches.")
            return 0
        for wid, kind, target, note, created_at, fire_at, status in rows:
            when = datetime.fromtimestamp(created_at).strftime("%b %d %H:%M")
            extra = ""
            if kind == "at" and fire_at:
                extra = f" fires {datetime.fromtimestamp(fire_at).strftime('%b %d %H:%M')}"
            print(f"#{wid} [{status}] {kind} {target}{extra} — {note} ({when})")
        return 0

    chat_id = os.environ.get("VA_CHAT_ID")
    if not chat_id:
        # Never register a watch with no destination.
        die(
            "no VA_CHAT_ID in the environment — this shell was not spawned by the "
            "bridge, so a watch registered here could never be delivered. Refusing."
        )

    now = time.time()

    def add(kind, target, note, fire_at, expires_at):
        conn.execute(
            "INSERT INTO watches(chat_id, kind, target, note, created_at, fire_at,"
            " expires_at, status, agent) VALUES(?,?,?,?,?,?,?, 'pending', ?)",
            (int(chat_id), kind, target, note, now, fire_at, expires_at,
             os.environ.get("VA_AGENT") or None),
        )
        conn.commit()

    if cmd == "pid":
        if len(args) < 2:
            die('usage: va-watch pid <pid> "<note>" [expire_hours]')
        try:
            pid = int(args[0])
        except ValueError:
            die(f"'{args[0]}' is not a pid")
        alive = True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        except PermissionError:
            pass
        if not alive:
            die(
                f"pid {pid} is ALREADY DEAD — a watch on it would fire instantly and "
                "tell you nothing. Just check its output and report the result now, "
                "or watch the real worker pid / a marker file the job writes when done."
            )
        note = args[1]
        expire_h = float(args[2]) if len(args) > 2 else DEFAULT_EXPIRE_H
        add("pid", str(pid), note, None, now + expire_h * 3600)
        print(f"watching pid {pid} — you'll be woken when it exits (expires in {expire_h:g}h).")

    elif cmd == "file":
        if len(args) < 2:
            die('usage: va-watch file <path> "<note>" [expire_hours]')
        path = os.path.abspath(os.path.expanduser(args[0]))
        if os.path.exists(path):
            die(
                f"{path} ALREADY EXISTS — a watch on it would fire instantly and "
                "tell you nothing. Just read it and report the result now, or watch "
                "a marker file the job writes when it finishes."
            )
        note = args[1]
        expire_h = float(args[2]) if len(args) > 2 else DEFAULT_EXPIRE_H
        add("file", path, note, None, now + expire_h * 3600)
        print(f"watching for {path} — you'll be woken when it appears (expires in {expire_h:g}h).")

    elif cmd == "in":
        if len(args) < 2:
            die('usage: va-watch in <minutes> "<note>"')
        try:
            minutes = float(args[0])
        except ValueError:
            die(f"'{args[0]}' is not a number of minutes")
        if minutes <= 0:
            die("minutes must be > 0")
        note = args[1]
        fire_at = now + minutes * 60
        add("at", "", note, fire_at, fire_at + DEFAULT_EXPIRE_H * 3600)
        print(
            f"wake-up scheduled for "
            f"{datetime.fromtimestamp(fire_at).strftime('%H:%M:%S')} ({minutes:g} min)."
        )

    elif cmd == "run":
        usage = 'usage: va-watch run "<note>" -- <command> [args...]'
        if len(args) < 2:
            die(usage)
        note, command = args[0], args[1:]
        if command[0] == "--":
            command = command[1:]
        if not command:
            die(usage)
        # A single argument is a shell line; several are an exact argv.
        argv = ["/bin/sh", "-c", command[0]] if len(command) == 1 else command
        log_dir = os.path.join(instance_dir, "log", "jobs")
        os.makedirs(log_dir, exist_ok=True)
        fd, log_path = tempfile.mkstemp(
            prefix=time.strftime("%Y%m%d-%H%M%S-"), suffix=".log", dir=log_dir)
        try:
            # Its own session, so it outlives the agent turn that started it —
            # some agents kill everything left in their process group.
            job = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as e:
            os.close(fd)
            os.unlink(log_path)
            die(f"could not start {argv[0]!r}: {e}")
        os.close(fd)
        add("pid", str(job.pid), note, None, now + DEFAULT_EXPIRE_H * 3600)
        print(
            f"started pid {job.pid} detached — output goes to {log_path}\n"
            f"you'll be woken when it exits (expires in {DEFAULT_EXPIRE_H:g}h). "
            "Do not wait for it; end your turn."
        )

    else:
        die(f"unknown command '{cmd}'. Commands: pid, file, in, run, list")
    return 0


def cli():
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    cli()
