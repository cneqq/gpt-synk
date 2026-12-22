import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import attachments
import transfer
from snapshot import digest, read_db


class AttachmentConflicts(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home=Path(tmp.name)
        self.src=home/"sender"
        self.dst=home/"receiver"
        self.rel="attachments/shared/заметки.txt"
        self.state="state_5.sqlite"
        self.msg="Оставь как есть: "+self.rel
        for root,body in ((self.src,"incoming"),(self.dst,"local")):
            (root/self.rel).parent.mkdir(parents=True)
            (root/self.rel).write_text(body)
            (root/"sessions").mkdir()
            (root/"attachments/same.txt").write_text("identical")
            with closing(sqlite3.connect(root/self.state)) as db:
                db.executescript("""
                    create table threads(id text primary key, archived int, title text);
                    create table thread_attachments(thread_id text, payload text);
                """)
                for key in ["active","skipped"]:
                    db.execute("insert into threads values(?,0,?)",(key,body))
                    payload=json.dumps(dict(path=str(root/self.rel),text=self.msg))
                    db.execute("insert into thread_attachments values(?,?)",(key,payload))
                    row=dict(type="event_msg",payload=dict(attachments=[self.rel],text=self.msg))
                    (root/f"sessions/{key}.jsonl").write_text(json.dumps(row)+"\n")
                db.commit()
        (self.src/"attachments/new.txt").write_text("added")
        self.package=home/"snapshot.ctx"
        self.meta=transfer.export(self.src,self.package)

    def install(self,**kwargs):
        return transfer.install(self.package,self.dst,{},self.meta,lambda:None,**kwargs)

    def test_selective_merge_and_retry(self):
        copies={}
        save=self.install(selected={"active"},copies=copies)
        copy=copies[self.rel]
        self.assertEqual((self.dst/self.rel).read_text(),"local")
        self.assertEqual((self.dst/copy).read_text(),"incoming")
        self.assertEqual((self.dst/"attachments/new.txt").read_text(),"added")
        self.assertNotIn("attachments/same.txt",json.loads((save/"complete.json").read_bytes())["files"])
        repeated={}
        self.install(selected={"active"},copies=repeated)
        self.assertFalse(repeated)
        self.assertEqual(len(list((self.dst/self.rel).parent.iterdir())),2)
        with read_db(self.dst/self.state) as db:
            self.assertEqual(dict(db.execute("select id,title from threads")),{"active":"incoming","skipped":"local"})
            for key,raw in db.execute("select thread_id,payload from thread_attachments"):
                target=copy if key=="active" else self.rel
                self.assertEqual(json.loads(raw),dict(path=str(self.dst/target),text=self.msg))
                row=json.loads((self.dst/f"sessions/{key}.jsonl").read_bytes())
                self.assertEqual(row["payload"],dict(attachments=[target],text=self.msg))

    def test_unknown_owner_only_and_restore(self):
        db_hash=digest(self.dst/self.state)
        copies={}
        save=self.install(attachments_only=True,copies=copies)
        self.assertEqual(digest(self.dst/self.state),db_hash)
        self.assertTrue((self.dst/copies[self.rel]).exists())
        transfer.restore(save/"complete.json",lambda:None)
        self.assertFalse((self.dst/copies[self.rel]).exists())
        self.assertEqual((self.dst/self.rel).read_text(),"local")

    def test_collision_with_existing_copy(self):
        default=attachments.plan(self.meta["files"],{self.rel:"different"})[1][self.rel]
        (self.dst/default).write_text("third")
        copies={}
        self.install(copies=copies)
        self.assertNotEqual(copies[self.rel],default)
        self.assertEqual((self.dst/default).read_text(),"third")
        self.assertEqual((self.dst/copies[self.rel]).read_text(),"incoming")
        self.assertEqual((self.dst/self.rel).read_text(),"local")

    def test_ui_identical_chats_and_changed_attachment(self):
        import main
        import time
        import versions
        from unittest.mock import patch
        main.os.environ["QT_QPA_PLATFORM"]="offscreen"
        app=main.QApplication.instance() or main.QApplication([])
        home=self.src.parent/"ui"
        home.mkdir()
        cfg=main.QSettings(str(home/"preferences.ini"),main.QSettings.IniFormat)
        cfg.setValue("root",str(self.dst))
        cfg.sync()
        local=versions.signatures(self.dst)
        versions.baseline(home,self.dst,self.meta["device"],{
            k:(v,self.meta["versions"][k]) for k,v in local.items()})
        win=main.Window(home)
        self.addCleanup(win.close)
        def wait():
            end=time.monotonic()+10
            while win.busy and time.monotonic()<end:
                app.processEvents()
                time.sleep(.01)
            self.assertFalse(win.busy)
        wait()
        original=transfer.install
        def isolated(*args,**kwargs):
            return original(*args,guard=lambda:None,**kwargs)
        before=digest(self.dst/self.state)
        with patch.object(transfer,"stopped"),patch.object(transfer,"install",isolated), \
                patch.object(main.QMessageBox,"warning") as errors,patch.object(main,"ask") as ask:
            win.review(self.package,True)
            wait()
            self.assertIn("обе версии",win.status.text())
            self.assertIn("attachments/shared/",win.log.toPlainText())
            win.review(self.package,True)
            wait()
            self.assertIn("Изменений нет",win.status.text())
            self.assertEqual(before,digest(self.dst/self.state))
            ask.assert_not_called()
            errors.assert_not_called()
