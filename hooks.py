"""Codex hook wire protocol and opt-in user configuration."""
from pathlib import Path
import json
import os
import shutil
import sys
import time
import coord

TOOL = Path(__file__).resolve().with_name("cc.py")
EVENTS = ("UserPromptSubmit","PreToolUse","PostToolUse","Stop","Interrupt")
MARKER = "Codex Coordinator 1.0"

def executable():
    path = sys.executable
    if os.name == "nt" and " " in path:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(path, buf, len(buf))
        if 0 < length < len(buf):
            path = buf.value
    return path

def command():
    path = executable()
    if any(ch in path for ch in ' &$%|;\x60"()') or any(ch in str(TOOL) for ch in '$%"\x60'):
        raise coord.Refused("请使用路径简单的 Python 和工具安装目录。")
    return f'{path} -I -B -S "{TOOL}" hook'

def config():
    return Path(os.environ.get("CODEX_HOME", Path.home()/".codex"))/"hooks.json"

def entry(event):
    group = {"hooks":[{"type":"command","command":command(),"timeout":3 if event=="Interrupt" else 8,
                       "statusMessage":MARKER}]}
    if event in ("PreToolUse","PostToolUse"):
        group["matcher"] = "^apply_patch$"
    return group

def configure(path, action):
    original = path.read_bytes() if path.exists() else None
    content = json.loads(original.decode("utf-8-sig")) if original is not None else {}
    hooks = content.setdefault("hooks",{})
    count = 0
    for event in EVENTS:
        groups = hooks.get(event,[])
        if not isinstance(groups, list):
            raise coord.Refused(f"{event} 格式不符合预期，未写入。")
        if entry(event) in groups:
            count += 1
        if action == "doctor":
            continue
        # Only touch the precise single-handler groups owned by this tool.
        remaining = [g for g in groups if g != entry(event)]
        if action == "install":
            if any(h.get("statusMessage")==MARKER for g in remaining for h in g.get("hooks",[])):
                raise coord.Refused("发现其他位置的 Coordinator，先用原工具卸载。")
            remaining.append(entry(event))
        if remaining:
            hooks[event] = remaining
        else:
            hooks.pop(event,None)
    print(path)
    if action == "doctor":
        print(f"配置 {count}/{len(EVENTS)}。配置存在不代表已信任。")
        return
    if (action=="uninstall" and count==0) or (action=="install" and count==len(EVENTS)):
        print("无需更改。")
        return
    path.parent.mkdir(exist_ok=True, parents=True)
    if original is not None:
        backup = path.with_name(f"hooks.{time.time_ns()}.bak")
        shutil.copy2(path,backup)
        print("备份",backup)
    temp = path.with_name(f"hooks.{time.time_ns()}.tmp")
    with temp.open("x",encoding="utf8") as f:
        json.dump(content,f,ensure_ascii=False,indent=2)
        f.write("\n")
    if (path.read_bytes() if path.exists() else None) != original:
        raise coord.Refused("配置在写入前发生变化，保留现场。")
    os.replace(temp,path)
    print("已注册，请用 Codex /hooks 审核并信任，再开新会话。" if action=="install"
          else "已撤销注册，保留本机数据。")

def deny(reason):
    return {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny",
                                  "permissionDecisionReason":str(reason)}}

def handle(db, p):
    event, sid, tid = p["hook_event_name"], p["session_id"], p["turn_id"]
    cwd = Path(p["cwd"])
    if not sid or not tid or not cwd.is_absolute():
        raise coord.Refused("缺少可靠的会话、轮次或工作目录。")
    now = time.time()
    db.execute("INSERT OR REPLACE INTO events VALUES(?,?)",(event,now))
    if event == "UserPromptSubmit":
        if not coord.repo(cwd):
            return {}
        first = db.execute("INSERT OR IGNORE INTO turns VALUES(?,?,?)",(sid,tid,now)).rowcount
        db.execute("UPDATE turns SET tid=?,started=? WHERE sid=? AND tid!=?",(tid,now,sid,tid))
        if first:
            ctx = (f'本机协调器 python -I -B -S "{TOOL}"。改文件优先 apply_patch，冲突先做独立部分再重读，'
                   '不绕过预约。脚本写文件前用 reserve 路径…，长期重叠可 isolate，'
                   '用 status 查待验收。按需用 note 编号 "目标和未测项"。遵守原项目规则。')
            return {"hookSpecificOutput":{"hookEventName":event,"additionalContext":ctx}}
    elif event in ("Stop","Interrupt"):
        coord.end_turn(db,sid,tid,"stop" if event=="Stop" else "interrupted")
    elif p.get("tool_name") == "apply_patch":
        if event == "PreToolUse":
            if any(line.startswith("*** Delete File:") for line in p["tool_input"]["command"].splitlines()):
                return deny("删除文件请先通过 reserve 预约，再使用 Windows 回收站操作。")
            paths = coord.patch_paths(p["tool_input"]["command"],cwd)
            try:
                coord.reserve(db,sid,tid,paths)
            except coord.Refused as exc:
                return deny(exc)
        elif event == "PostToolUse":
            # Only acknowledge this patch. Other files may have been edited externally.
            paths = {coord.canonical(path) for path in coord.patch_paths(p["tool_input"]["command"],cwd)}
            for row in db.execute("SELECT id FROM tasks WHERE sid=? AND tid=? AND state='active'",(sid,tid)):
                coord.refresh(db,row[0],paths)
    return {}

def run(home):
    event = "PreToolUse"
    try:
        data = json.loads(sys.stdin.buffer.read())
        event = data["hook_event_name"]
        if event=="UserPromptSubmit" and not coord.repo(data["cwd"]):
            print("{}")
            return
        if event in ("PreToolUse","PostToolUse") and data.get("tool_name")=="apply_patch":
            paths = coord.patch_paths(data["tool_input"]["command"],data["cwd"])
            if not any(coord.repo(p.resolve().parent) for p in paths):
                print("{}")
                return
        db = coord.connect(home)
        with db:
            result = handle(db, data)
    except Exception as e:
        msg = f"Coordinator {event} 异常，检查 cc.py doctor。{e}"
        result = deny(msg) if event=="PreToolUse" else {"systemMessage":msg}
    print(json.dumps(result,ensure_ascii=True))
