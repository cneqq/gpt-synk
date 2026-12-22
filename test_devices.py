import socket
import ssl
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import devices
import network
import versions


class Devices(unittest.TestCase):
    def test_one_click_and_branches(self):
        import main
        import time
        import sqlite3
        import transfer
        from contextlib import closing
        from unittest.mock import patch
        main.os.environ["QT_QPA_PLATFORM"]="offscreen"
        app=main.QApplication.instance() or main.QApplication([])
        with TemporaryDirectory() as tmp:
            home=Path(tmp)
            source=home/"sender"
            target=home/"receiver"
            source.mkdir()
            with closing(sqlite3.connect(source/"state_5.sqlite")) as db:
                db.executescript("create table threads(id text,title text,archived int);"
                                 "insert into threads values('chat','Test',0);")
            (source/"sessions").mkdir()
            session="sessions/chat.jsonl"
            (source/session).write_text('{"value":1}')
            first=transfer.export(source,home/"first.ctx","sender")
            transfer.install(home/"first.ctx",target,{},first,lambda:None)
            versions.baseline(home,target,"sender",{"chat":(versions.signatures(target)["chat"],
                                                           first["versions"]["chat"])})
            old=devices.credentials()
            new=devices.credentials()
            old["peer"]=dict(cert=new["cert"])
            new.update(peer=dict(cert=old["cert"],device="sender",name="PC"),host="127.0.0.1")
            cfg=main.QSettings(str(home/"preferences.ini"),main.QSettings.IniFormat)
            cfg.setValue("root",str(target))
            cfg.sync()
            win=main.Window(home)
            def wait():
                end=time.time()+12
                while win.busy and time.time()<end:
                    app.processEvents()
                    time.sleep(.01)
                self.assertFalse(win.busy)
            wait()
            win.peer=new
            with socket.socket() as test:
                test.bind(("127.0.0.1",0))
                win.pair_port=test.getsockname()[1]
            stop=threading.Event()
            ready=threading.Event()
            def make(path):
                transfer.export(source,path,"sender")
            worker=threading.Thread(target=network.serve,args=(home/"out",lambda _:ready.set(),None,
                                    stop,lambda *_:None,win.pair_port),
                                    kwargs=dict(trusted=devices.context(old,True),prepare=make),daemon=True)
            worker.start()
            self.assertTrue(ready.wait(5))
            original=transfer.install
            def isolated(*args,**kwargs):
                return original(*args,guard=lambda:None,**kwargs)
            try:
                with patch.object(transfer,"stopped"),patch.object(transfer,"install",isolated), \
                        patch.object(main.QMessageBox,"warning") as errors,patch.object(main,"ask") as ask, \
                        patch.object(main.ChatChoices,"exec",return_value=0) as dialog:
                    (source/session).write_text('{"value":2}')
                    win.sync.click()
                    wait()
                    errors.assert_not_called()
                    ask.assert_not_called()
                    dialog.assert_not_called()
                    self.assertEqual((target/session).read_text(),'{"value":2}')
                    (target/session).write_text('{"value":3}')
                    (source/session).write_text('{"value":4}')
                    win.sync.click()
                    wait()
                    dialog.assert_called_once()
                    self.assertIn("Конфликт",win.log.toPlainText())
                    self.assertEqual((target/session).read_text(),'{"value":3}')
            finally:
                win.close()
                stop.set()
                worker.join(3)

    def test_pair_reopen_and_transfer(self):
        with socket.socket() as test:
            test.bind(("127.0.0.1",0))
            port=test.getsockname()[1]
        codes=[]
        def accept(host,name,code):
            codes.append(code)
            return True
        event=threading.Event
        ready=event()
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(2) as pool:
            home=Path(tmp)
            old=pool.submit(devices.pair,True,"",port,"old",accept,event(),ready.set)
            self.assertTrue(ready.wait(5))
            new=devices.pair(False,"127.0.0.1",port,"new",accept,event(),lambda:None)
            data=old.result(timeout=5)
            self.assertEqual(codes[0],codes[1])
            self.assertEqual(data["peer"]["device"],"new")
            devices.store(home/"trust",new)
            self.assertNotIn(b"PRIVATE KEY",(home/"trust").read_bytes())
            saved=devices.load(home/"trust")
            self.assertEqual(saved,new)
            ready.clear()
            stop=event()
            calls=[]
            def prepare(path):
                calls.append(True)
                path.write_bytes(b"snapshot"*50000)
            worker=pool.submit(network.serve,home/"out",lambda _:ready.set(),None,stop,
                               lambda *_:None,port,trusted=devices.context(data,True),prepare=prepare)
            try:
                self.assertTrue(ready.wait(5))
                stranger=dict(saved,**devices.credentials())
                with self.assertRaises((ssl.SSLError,ConnectionError)):
                    network.download("127.0.0.1","",home/"stranger.ctx",None,event(),event(),
                                     lambda *_:None,port,trusted=devices.context(stranger,False))
                self.assertFalse(calls)
                for i in range(2):
                    ctx=devices.context(saved,False)
                    host=devices.locate(saved,port,ctx)
                    dest=home/f"{i}.ctx"
                    network.download(host,"",dest,None,event(),event(),lambda *_:None,port,trusted=ctx)
                    self.assertEqual(dest.read_bytes(),b"snapshot"*50000)
                self.assertEqual(len(calls),2)
            finally:
                stop.set()
                worker.result(timeout=10)

    def test_conflicts(self):
        v=versions
        self.assertEqual(v.classify("a","b",None),v.UNKNOWN)
        self.assertEqual(v.classify("a","b",("a","b")),v.SAME)
        self.assertEqual(v.classify("a","c",("a","b")),v.REMOTE)
        self.assertEqual(v.classify("x","b",("a","b")),v.LOCAL)
        self.assertEqual(v.classify("x","c",("a","b")),v.CONFLICT)
        with TemporaryDirectory() as tmp:
            home=Path(tmp)
            v.baseline(home,home,"peer",{"chat":("a","b")})
            previous=v.baseline(home,home,"peer")
            rows=[("chat","title",True)]
            meta=dict(versions={"chat":"c"})
            self.assertEqual(v.compare(rows,{"chat":"x"},meta,previous)[0][-1],v.CONFLICT)
            meta["previous"]={"chat":["b","a"]}
            self.assertEqual(v.compare(rows,{"chat":"x"},meta,{})[0][-1],v.CONFLICT)
