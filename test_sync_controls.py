import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import codex_app
import devices
import network
import operation
import projects
import snapshot
import transfer


class Controls(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        self.src=self.home/"source"
        self.dst=self.home/"target"
        self.package=self.home/"pkg.ctx"
        for root in (self.src,self.dst):
            (root/"sessions").mkdir(parents=True)
            with closing(sqlite3.connect(root/"state_5.sqlite")) as db:
                db.executescript("""
                    create table projects(id text primary key,name text);
                    create table project_roots(project_id text,position integer,path text);
                    create table threads(id text primary key,cwd text,project_id text,updated_at_ms integer,archived int);
                """)
                if root==self.src:
                    db.execute("insert into projects values('proj','User title')")
                    db.execute("insert into project_roots values('proj',0,?)",(str(self.home),))
                for key,days in (("fresh",1),("stale",10)):
                    db.execute("insert into threads values(?,?,null,?,0)",(key,str(self.home),int((time.time()-86400*days)*1000)))
                    (root/f"sessions/{key}.jsonl").write_text(json.dumps(dict(type="message",body=root.name)))
                db.commit()

    def test_activity(self):
        for days,key in ((5,"fresh"),(-5,"stale")):
            pkg=self.home/f"{days}.ctx"
            meta=transfer.export(self.src,pkg,days=days)
            self.assertEqual(list(meta["versions"]),[key])
            self.assertEqual(meta["projects_data"][0]["threads"],[key])
            self.assertEqual([n for n in meta["files"] if n.startswith("sessions/")],[f"sessions/{key}.jsonl"])

    def test_project_only(self):
        with closing(sqlite3.connect(self.dst/snapshot.SETTINGS)) as db:
            db.executescript("create table settings(scope text,key text,value text,primary key(scope,key));"
                             "insert into settings values('global','unrelated','true');")
        meta=transfer.export(self.src,self.package)
        before=snapshot.digest(self.dst/"sessions/fresh.jsonl")
        save=transfer.install(self.package,self.dst,{},meta,lambda:None,projects_only=True,selected=set())
        self.assertEqual(snapshot.digest(self.dst/"sessions/fresh.jsonl"),before)
        with snapshot.read_db(self.dst/snapshot.SETTINGS) as db:
            self.assertTrue(projects.setting(db,"unrelated",False))
            self.assertEqual(next(iter(projects.setting(db,"local-projects",{}).values()))["name"],"User title")
            self.assertIn("fresh",projects.setting(db,"thread-project-assignments",{}))
        transfer.restore(save/"complete.json",lambda:None)
        self.assertEqual(snapshot.scan(self.dst)["projects"],0)

    def test_cancel_during_install(self):
        meta=transfer.export(self.src,self.package)
        stop=threading.Event()
        before={n:snapshot.digest(self.dst/n) for n in snapshot.inventory(self.dst)}
        original=Path.replace
        def replace(path,dest):
            out=original(path,dest)
            if dest.parent==self.dst:
                stop.set()
            return out
        with patch.object(Path,"replace",replace),operation.scope(stop),self.assertRaises(operation.Cancelled):
            transfer.install(self.package,self.dst,{},meta,lambda:None)
        with snapshot.read_db(self.dst/"state_5.sqlite") as db:
            self.assertEqual(db.execute("select count(*) from projects").fetchone()[0],0)
        self.assertEqual(before["sessions/fresh.jsonl"],snapshot.digest(self.dst/"sessions/fresh.jsonl"))
        self.assertFalse(list(self.home.glob("CodexTransfer-Backups/*/restore.json")))

    def test_force_requires_second_confirmation(self):
        for yes in (True,False):
            desktop=Mock(path=Path("Codex.exe"))
            proc=Mock()
            desktop.owned.return_value=[proc]
            guard=Mock(side_effect=[RuntimeError(),RuntimeError(),None])
            confirm=Mock(return_value=yes)
            with patch.object(codex_app,"desktop",return_value=desktop):
                try:
                    codex_app.Session().prepare(guard,lambda _:True,threading.Event(),0,confirm)
                except operation.Cancelled:
                    self.assertFalse(yes)
            confirm.assert_called_once_with(1)
            self.assertEqual(proc.terminate.call_count,int(yes))

    def test_version_gate(self):
        import main
        win=Mock()
        def decline(args):
            args[1].append(False)
            args[0].set()
        win.bus.question.emit.side_effect=decline
        main.Window.check_version(win,operation.VERSION)
        win.bus.question.emit.assert_not_called()
        for version in (None,"0.2.3","0.4.0"):
            with self.assertRaises(operation.Cancelled):
                main.Window.check_version(win,version)
        def accept(args):
            args[1].append(True)
            args[0].set()
        win.bus.question.emit.side_effect=accept
        main.Window.check_version(win,"0.2.3")

    def test_network_status_and_remote_cancel(self):
        left,right=devices.credentials(),devices.credentials()
        left["peer"]=dict(cert=right["cert"])
        right["peer"]=dict(cert=left["cert"])
        with socket.socket() as test:
            test.bind(("127.0.0.1",0))
            port=test.getsockname()[1]
        event=threading.Event
        ready,stop,done,client_stop,ack=event(),event(),event(),event(),event()
        cancel=[]
        progress=[]
        def prepare(path):
            operation.check("Preparing")
            path.write_bytes(b"file")
        def status(text):
            if "Review" in text:
                ack.set()
        worker=threading.Thread(target=network.serve,args=(self.home/"out",lambda _:ready.set(),None,
            stop,lambda *_:None,port),kwargs=dict(trusted=devices.context(left,True),prepare=prepare,
            begin=lambda token,hello:cancel.append(token),status=status),daemon=True)
        worker.start()
        try:
            self.assertTrue(ready.wait(5))
            network.download("127.0.0.1","",self.package,None,client_stop,event(),lambda *_:None,port,
                trusted=devices.context(right,False),finished=done,stage=lambda:"Review",status=progress.append)
            self.assertTrue(any("Preparing" in text for text in progress))
            self.assertTrue(ack.wait(4))
            cancel[0].set()
            self.assertTrue(client_stop.wait(4))
        finally:
            done.set()
            stop.set()
            worker.join(3)
