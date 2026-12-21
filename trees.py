"""Opt-in, detached worktrees with conservative, index-free integration."""
import json
import os
from pathlib import Path
import subprocess
import uuid
from coord import Refused, canonical, digest, reserve, finish, expire, repo

def git(root, *args, data=None, allowed=(0,)):
    proc = subprocess.run(["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(root), *args],
                          input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode not in allowed:
        raise Refused(proc.stderr.decode(errors="replace").strip() or f"git {args[0]} 失败")
    return proc.stdout

def value(root, *args):
    return git(root, *args).decode().strip()

def create(db, home, cwd):
    root = canonical(value(cwd, "rev-parse", "--show-toplevel"))
    base = value(root, "rev-parse", "HEAD")
    branch = value(root, "rev-parse", "--abbrev-ref", "HEAD")
    folder = home / "worktrees" / uuid.uuid4().hex[:12]
    if folder.is_relative_to(Path(root)):
        raise Refused("隔离目录不能位于主仓库内。请在仓库外安装工具。")
    folder.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "--detach", str(folder), base)
    ident = db.execute("""INSERT INTO trees(main,folder,base,branch,state)
                          VALUES(?,?,?,?,'open')""", (root, str(folder), base, branch)).lastrowid
    print(f"WT-{ident} {folder}\n基线 {base}，仅含已提交内容。先核查 git status，勿复制整个工程缓存。")
    return ident

def get_tree(db, home, ident):
    t = db.execute("SELECT * FROM trees WHERE id=?", (ident,)).fetchone()
    if not t or t["state"] == "recycled":
        raise Refused("找不到可用的工作树。")
    src, dst = Path(t["folder"]), Path(t["main"])
    if (src.parent != home / "worktrees" or src.resolve().parent != home.resolve() / "worktrees"
            or src.is_symlink() or src.is_junction() or not (src/".git").is_file()
            or canonical(value(src, "rev-parse", "--show-toplevel")) != canonical(src)
            or canonical(value(dst, "rev-parse", "--show-toplevel")) != canonical(dst)
            or value(src, "rev-parse", "HEAD") != t["base"]
            or value(src, "rev-parse", "--abbrev-ref", "HEAD") != "HEAD"):
        raise Refused("工作树位置、类型或基线已变化，保留现场。")
    def common(root):
        return canonical(value(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if common(src) != common(dst) or not any(
        line.startswith("worktree ") and canonical(line[9:]) == canonical(src)
        for line in git(dst,"worktree","list","--porcelain","-z").decode().split("\0")):
        raise Refused("工作树 Git 身份不匹配。")
    return t

def safe(root, name):
    path = Path(root)
    rel = Path(name)
    if rel.anchor or ".." in rel.parts or any(
            s.rstrip(". ").lower() in (".git", ".codex", ".agents") or ":" in s for s in rel.parts):
        raise Refused(f"不支持此路径 {name}")
    for part in rel.parts:
        path /= part
        if path.is_symlink() or path.is_junction():
            raise Refused(f"不集成链接或连接点 {name}")
    if not path.resolve().is_relative_to(Path(root).resolve()):
        raise Refused(f"路径越界 {name}")
    return path

def changes(src, base):
    fields = git(src, "diff", "--no-renames", "--name-status", "-z", base, "--").decode().split("\0")[:-1]
    result = {}
    for status, name in zip(fields[::2], fields[1::2], strict=True):
        if status not in ("A", "M"):
            raise Refused(f"{name} 含删除、改名或类型变更，需人工处理。")
        result[name] = status
    for name in git(src,"ls-files","--others","--exclude-standard","-z").decode().split("\0")[:-1]:
        result[name] = "?"
    return result

def snapshot(src, names):
    files = {}
    for name in names:
        path = safe(src, name)
        if not path.is_file():
            raise Refused(f"只支持普通文件 {name}")
        files[name] = digest(path)
    return files

def clean_target(dst, changeset):
    for name, status in changeset.items():
        path = safe(dst, name)
        if status in ("?", "A") and path.exists():
            raise Refused(f"目标已存在 {name}")
        if status == "M" and not path.is_file():
            raise Refused(f"目标文件不存在 {name}")
        if repo(path.parent) != canonical(dst):
            raise Refused(f"不能写入嵌套仓库 {name}")
    dirty = git(dst,"status","--porcelain","-z","--untracked-files=all","--",*changeset)
    if dirty:
        raise Refused(f"目标有本地修改 {dirty.decode().split(chr(0))[0]}，请重读并在原会话协调。")
    normal = {s[2:] for s in git(dst,"ls-files","-v","-z","--",*changeset).decode().split("\0")
              if s.startswith("H ")}
    if normal != {n for n,k in changeset.items() if k=="M"}:
        raise Refused("目标索引状态特殊，保留现场。")

def integrate(db, home, ident, apply, caller=None):
    db.commit()  # Keep the slow part of preflight outside the shared write transaction.
    tree = get_tree(db, home, ident)
    src, dst, base = tree["folder"], tree["main"], tree["base"]
    if tree["state"] != "open":
        raise Refused("已处理的工作树不能重复集成。")
    def baseline():
        if (value(dst,"rev-parse","HEAD") != base or
                value(dst,"rev-parse","--abbrev-ref","HEAD") != tree["branch"]):
            raise Refused("主工程基线或分支已变化，需重新评审。")
    baseline()
    names = changes(src, base)
    if not names:
        raise Refused("没有待集成的修改。")
    before = snapshot(src, names)
    for name in names:
        print(names[name], name)
        if Path(name).suffix.lower() in {".unity", ".prefab", ".asset"}:
            raise Refused("Unity 序列化资产需单独评审和集成。")
        with open(Path(src) / name, "rb") as f:
            if b"\0" in f.read(8192):
                raise Refused(f"二进制文件需单独评审 {name}")
    clean_target(dst, names)
    # Include untracked additions without staging anything in either index.
    flags = ("--no-ext-diff","--no-textconv","--no-renames","--src-prefix=a/","--dst-prefix=b/","--binary")
    patch = git(src,"diff",*flags,base,"--")
    for name, status in names.items():
        if status == "?":
            patch += git(src,"diff","--no-index",*flags,"--","/dev/null",name,allowed=(1,))
    if b"GIT binary patch" in patch or b"version https://git-lfs.github.com/spec/" in patch:
        raise Refused("二进制补丁需要单独评审。")
    git(dst,"apply","--check","--whitespace=nowarn","-", data=patch)
    if not apply:
        print("预检通过。确认范围及语义后使用 integrate 编号 --apply。")
        return
    db.execute("BEGIN IMMEDIATE")
    expire(db)
    if db.execute("SELECT state FROM trees WHERE id=?", (ident,)).fetchone()[0]!="open":
        raise Refused("工作树状态已变化。")
    # Hand the caller's own active source edits to the integration transaction.
    # A different thread, even if idle, must finish or expire first.
    if caller is None:
        caller = os.environ.get("CODEX_THREAD_ID","")
    for row in db.execute("""SELECT t.id,t.tid,u.tid FROM tasks t LEFT JOIN turns u ON u.sid=t.sid
                             WHERE t.root=? AND t.state='active' AND t.sid=?""",
                          (canonical(src),caller)).fetchall():
        if row[1]==row[2]:
            finish(db,row[0],"stop")
    if db.execute("SELECT 1 FROM tasks WHERE root=? AND state='active'",(canonical(src),)).fetchone():
        raise Refused("隔离区仍有其他任务在修改，等待其结束。")
    sid, tid = "integrate", uuid.uuid4().hex
    reserve(db, sid, tid, [Path(dst)/n for n in names], check_age=False)
    if changes(src,base)!=names or snapshot(src,names)!=before:
        raise Refused("隔离目录在检查时有变化。")
    baseline()
    clean_target(dst,names)
    git(dst,"apply","--whitespace=nowarn","-",data=patch)
    rows = db.execute("SELECT id,root FROM tasks WHERE sid=? AND tid=?", (sid,tid)).fetchall()
    target = next(r["id"] for r in rows if r["root"] == canonical(dst))
    for row in rows:
        finish(db, row["id"], "stop")
    for name in names:
        def normalized(path):
            return path.read_bytes().replace(b"\r\n",b"\n")
        if normalized(Path(src)/name)!=normalized(Path(dst)/name):
            db.execute("UPDATE tasks SET state='interrupted',note=? WHERE id=?",
                       ("集成后内容与源文件不一致，需核对 "+name,target))
            db.commit()
            raise Refused(f"补丁已应用，但 {name} 内容核对未通过。保留两端现场。")
    db.execute("UPDATE tasks SET note=? WHERE id=?", (f"WT-{ident} 集成", target))
    db.execute("UPDATE tasks SET state='integrated',note=note||? WHERE root=? AND state IN ('pending','expired','interrupted')",
               (f" → #{target}",canonical(src)))
    db.execute("UPDATE trees SET state='integrated',manifest=?,target_task=? WHERE id=?",
               (json.dumps(before),target,ident))
    print(f"已应用到 {dst}，待验收 #{target}。未暂存、未提交。")

def recycle(db, home, ident, confirm):
    t = get_tree(db, home, ident)
    src = Path(t["folder"])
    if db.execute("SELECT 1 FROM tasks WHERE root=? AND state='active'", (canonical(src),)).fetchone():
        raise Refused("仍有活跃任务。")
    if Path.cwd().resolve().is_relative_to(src.resolve()):
        raise Refused("请先离开待回收的目录。")
    if git(src,"ls-files","--others","--ignored","--exclude-standard","-z"):
        raise Refused("含被忽略的文件，请先核实并移出。")
    if git(src,"diff","--cached","--name-only","-z") or any(
            item and not item.startswith(b"H ") for item in git(src,"ls-files","-v","-z").split(b"\0")):
        raise Refused("隔离目录有暂存内容或特殊索引标记，保留现场。")
    manifest = json.loads(t["manifest"] or "{}")
    if snapshot(src,changes(src,t["base"])) != manifest:
        raise Refused("存在未集成的内容，请保留现场。")
    if t["target_task"] is not None:
        from coord import task, out_of_date
        if task(db,t["target_task"])["state"] != "accepted" or out_of_date(db,t["target_task"]):
            raise Refused("集成结果尚未验收或已变化。")
    def stop_walk(error):
        raise error
    for root, dirs, files in os.walk(src, onerror=stop_walk):
        if any((Path(root)/n).is_symlink() or (Path(root)/n).is_junction() for n in dirs+files):
            raise Refused("含链接或连接点，保留现场。")
    print("回收目录",src.resolve())
    if not confirm:
        print("核对路径后加 --confirm 放入回收站。")
        return
    if os.name != "nt":
        raise Refused("仅支持 Windows 回收站。")
    script = Path(__file__).with_name("recycle.ps1")
    shell = Path(os.environ["SystemRoot"])/"System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run([str(shell),"-NoProfile","-NonInteractive","-File",str(script),str(src.resolve())],
                   check=True)
    db.execute("UPDATE trees SET state='recycled' WHERE id=?", (ident,))
    print("工作目录已进回收站。保留 Git 元数据供恢复，不对其他工作树执行 prune。")
