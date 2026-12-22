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

    def sql(self,root,query,*args):
        with closing(sqlite3.connect(root/"state_5.sqlite")) as db:
            result=db.execute(query,args).fetchall()
            db.commit()
            return result

    def merge_project(self,pid,path):
        self.sql(self.src,"update threads set project_id='proj'")
        self.sql(self.dst,"insert into projects values(?,'Local')",pid)
        self.sql(self.dst,"insert into project_roots values(?,0,?)",pid,str(path))
        self.sql(self.dst,"update threads set project_id=?",pid)
        meta=transfer.export(self.src,self.package)
        for _ in range(2):
            transfer.install(self.package,self.dst,{},meta,lambda:None,selected={"fresh"})
        return dict(self.sql(self.dst,"select id,project_id from threads"))

    def test_same_roots_different_ids(self):
        links=self.merge_project("local",str(self.home).upper())
        self.assertEqual(links,{"fresh":"local","stale":"local"})
        self.assertEqual(self.sql(self.dst,"select * from projects"),[("local","User title")])

    def test_same_id_different_roots(self):
        links=self.merge_project("proj",self.dst)
        self.assertEqual(links["stale"],"proj")
        self.assertNotEqual(links["fresh"],"proj")
        self.assertEqual(dict(self.sql(self.dst,"select * from projects")),
                         {"proj":"Local",links["fresh"]:"User title"})
        self.assertEqual(sorted(self.sql(self.dst,"select project_id,path from project_roots")),
                         sorted([("proj",str(self.dst)),(links["fresh"],str(self.home))]))

    def test_repair_without_global_settings(self):
        meta=transfer.export(self.src,self.package)
        save=transfer.install(self.package,self.dst,{},meta,lambda:None,projects_only=True,selected=set())
        self.assertEqual(self.sql(self.dst,"select distinct project_id from threads"),[("proj",)])
        self.assertFalse((self.dst/snapshot.SETTINGS).exists())
        transfer.restore(save/"complete.json",lambda:None)
        self.assertEqual(self.sql(self.dst,"select distinct project_id from threads"),[(None,)])

    def test_filtered_projects(self):
        self.sql(self.src,"insert into projects values('other','Old')")
        self.sql(self.src,"insert into project_roots values('other',0,?)",str(self.src))
        self.sql(self.src,"update threads set project_id='other',cwd=? where id='stale'",str(self.src))
        for days,pid in ((5,"proj"),(-5,"other")):
            package=self.home/f"{days}.ctx"
            meta=transfer.export(self.src,package,days=days)
            summary=snapshot.scan(self.src,days=days)
            self.assertEqual(summary["projects"],1)
            self.assertEqual(summary["roots"],meta["roots"])
            self.assertEqual([p["id"] for p in meta["projects_data"]],[pid])
            self.assertEqual(meta["projects"],1)
            target=self.home/f"out{days}"
            transfer.install(package,target,{},meta,lambda:None)
            self.assertEqual(self.sql(target,"select id from projects"),[(pid,)])
            self.assertEqual(self.sql(target,"select project_id from project_roots"),[(pid,)])

    def test_partial_root_match_is_separate(self):
        self.sql(self.src,"insert into project_roots values('proj',1,?)",str(self.src))
        links=self.merge_project("proj",self.home)
        self.assertNotEqual(links["fresh"],links["stale"])
        self.assertEqual(self.sql(self.dst,"select count(*) from project_roots"),[(3,)])

    def test_filtered_030_package(self):
        self.sql(self.src,"insert into projects values('other','Old')")
        self.sql(self.src,"insert into project_roots values('other',0,?)",str(self.src))
        with patch.object(operation,"VERSION","0.3.0"),patch.object(projects,"restrict_period",
                side_effect=lambda state,settings,records,included:records):
            meta=transfer.export(self.src,self.package,days=5)
        self.assertEqual(len(meta["projects_data"]),2)
        for repair in (False,True):
            target=self.dst if repair else self.home/"empty"
            transfer.install(self.package,target,{},meta,lambda:None,projects_only=repair)
            self.assertEqual(self.sql(target,"select id from projects"),[("proj",)])

    def test_filter_global_settings(self):
        self.sql(self.src,"insert into projects values('other','Old')")
        self.sql(self.src,"insert into project_roots values('other',0,?)",str(self.src))
        self.sql(self.src,"update threads set project_id='other',cwd=? where id='stale'",str(self.src))
        with closing(sqlite3.connect(self.src/snapshot.SETTINGS)) as db:
            db.execute("create table settings(scope text,key text,value text,primary key(scope,key))")
            values={"local-projects":{"a":{"rootPaths":[str(self.home)]},"b":{"rootPaths":[str(self.src)]}},
                    "project-order":["a","b"],"thread-project-assignments":{"stale":{"projectId":"b"}}}
            for k,v in values.items():
                db.execute("insert into settings values('global',?,?)",(k,json.dumps(v)))
            db.commit()
        meta=transfer.export(self.src,self.package,settings=True,days=5)
        dest=self.home/"new"
        transfer.install(self.package,dest,{},meta,lambda:None)
        with snapshot.read_db(dest/snapshot.SETTINGS) as db:
            self.assertEqual(projects.setting(db,"project-order",[]),["a"])
            self.assertEqual(set(projects.setting(db,"local-projects",{})),{"a"})
            self.assertNotIn("stale",projects.setting(db,"thread-project-assignments",{}))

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
