"""Local, cooperative edit reservations. SQLite transactions are the only lock manager."""
from pathlib import Path
import hashlib
import os
import re
import sqlite3
import time

TTL = 20 * 60
MISSING = "-"
DIRECTORY = "<dir>"
SCHEMA = """
CREATE TABLE IF NOT EXISTS turns(sid TEXT PRIMARY KEY, tid TEXT, started REAL);
CREATE TABLE IF NOT EXISTS tasks(
 id INTEGER PRIMARY KEY, sid TEXT, tid TEXT, root TEXT, started REAL,
 state TEXT DEFAULT 'active', note TEXT DEFAULT '', proof TEXT DEFAULT '',
 UNIQUE(sid,tid,root));
CREATE TABLE IF NOT EXISTS edits(
 task INTEGER, path TEXT, original TEXT, digest TEXT, changed REAL,
 PRIMARY KEY(task,path));
CREATE INDEX IF NOT EXISTS edits_by_path ON edits(path,changed);
CREATE TABLE IF NOT EXISTS leases(path TEXT PRIMARY KEY, task INTEGER, until REAL);
CREATE TABLE IF NOT EXISTS warned(sid TEXT,tid TEXT,path TEXT,digest TEXT,PRIMARY KEY(sid,tid,path));
CREATE TABLE IF NOT EXISTS trees(
 id INTEGER PRIMARY KEY, main TEXT, folder TEXT UNIQUE, base TEXT, branch TEXT,
 manifest TEXT, state TEXT, target_task INTEGER);
CREATE TABLE IF NOT EXISTS events(event TEXT PRIMARY KEY, at REAL);
"""

class Refused(Exception):
    pass

def connect(home):
    home.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / "coord.sqlite", timeout=2)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.execute("BEGIN IMMEDIATE")
    return db

def canonical(p):
    return os.path.normcase(str(Path(p).resolve()))

def repo(p):
    for parent in (Path(p), *Path(p).parents):
        if (parent / ".git").exists():
            return canonical(parent)
    return None

