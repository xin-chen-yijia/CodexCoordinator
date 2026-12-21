"""Codex Coordinator 1.0 — local Git checkout coordination for Codex."""
import argparse
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import coord
import hooks

def parser():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--version", action="version", version="1.0.0")
    root.add_argument("--state",type=Path,default=BASE/".local",help="独立数据目录（测试用）")
    cmds = root.add_subparsers(dest="action",required=True)
    for name, help_text in [("install","注册到用户 hooks.json"),("uninstall","移除本工具的注册项"),
                             ("doctor","配置、数据库与最近 Hook 事件"),("hook","由 Codex 调用"),
                             ("isolate","在当前仓库的 HEAD 创建独立工作树")]:
        cmds.add_parser(name,help=help_text)
    status = cmds.add_parser("status",help="查看所有项目的活跃和待处理任务")
    status.add_argument("id",type=int,nargs="?")
    status.add_argument("--all",action="store_true",help="含已结束的历史记录")
    reserve = cmds.add_parser("reserve",help="当前会话为脚本写入预先预约")
    reserve.add_argument("paths",nargs="+",type=Path)
    for name, text in [("note","填写任务说明或待验收项"),("accept","凭证据标记通过"),
                       ("supersede","记录旧任务被取代的原因"),("release","异常中断后释放预约"),
                       ("integrate","预检或集成工作树"),("recycle","核对或回收工作树")]:
        sub = cmds.add_parser(name,help=text)
        sub.add_argument("id",type=int)
        if name in ("note","accept","supersede"):
            sub.add_argument("text")
        else:
            sub.add_argument("--apply" if name=="integrate" else "--confirm",action="store_true")
    return root

def main():
    args = parser().parse_args()
    action, home = args.action, args.state.resolve()
    if action=="hook":
        hooks.run(home)
        return
    if action in ("install","uninstall"):
        hooks.configure(hooks.config(),action)
        return
    if action in ("status","doctor") and (home/"coord.sqlite").is_file():
        db = sqlite3.connect((home/"coord.sqlite").as_uri()+"?mode=ro",uri=True,timeout=2)
        db.row_factory = sqlite3.Row
    else:
        db = coord.connect(home)
    with db:
        if action=="doctor":
            hooks.configure(hooks.config(),action)
            print("SQLite",home,db.execute("PRAGMA quick_check").fetchone()[0])
            for event, at in db.execute("SELECT * FROM events ORDER BY at"):
                print(event, time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(at)))
        elif action=="status":
            coord.show(db,args.id,args.all)
        elif action=="reserve":
            sid = os.environ.get("CODEX_THREAD_ID","")
            turn = db.execute("SELECT tid FROM turns WHERE sid=?",(sid,)).fetchone()
            if not turn or not turn[0]:
                raise coord.Refused("没有当前轮次。请确认 UserPromptSubmit 已启用，且在 Codex 会话内执行。")
            if any(p.is_dir() or not coord.repo(p.resolve().parent) for p in args.paths):
                raise coord.Refused("请列出 Git 工作区内的文件路径。")
            try:
                ids = coord.reserve(db,sid,turn[0],args.paths)
            except coord.Refused:
                db.commit()  # Persist a stale-content warning, never a partial batch.
                raise
            print("当前轮次已预约",ids)
        elif action in ("isolate","integrate","recycle"):
            import trees
            if action=="isolate":
                db.commit()  # A large checkout must not serialize other projects' writes.
                trees.create(db,home,Path.cwd())
            elif action=="integrate":
                coord.expire(db)
                trees.integrate(db,home,args.id,args.apply)
            else:
                coord.expire(db)
                trees.recycle(db,home,args.id,args.confirm)
        else:
            row = coord.task(db,args.id)
            if action=="accept":
                coord.accept(db,args.id,args.text)
            elif action=="note":
                db.execute("UPDATE tasks SET note=? WHERE id=?",(args.text,args.id))
            elif action=="supersede":
                if row["state"]=="active" or not args.text.strip():
                    raise coord.Refused("请先让当前轮次结束，并填写取代原因。")
                db.execute("UPDATE tasks SET state='superseded',note=note||? WHERE id=?",
                           ("；取代原因 "+args.text,args.id))
            elif action=="release":
                if row["state"]!="active" or not args.confirm:
                    raise coord.Refused("仅在确认原会话已停止后对活跃任务使用 release 编号 --confirm。")
                coord.finish(db,args.id,"interrupted")
            coord.show(db,args.id)

if __name__=="__main__":
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    try:
        main()
    except (coord.Refused,sqlite3.Error,OSError,ValueError,subprocess.CalledProcessError) as exc:
        print("未完成：",exc,file=sys.stderr)
        sys.exit(1)
