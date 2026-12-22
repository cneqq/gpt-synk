import json
import sqlite3
import unittest
from compression import zstd
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import transfer
from profile_paths import Mapper


class ProfilePaths(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage=Path(tmp.name)
        self.old=Path("C:/Users/cneq/.codex")
        self.new=Path("D:/Users/Win/.codex")
        self.mapper=Mapper({"source":str(self.old)},self.new)
        self.project=r"C:\Users\cneq\Desktop\freezgram"
        self.text="Пример "+self.project+" и "+str(self.old/"attachments/p.png")

    def test_prefix_and_override(self):
        self.assertEqual(self.mapper.translate(r"\\?\C:\USERS\CNEQ\Desktop\abc"),r"D:\Users\Win\Desktop\abc")
        self.assertEqual(self.mapper.translate("C:/Users/cneq/Desktop/abc"),r"D:\Users\Win\Desktop\abc")
        for value in (r"C:\Users\cneq2\a",self.text,r"\\server\share\file",r"C:\Users\cneq\..\someone"):
            self.assertEqual(self.mapper.translate(value),value)
        self.mapper.add(self.project,"E:/code")
        self.assertEqual(self.mapper.translate(self.project+r"\src\a"),r"E:\code\src\a")

    def test_simplified_controls(self):
        import main
        from unittest.mock import patch
        main.os.environ["QT_QPA_PLATFORM"]="offscreen"
        app=main.QApplication.instance() or main.QApplication([])
        cfg=main.QSettings(str(self.stage/"preferences.ini"),main.QSettings.IniFormat)
        cfg.setValue("root",str(self.stage/"missing"))
        cfg.sync()
        with patch.multiple(main.Window,save=unittest.mock.DEFAULT,open_package=unittest.mock.DEFAULT,
                            share=unittest.mock.DEFAULT,pull=unittest.mock.DEFAULT) as actions:
            window=main.Window(self.stage)
            window.show()
            app.processEvents()
            self.assertTrue(window.old.isVisible() and window.new.isVisible())
            self.assertFalse(window.sync.isVisible() or window.forget.isVisible())
            window.menu.setCurrentRow(1)
            for i,action in enumerate(("save","open_package","share","pull")):
                window.method.setCurrentIndex(i)
                self.assertEqual(window.connection.isVisible(),i==3)
                window.execute.click()
                actions[action].assert_called_once()
            window.menu.setCurrentRow(3)
            self.assertFalse(window.port.isVisible())
            window.advanced.click()
            self.assertTrue(window.port.isVisible())
            window.close()

    def test_sessions_and_message_offsets(self):
        for compressed in (True,False):
            with self.subTest(compressed=compressed),TemporaryDirectory() as tmp:
                stage=Path(tmp)
                (stage/"sessions").mkdir()
                path=stage/"sessions/chat.jsonl"
                meta=(json.dumps(dict(type="session_meta",payload=dict(cwd=self.project)))+"\n").encode()
                message=(json.dumps(dict(type="response_item",payload=dict(
                    content=[dict(type="input_text",text=self.text)])))+"\n").encode()
                if compressed:
                    path=path.with_suffix(".jsonl.zst")
                    path.write_bytes(zstd.compress(meta+message))
                else:
                    path.write_bytes(meta+message)
                with closing(sqlite3.connect(stage/"state_5.sqlite")) as db:
                    db.execute("create table threads(id text,rollout_path text,title text)")
                    db.execute("insert into threads values('chat',?,?)",(str(self.old/"sessions/chat.jsonl"),self.text))
                    db.commit()
                history=stage/"thread_history_1.sqlite"
                with closing(sqlite3.connect(history)) as db:
                    db.execute("create table thread_turns(thread_id text,rollout_byte_offset int,rollout_end_byte_offset int)")
                    db.execute("insert into thread_turns values('chat',?,?)",(len(meta),len(meta+message)))
                    db.execute("create table thread_items(item_json text)")
                    db.execute("insert into thread_items values(?)",(json.dumps(
                        dict(content=[dict(text=self.text),dict(path=str(self.old/"attachments/p.png"))])),))
                    db.commit()
                self.mapper.remap(stage)
                raw=zstd.decompress(path.read_bytes()) if compressed else path.read_bytes()
                self.assertEqual(json.loads(raw.splitlines()[0])["payload"]["cwd"],r"D:\Users\Win\Desktop\freezgram")
                with closing(sqlite3.connect(history)) as db:
                    start,end=db.execute("select rollout_byte_offset,rollout_end_byte_offset from thread_turns").fetchone()
                    self.assertEqual(raw[start:end],message)
                    data=json.loads(db.execute("select item_json from thread_items").fetchone()[0])
                    self.assertEqual(data["content"][0]["text"],self.text)
                    self.assertEqual(data["content"][1]["path"],str(self.new/"attachments/p.png"))
                with closing(sqlite3.connect(stage/"state_5.sqlite")) as db:
                    self.assertEqual(db.execute("select title from threads").fetchone()[0],self.text)
                warnings=self.mapper.verify(stage,{path.relative_to(stage).as_posix():""})
                self.assertTrue(any("Нет вложения" in w for w in warnings))
                self.assertFalse(any("Нет сессии" in w for w in warnings))

    def test_missing_and_failed_verification(self):
        source=self.stage/"source"
        target=self.stage/"receiver"
        source.mkdir()
        target.mkdir()
        package=self.stage/"snapshot.ctx"
        with closing(sqlite3.connect(source/"state_5.sqlite")) as db:
            db.execute("create table threads(id text,archived int,cwd text)")
            db.execute("insert into threads values('chat',0,?)",(str(source/"missing"),))
            db.commit()
        meta=transfer.export(source,package)
        with self.assertRaisesRegex(ValueError,"отменён"):
            transfer.install(package,target,{},meta,lambda:None,confirm_paths=lambda warnings:False)
        self.assertFalse(list(target.iterdir()))
        original=transfer.digest
        def damaged(path):
            return "bad" if path.parent==target else original(path)
        with patch.object(transfer,"digest",damaged),self.assertRaisesRegex(ValueError,"откат"):
            transfer.install(package,target,{},meta,lambda:None,confirm_paths=lambda warnings:True)
        self.assertFalse(list(target.iterdir()))
