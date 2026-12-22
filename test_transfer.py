import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import snapshot as s


class Transfer(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.src=self.base/"old"
        self.src.mkdir()
        self.path=self.src/"state_5.sqlite"
        self.db=sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
        pragma journal_mode=wal;
        create table threads(id text primary key,cwd text,archived int);
        insert into threads values('live','C:/Alice/code',0),('gone','C:/Alice/code',1);
        """)
        (self.src/"sessions").mkdir()
        (self.src/"sessions/live.jsonl").write_text('{}')
        self.out=self.base/"data.ctx"
        self.dst=self.base/"new"

    def test_scan(self):
        self.assertEqual(s.scan(self.src)["chats"],1)
        self.assertEqual(s.scan(self.src,archives=True)["chats"],2)
        self.db.execute("insert into threads values('pending','',0)")
        s.backup(self.path,self.base/"copy")
        with s.read_db(self.base/"copy") as db:
            self.assertEqual(db.execute("select count(*) from threads").fetchone()[0],2)

    def test_roundtrip(self):
        import transfer as t
        m=t.export(self.src,self.out)
        t.install(self.out,self.dst,{"C:/Alice/code":str(self.base)},m,lambda:None)
        with s.read_db(self.dst/self.path.name) as db:
            self.assertEqual(db.execute("select cwd from threads").fetchall(),[(str(self.base),)])
        save=t.install(self.out,self.dst,{},m,lambda:None)
        self.assertTrue((save/self.path.name).exists())
        t.restore(save/"complete.json",lambda:None)
        self.assertEqual(s.scan(self.dst)["roots"],[str(self.base)])

    def test_damage(self):
        import transfer as t
        m=t.export(self.src,self.out)
        self.out.write_bytes(self.out.read_bytes().replace(b"SQLite format",b"Broken format"))
        with self.assertRaises(t.zipfile.BadZipFile):
            t.install(self.out,self.dst,{},m,lambda:None)
        self.assertFalse(self.dst.exists())


    def test_network(self):
        import network as net
        import threading
        import queue
        from unittest.mock import patch
        q=queue.Queue()
        checks=[]
        def confirm(host,name,size,key):
            checks.append(key)
            return True
        source=self.base/"blob"
        source.write_bytes(b"z"*(net.BLOCK*2+10))
        event=threading.Event
        with net.socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        stop=event()
        worker=threading.Thread(target=net.serve,args=(source,q.put,confirm,stop,lambda *_:None,port),daemon=True)
        worker.start()
        self.addCleanup(stop.set)
        code=q.get(timeout=10)
        original=net.send
        offsets=[]
        def disconnect(sock,data):
            if type(data)==int:
                offsets.append(data)
                if len(offsets)==2:
                    raise ConnectionError
            original(sock,data)
        with patch.object(net,"send",disconnect):
            net.download("127.0.0.1",code,self.out,confirm,event(),event(),lambda *_:None,port)
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(checks[0],checks[1])
        self.assertEqual(offsets,[0,net.BLOCK,net.BLOCK,2*net.BLOCK])
        self.assertEqual(s.digest(source),s.digest(self.out))


    def test_conflict(self):
        from history import History, fingerprints
        h=History(self.base/"app")
        self.addCleanup(h.db.close)
        m=dict(device="pc",files={"sessions/live.jsonl":"first"})
        h.record(self.src,m,self.out,"Импорт",fingerprints(self.src),[])
        (self.src/"sessions/live.jsonl").write_text("local")
        m["files"]["sessions/live.jsonl"]="remote"
        delta,conflicts=h.compare(self.src,m,fingerprints(self.src))
        self.assertIn("sessions/live.jsonl",conflicts)
        self.assertEqual(delta,["sessions/live.jsonl"])

    def test_window(self):
        import main
        import time
        main.os.environ["QT_QPA_PLATFORM"]="offscreen"
        app=main.QApplication.instance() or main.QApplication([])
        app.setStyleSheet(main.STYLE)
        home=self.base/"ui"
        home.mkdir()
        cfg=main.QSettings(str(home/"preferences.ini"),main.QSettings.IniFormat)
        cfg.setValue("root",str(self.src))
        cfg.sync()
        window=main.Window(home)
        window.show()
        end=time.time()+6
        while window.busy and time.time()<end:
            app.processEvents()
        self.assertIn("Чаты     1",window.facts.toPlainText())
        for i in range(4):
            window.menu.setCurrentRow(i)
            app.processEvents()
            self.assertEqual(window.stack.currentIndex(),i)
        window.close()


    def test_compressed(self):
        import transfer as t
        from compression import zstd
        name="sessions/chat.jsonl.zst"
        (self.src/name).write_bytes(zstd.compress(b'{"type":"session_meta","payload":{"cwd":"C:/Alice/code"}}\n'))
        m=t.export(self.src,self.out)
        t.install(self.out,self.dst,{"C:/Alice/code":str(self.base)},m,lambda:None)
        row=t.json.loads(zstd.decompress((self.dst/name).read_bytes()))
        self.assertEqual(row["payload"]["cwd"],str(self.base))

    def test_rollback(self):
        import transfer as t
        from unittest.mock import patch
        m=t.export(self.src,self.out)
        guard=lambda:None
        t.install(self.out,self.dst,{},m,guard)
        (self.dst/"sessions/live.jsonl").write_text("previous")
        replace=Path.replace
        def fail(p,target):
            if target==self.dst/"sessions/live.jsonl":
                raise OSError("test")
            return replace(p,target)
        with patch.object(Path,"replace",fail),self.assertRaises(OSError):
            t.install(self.out,self.dst,{},m,guard)
        self.assertEqual((self.dst/"sessions/live.jsonl").read_text(),"previous")
        self.assertEqual(s.scan(self.dst)["chats"],1)

    def test_traversal(self):
        import transfer as t
        with t.zipfile.ZipFile(self.out,"w") as z:
            names={"state_5.sqlite":"","attachments/../bad":""}
            for n in names:
                z.writestr(n,"")
            z.writestr("manifest.json",t.json.dumps(dict(version=1,files=names)))
        with self.assertRaises(ValueError):
            t.preview(self.out)

    def test_select_chats(self):
        import transfer as t
        import selection
        self.db.execute("insert into threads values('other','remote',0)")
        self.db.commit()
        (self.src/"sessions/other.jsonl").write_text('{"remote":true}')
        index="session_index.jsonl"
        (self.src/index).write_text('{"id":"other","v":1}\n{"id":"live","v":1}\n')
        history="thread_history_1.sqlite"
        with closing(sqlite3.connect(self.src/history)) as db:
            db.executescript("create table thread_items(thread_id text,body text);"
                             "insert into thread_items values('live','remote'),('other','remote');")
        m=t.export(self.src,self.out)
        guard=lambda:None
        t.install(self.out,self.dst,{},m,guard)
        for name,query in [(self.path.name,"update threads set cwd='local'"),
                           (history,"update thread_items set body='local'")]:
            with closing(sqlite3.connect(self.dst/name)) as db:
                db.execute(query)
                db.commit()
        (self.dst/index).write_text('{"id":"other","v":2}\n{"id":"live","v":2}\n')
        (self.dst/"sessions/other.jsonl").write_text('{"local":true}')
        (self.dst/"sessions/live.jsonl").write_text('{"local":true}')
        self.assertEqual(len(selection.choices(self.out,self.dst,m)),2)
        save=t.install(self.out,self.dst,{},m,guard,selected={"live"})
        with s.read_db(self.dst/history) as db:
            self.assertEqual(dict(db.execute("select * from thread_items")),{"live":"remote","other":"local"})
        with s.read_db(self.dst/self.path.name) as db:
            self.assertEqual(dict(db.execute("select id,cwd from threads")),{"live":"C:/Alice/code","other":"local"})
        self.assertEqual((self.dst/"sessions/other.jsonl").read_text(),'{"local":true}')
        self.assertEqual((self.dst/"sessions/live.jsonl").read_text(),'{}')
        self.assertEqual((save/"sessions/live.jsonl").read_text(),'{"local":true}')
        self.assertEqual((self.dst/index).read_text(),'{"id":"other","v":2}\n{"id":"live","v":1}\n')

    def test_choice_dialog(self):
        import main
        main.os.environ["QT_QPA_PLATFORM"]="offscreen"
        app=main.QApplication.instance() or main.QApplication([])
        dialog=main.ChatChoices(None,[("first","One",True),("second","Two",False)])
        dialog.show()
        app.processEvents()
        self.assertEqual(dialog.selected(),{"second"})
        dialog.fields["first"].setCurrentIndex(1)
        dialog.fields["second"].setCurrentIndex(0)
        self.assertEqual(dialog.selected(),{"first"})
        dialog.close()