def digest(p):
    try:
        with open(p, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return MISSING
    except (IsADirectoryError, PermissionError):
        # A missing path can become a directory after reservation. Windows
        # reports EACCES for opening directories. Track the path, not its tree.
        if os.path.isdir(p):
            return DIRECTORY
        raise

def group(p):
    # Reserve Unity sidecars as one logical resource, including folder meta files.
    return p[:-5] if p.lower().endswith(".meta") else p

def patch_paths(command, cwd):
    result = []
    for line in command.splitlines():
        match = re.fullmatch(r"\*\*\* (?:Update File|Add File|Delete File|Move to): (.+)", line.strip())
        if match:
            result.append(Path(cwd) / match[1].strip())
    if not result:
        raise Refused("无法识别补丁路径，请用标准 apply_patch 格式。")
    return result

def task(db, ident):
    row = db.execute("SELECT * FROM tasks WHERE id=?", (ident,)).fetchone()
    if not row:
        raise Refused(f"找不到任务 #{ident}")
    return row

def edits(db, ident):
    return db.execute("SELECT * FROM edits WHERE task=? ORDER BY path", (ident,)).fetchall()

def refresh(db, ident, paths=None):
    for item in edits(db, ident):
        if paths is not None and item["path"] not in paths:
            continue
        current = digest(item["path"])
        if current != item["digest"]:
            db.execute("UPDATE edits SET digest=?,changed=? WHERE task=? AND path=?",
                       (current, time.time(), ident, item["path"]))

def finish(db, ident, reason):
    # A missing PostToolUse may mean a shell write or an interrupt. Record observed
    # changes only, never a test result or an assertion about the author.
    refresh(db, ident)
    db.execute("DELETE FROM leases WHERE task=?", (ident,))
    changed = any(e["original"] != e["digest"] for e in edits(db, ident))
    state = ("pending" if reason == "stop" else reason) if changed else "unchanged"
    db.execute("UPDATE tasks SET state=? WHERE id=? AND state='active'", (state, ident))

def expire(db):
    for row in db.execute("SELECT DISTINCT task FROM leases WHERE until<=?", (time.time(),)).fetchall():
        finish(db, row[0], "expired")

def end_turn(db, sid, tid, reason):
    for row in db.execute("SELECT id FROM tasks WHERE sid=? AND tid=? AND state='active'",
                          (sid, tid)).fetchall():
        finish(db, row[0], reason)
    db.execute("DELETE FROM warned WHERE sid=? AND tid=?", (sid, tid))
    db.execute("UPDATE turns SET tid='' WHERE sid=? AND tid=?", (sid, tid))

def reserve(db, sid, tid, paths, *, check_age=True):
    """Caller owns BEGIN IMMEDIATE. No partial reservations on a busy path."""
    now = time.time()
    expire(db)
    turn = db.execute("SELECT started FROM turns WHERE sid=? AND tid=?", (sid, tid)).fetchone()
    batch = {}
    for raw in paths:
        p = canonical(raw)
        root = repo(Path(p).parent)
        if root:
            if ".git" in Path(p).relative_to(root).parts:
                raise Refused("不支持直接编辑 Git 元数据。")
            batch[p] = root
    warnings = []
    rows = []
    for p, root in batch.items():
        owner = db.execute("""SELECT t.* FROM leases l JOIN tasks t ON t.id=l.task
                              WHERE l.path=?""", (group(p),)).fetchone()
        if owner and (owner["sid"], owner["tid"]) != (sid, tid):
            raise Refused(f"{p} 已由 #{owner['id']} 预约。先改独立文件，之后重新读取再试。"
                          "长时间重叠可用 isolate。禁止用其他写入方式绕过。")
        value = digest(p)
        previous = db.execute("""SELECT e.digest FROM edits e JOIN tasks t ON t.id=e.task
                                WHERE t.sid=? AND t.tid=? AND e.path=?""", (sid, tid, p)).fetchone()
        if previous:
            stale = previous[0] != value
        elif check_age and turn:
            stale = (value != MISSING and os.stat(p).st_mtime > turn[0]) or db.execute(
                "SELECT 1 FROM edits WHERE path=? AND changed>? AND original!=digest",
                (p, turn[0])).fetchone()
        else:
            stale = False
        if stale and not db.execute("SELECT 1 FROM warned WHERE sid=? AND tid=? AND path=? AND digest=?",
                                    (sid, tid, p, value)).fetchone():
            warnings.append((sid, tid, p, value))
        rows.append((root, p, value))
    if warnings:
        db.executemany("INSERT OR REPLACE INTO warned VALUES(?,?,?,?)", warnings)
        raise Refused("文件在本轮开始或上次写入后有变化。重新读取并核对后再试，禁止直接重放旧补丁。"
                      + " ".join(w[2] for w in warnings))
    ids = set()
    for root, p, value in rows:
        db.execute("""INSERT INTO tasks(sid,tid,root,started) VALUES(?,?,?,?)
                      ON CONFLICT(sid,tid,root) DO UPDATE SET state='active',proof=''""",
                   (sid, tid, root, now))
        ident = db.execute("SELECT id FROM tasks WHERE sid=? AND tid=? AND root=?",
                           (sid, tid, root)).fetchone()[0]
        ids.add(ident)
        db.execute("INSERT OR IGNORE INTO edits VALUES(?,?,?,?,?)", (ident, p, value, value, now))
        db.execute("INSERT OR REPLACE INTO leases VALUES(?,?,?)", (group(p), ident, now + TTL))
        db.execute("DELETE FROM warned WHERE sid=? AND tid=? AND path=?", (sid, tid, p))
    db.execute("""UPDATE leases SET until=? WHERE task IN (
                  SELECT id FROM tasks WHERE sid=? AND tid=? AND state='active')""", (now+TTL, sid, tid))
    return sorted(ids)

def changed_files(db, ident):
    return [r for r in edits(db, ident) if r["original"] != r["digest"]]

def out_of_date(db, ident):
    return [e["path"] for e in changed_files(db, ident) if digest(e["path"]) != e["digest"]]

def accept(db, ident, proof):
    row = task(db, ident)
    if row["state"] not in ("pending","interrupted","expired") or not proof.strip():
        raise Refused("只能凭实际证据验收已结束且有变更的任务。")
    if out_of_date(db, ident):
        raise Refused("文件已变化，旧版本不能直接验收。请检查后续任务。")
    db.execute("UPDATE tasks SET state='accepted',proof=? WHERE id=?", (proof, ident))

def show(db, ident=None, history=False):
    rows = [task(db, ident)] if ident else db.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
    found = False
    for row in rows:
        state, num, root = row["state"], row["id"], row["root"]
        if not ident and not history and state in ("unchanged","superseded","integrated"):
            continue
        items = edits(db, num) if state == "active" else changed_files(db, num)
        stale = set(out_of_date(db, num)) if state not in ("active","superseded","integrated") else set()
        if not ident and not history and state=="accepted" and not stale:
            continue
        found = True
        label = "版本已变化" if stale else ""
        if state == "active":
            lease = db.execute("SELECT MIN(until) FROM leases WHERE task=?",(num,)).fetchone()[0]
            if lease:
                label = ("预约已过期，下一次写入时回收" if lease <= time.time() else
                         "预约至 "+time.strftime("%H:%M:%S",time.localtime(lease)))
        if state == "accepted" and stale:
            state = "outdated"
        print(f"#{num} {state} {label} {root}  {row['note']}  {row['proof']}")
        if ident:
            link = "codex://threads/"+row["sid"] if row["sid"]!="integrate" else "工作树集成"
            print("  来源", link, time.strftime("%Y-%m-%d %H:%M", time.localtime(row["started"])))
        for e in items:
            p = e["path"]
            print("  ", os.path.relpath(p, root), "（已变化）" if p in stale else "")
    if not ident:
        for t in db.execute("SELECT * FROM trees WHERE state!='recycled'"):
            found = True
            print(f"WT-{t['id']} {t['state']} {t['folder']} → {t['main']}")
    if not found:
        print("没有活跃或待处理的任务。")
