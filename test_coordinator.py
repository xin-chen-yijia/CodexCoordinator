"""Integration tests use disposable, isolated Git repositories and a private state directory."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
import unittest
import uuid
import time
import contextlib
import io

import coord
import hooks
import trees

BASE = Path(__file__).resolve().parent
RUN = BASE / ".test-runs" / uuid.uuid4().hex[:12]

def repo(root):
    root.mkdir(parents=True)
    def git(*args):
        return trees.git(root, "-c","user.email=fixture@example.invalid","-c","user.name=fixture",
                         "-c","commit.gpgSign=false","-c","core.hooksPath=NUL",*args)
    git("init","-q")
    git("config","core.autocrlf","false")
    for file in ("x.cs","z.cs","物品 A.cs","Arena.unity"):
        (root/file).write_bytes(b"base\n")
    git("add","--",".")
    git("commit","-qm","fixture")
    return root

class Cases(unittest.TestCase):
    def setUp(self):
        self.home=RUN/self._testMethodName
        self.root=repo(self.home/"demo")
        self.db=coord.connect(self.home)
        self.addCleanup(self.db.close)
        self.db.commit()
        self.x=self.root/"x.cs"

    def call(self,event,sid="a",name="x.cs",tid="t",content=None):
        payload=dict(hook_event_name=event,session_id=sid,turn_id=tid,cwd=str(self.root),
                     tool_name="apply_patch",tool_input=dict(command=content or
                     f"*** Begin Patch\n*** Update File: {name}\n@@\n-base\n+after\n*** End Patch"))
        run=subprocess.run([sys.executable,"-B","-I","-S",str(BASE/"cc.py"),"--state",str(self.home),"hook"],
                           input=json.dumps(payload).encode(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True)
        obj=json.loads(run.stdout)
        self.assertNotIn("systemMessage",obj)
        return obj.get("hookSpecificOutput",{}).get("permissionDecision","ok")

    def test_race(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            flags=list(pool.map(lambda s:self.call("PreToolUse",s),("a","b")))
        self.assertCountEqual(flags,["ok","deny"])
        loser="ab"[flags.index("deny")]
        self.assertEqual(self.call("PreToolUse",loser,content="*** Add File: new\n*** Update File: x.cs"),"deny")
        self.assertEqual(self.call("PreToolUse","c","new"),"ok")
        self.assertEqual(self.call("PreToolUse","d","x.cs.meta"),"deny")
        if os.name=="nt":
            self.assertEqual(self.call("PreToolUse","e","X.CS"),"deny")

    def test_other_project_and_move(self):
        paths=coord.patch_paths("*** Update File: x.cs\n*** Move to: 物品 A.cs",self.root)
        coord.reserve(self.db,"a","1",paths)
        with self.assertRaises(coord.Refused):
            coord.reserve(self.db,"b","1",[self.root/"物品 A.cs"])
        self.assertTrue(coord.reserve(self.db,"b","1",[repo(self.home/"another")/"x.cs"]))

    def test_lifecycle(self):
        self.call("UserPromptSubmit","b")
        self.call("UserPromptSubmit")
        self.assertEqual(self.call("PreToolUse"),"ok")
        self.x.write_bytes(b"v1")
        self.call("PostToolUse")
        self.x.write_bytes(b"external")
        self.assertEqual(self.call("PreToolUse"),"deny")
        self.assertEqual(self.call("PreToolUse"),"ok")
        self.x.write_bytes(b"v2")
        self.call("PostToolUse")
        self.call("Stop")
        self.assertEqual(coord.task(self.db,1)["state"],"pending")
        self.assertEqual(self.call("PreToolUse","b"),"deny")
        self.assertEqual(self.call("PreToolUse","b"),"ok")
        self.call("Interrupt","b")
        self.assertEqual(coord.task(self.db,2)["state"],"unchanged")
        coord.accept(self.db,1,"reviewed v2")
        self.x.write_bytes(b"v3")
        self.assertTrue(coord.out_of_date(self.db,1))

    def test_directory_after_reservation(self):
        folder = self.root / "gm-build"
        self.call("PreToolUse", name=folder.name)
        self.call("PreToolUse")
        folder.mkdir()
        self.x.write_bytes(b"changed")
        self.call("Stop")
        self.assertEqual(coord.task(self.db, 1)["state"], "pending")
        self.assertEqual({e["digest"] for e in coord.changed_files(self.db, 1)},
                         {coord.DIRECTORY, coord.digest(self.x)})
        self.assertFalse(coord.out_of_date(self.db, 1))
        self.assertFalse(self.db.execute("SELECT 1 FROM leases WHERE task=1").fetchone())

    def test_directory_expiry_does_not_block_other_projects(self):
        folder = self.root / "gm-build"
        coord.reserve(self.db, "a", "1", [folder])
        folder.mkdir()
        self.db.execute("UPDATE leases SET until=0")
        other = repo(self.home / "other")
        self.assertTrue(coord.reserve(self.db, "b", "2", [other / "x.cs"]))
        self.assertEqual(coord.task(self.db, 1)["state"], "expired")
        self.assertFalse(self.db.execute("SELECT 1 FROM leases WHERE task=1").fetchone())

    def test_file_permission_error_propagates(self):
        from unittest.mock import patch
        with patch("builtins.open", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                coord.digest(self.x)

    def test_expiry(self):
        coord.reserve(self.db,"a","1",[self.x])
        self.x.write_bytes(b"v1")
        self.db.execute("UPDATE leases SET until=0")
        coord.reserve(self.db,"b","2",[self.x])
        self.assertEqual(coord.task(self.db,1)["state"],"expired")
        coord.end_turn(self.db,"a","1","stop")
        with self.assertRaises(coord.Refused):
            coord.reserve(self.db,"a","3",[self.x])
        self.x.write_bytes(b"v2")
        with self.assertRaises(coord.Refused):
            coord.accept(self.db,1,"old")

    def test_same_session_late_stop(self):
        self.call("UserPromptSubmit")
        self.call("PreToolUse")
        self.x.write_bytes(b"v1")
        self.call("Interrupt")
        self.call("UserPromptSubmit",tid="2")
        self.call("PreToolUse",tid="2")
        self.call("Stop")
        self.assertEqual(self.call("PreToolUse","b"),"deny")
        self.assertEqual(coord.task(self.db,1)["state"],"interrupted")

    def test_shell(self):
        self.call("UserPromptSubmit")
        run=subprocess.run([sys.executable,"-B",str(BASE/"cc.py"),"--state",str(self.home),"reserve","x.cs"],
                           cwd=self.root,env={**os.environ,"CODEX_THREAD_ID":"a"},capture_output=True)
        self.assertEqual(run.returncode,0,run.stderr)
        self.assertEqual(self.call("PreToolUse","b"),"deny")
        self.x.write_bytes(b"by script")
        self.call("Stop")
        self.assertEqual(coord.task(self.db,1)["state"],"pending")

    def test_install_preserves_config(self):
        path=self.home/"hooks.json"
        old={"hooks":{"Stop":[{"hooks":[{"type":"command","command":"other"}]}]},"description":"保留"}
        path.write_text(json.dumps(old),encoding="utf8")
        hooks.configure(path,"install")
        once=path.read_bytes()
        hooks.configure(path,"install")
        self.assertEqual(path.read_bytes(),once)
        hooks.configure(path,"uninstall")
        self.assertEqual(json.loads(path.read_bytes()),old)

    def worktree(self):
        self.tree=trees.create(self.db,self.home,self.root)
        return Path(trees.get_tree(self.db,self.home,self.tree)["folder"])

    def test_integrate(self):
        src=self.worktree()
        self.assertEqual((src/"x.cs").read_bytes(),b"base\n")
        (src/"x.cs").write_bytes(b"updated\n")
        (src/"物品 A.cs").write_bytes(b"updated two\n")
        (src/"新 B.cs").write_bytes(b"new\n")
        (self.root/"z.cs").write_bytes(b"my independent work\n")
        trees.git(self.root,"add","z.cs")
        index=trees.git(self.root,"diff","--cached")
        trees.integrate(self.db,self.home,self.tree,False)
        self.assertEqual(self.x.read_bytes(),b"base\n")
        trees.integrate(self.db,self.home,self.tree,True)
        self.assertEqual((self.root/"新 B.cs").read_bytes(),b"new\n")
        self.assertEqual(self.x.read_bytes(),b"updated\n")
        self.assertEqual(trees.git(self.root,"diff","--cached"),index)
        with self.assertRaises(coord.Refused):
            trees.recycle(self.db,self.home,self.tree,False)
        row=trees.get_tree(self.db,self.home,self.tree)
        coord.accept(self.db,row["target_task"],"test")
        trees.recycle(self.db,self.home,self.tree,False)
        (src/"untracked").write_text("later")
        with self.assertRaises(coord.Refused):
            trees.recycle(self.db,self.home,self.tree,False)

    def test_integration_conflict(self):
        src=self.worktree()
        (src/"x.cs").write_bytes(b"worktree\n")
        coord.reserve(self.db,"a","t",[self.x])
        with self.assertRaisesRegex(coord.Refused,"预约"):
            trees.integrate(self.db,self.home,self.tree,True)
        coord.end_turn(self.db,"a","t","stop")
        self.x.write_bytes(b"user\n")
        with self.assertRaisesRegex(coord.Refused,"本地修改"):
            trees.integrate(self.db,self.home,self.tree,True)
        self.assertEqual(self.x.read_bytes(),b"user\n")

    def test_unsafe(self):
        src=self.worktree()
        (src/"Arena.unity").write_bytes(b"scene\n")
        with self.assertRaisesRegex(coord.Refused,"资产"):
            trees.integrate(self.db,self.home,self.tree,True)
        with self.assertRaises(coord.Refused):
            trees.recycle(self.db,self.home,self.tree,False)
        with self.assertRaises(coord.Refused):
            trees.safe(src,"../outside")

    def test_original_conversation_integrates(self):
        src=self.worktree()
        self.db.execute("INSERT INTO turns VALUES(?,?,?)",("caller","turn",time.time()))
        coord.reserve(self.db,"caller","turn",[src/"x.cs"])
        (src/"x.cs").write_bytes(b"same turn\n")
        with self.assertRaisesRegex(coord.Refused,"其他任务"):
            trees.integrate(self.db,self.home,self.tree,True,caller="other")
        self.db.rollback()
        trees.integrate(self.db,self.home,self.tree,True,caller="caller")
        row=trees.get_tree(self.db,self.home,self.tree)
        self.assertEqual(self.x.read_bytes(),b"same turn\n")
        self.assertEqual(coord.task(self.db,1)["state"],"integrated")
        coord.accept(self.db,row["target_task"],"test")
        self.x.write_bytes(b"edited later\n")
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            coord.show(self.db)
        self.assertIn("outdated",out.getvalue())

    def test_ignored_file_blocks_recycle(self):
        src=self.worktree()
        (src/".gitignore").write_bytes(b"*.local\n")
        (src/"secret.local").write_bytes(b"ignore\n")
        with self.assertRaisesRegex(coord.Refused,"忽略"):
            trees.recycle(self.db,self.home,self.tree,False)

    def test_invalid_patch_is_denied(self):
        self.assertEqual(self.call("PreToolUse",content="bad patch"),"deny")
        self.assertEqual(self.call("PreToolUse",content="*** Delete File: x.cs"),"deny")

    def test_context_once(self):
        p=dict(cwd=str(self.root),session_id="A",turn_id="1",hook_event_name="UserPromptSubmit")
        self.assertIn("hookSpecificOutput",hooks.handle(self.db,p))
        hooks.handle(self.db,{**p,"hook_event_name":"Stop"})
        self.assertFalse(hooks.handle(self.db,{**p,"turn_id":"2"}))
        # The fixture's parent is itself inside the Coordinator checkout.
        from unittest.mock import patch
        with patch.object(coord, "repo", return_value=None):
            self.assertFalse(hooks.handle(self.db,{**p,"session_id":"B","cwd":str(self.home)}))

    def test_baseline_changed(self):
        src=self.worktree()
        (src/"x.cs").write_bytes(b"changed\n")
        trees.git(self.root,"switch","-c","different")
        with self.assertRaisesRegex(coord.Refused,"基线"):
            trees.integrate(self.db,self.home,self.tree,True)
        self.assertEqual(self.x.read_bytes(),b"base\n")

    def test_new_target_never_overwrites(self):
        src=self.worktree()
        (src/"new").write_bytes(b"new\n")
        (self.root/"new").write_bytes(b"manual\n")
        with self.assertRaisesRegex(coord.Refused,"已存在"):
            trees.integrate(self.db,self.home,self.tree,True)
        self.assertEqual((self.root/"new").read_bytes(),b"manual\n")

if __name__=="__main__":
    print("Fixtures:",RUN)
    unittest.main(verbosity=2)
