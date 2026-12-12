import importlib.util
import pathlib
import tempfile
import unittest

P = pathlib.Path(__file__).parent / "custom_components/jarvis_live/memory.py"
spec = importlib.util.spec_from_file_location("memory", P)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.tmp.name)/"test.sqlite"
        self.mem = m.Memory(self.path,"scope1")
        self.mem.prepare()
    def tearDown(self):
        self.tmp.cleanup()
    def test_docs_and_revisions(self):
        doc={"title":"Testvertrag","date":"2026-12-12","url":"https://drive.google.com/open?id=test","text":"Beispiel Arbeitgeber"}
        self.mem.put_doc("account1","drive","id1","rev1",doc)
        self.assertEqual(self.mem.get_doc("account1","drive","id1","rev1"),doc)
        self.assertIsNone(self.mem.get_doc("account1","drive","id1","rev2"))
        self.assertIsNone(self.mem.get_doc("account2","drive","id1","rev1"))
        self.assertEqual(len(self.mem.search("Arbeitgeber")),1)
        self.assertEqual(self.mem.status()["indexed"],1)
        self.assertEqual(m.Memory(self.path,"scope2").search("Arbeitgeber"),[])
    def test_cache(self):
        r={"answer":"Testantwort","sources":[{"title":"Test"}],"warnings":[],"finished_at":"test"}
        self.mem.put_answer("Wer ist mein Arbeitgeber?","history1",r)
        self.assertEqual(self.mem.get_answer("Wer ist mein Arbeitgeber!","history1")["memory"]["mode"],"cache")
        self.assertIsNone(self.mem.get_answer("Wer ist mein Arbeitgeber?","history2"))
        self.assertIsNone(self.mem.get_answer("Was ist mein Gehalt?","history1"))
        self.assertIsNone(m.Memory(self.path,"scope2").get_answer("Wer ist mein Arbeitgeber?","history1"))
        self.mem.clear()
        self.assertIsNone(self.mem.get_answer("Wer ist mein Arbeitgeber?","history1"))
    def test_sensitive_and_scope(self):
        self.mem.put_doc("a","gmail","x","r",{"title":"Passwort","text":"Test","url":"https://mail.google.com"})
        self.assertEqual(self.mem.status()["indexed"],0)
        self.mem.put_doc("a","gmail","y","r",{"title":"Vertrag","text":"Test","url":"https://mail.google.com"})
        m.Memory(self.path,"scope2").prepare()
        self.assertEqual(self.mem.status()["indexed"],0)
    def test_expiry(self):
        self.assertEqual(m.ttl("Wann kommt die Lieferung?"),120)
        self.assertEqual(m.ttl("Wer ist mein Arbeitgeber?"),1800)
        self.mem.put_answer("Wer ist mein Arbeitgeber?","h",{"answer":"Test","sources":[{}]})
        with self.mem.connect() as db:
            db.execute("UPDATE answers SET expires=0")
        self.assertIsNone(self.mem.get_answer("Wer ist mein Arbeitgeber?","h"))

    def test_long_retention_and_migration(self):
        doc={"title":"Testvertrag","date":"2026-01-01","url":"https://drive.google.com/open?id=test","text":"historische Quelle"}
        self.mem.put_doc("a","drive","old","rev",doc)
        with self.mem.connect() as db:
            db.execute("UPDATE documents SET used=0,indexed=0")
        self.mem.prepare()
        self.assertEqual(self.mem.get_doc("a","drive","old","rev"),doc)
        self.assertEqual(len(self.mem.search("historische")),1)
        self.assertIsNone(self.mem.status()["max_documents"])
        self.assertIsNone(self.mem.status()["retention_days"])
    def test_disk_policy(self):
        from unittest.mock import patch
        total=32*1024*m.MIB
        self.assertEqual(m.storage_policy(total,100*m.MIB)["storage_state"],"paused")
        self.assertEqual(m.storage_policy(total,2000*m.MIB)["storage_state"],"warning")
        self.assertEqual(m.storage_policy(total,8000*m.MIB)["storage_state"],"ok")
        doc={"title":"Test","text":"Wissen"}
        self.mem.put_doc("a","gmail","old","rev",doc)
        with patch.object(self.mem,"can_grow",return_value=False):
            self.mem.put_doc("a","gmail","new","rev",doc)
            self.assertEqual(self.mem.status()["indexed"],1)
        self.mem.put_doc("a","gmail","new","rev",doc)
        self.assertEqual(self.mem.status()["indexed"],2)
    def test_search_update_and_clear(self):
        self.mem.put_doc("a","drive","id","r1",{"title":"Vertrag","text":"altbegriff"})
        self.mem.put_doc("a","drive","id","r2",{"title":"Vertrag","text":"neubegriff"})
        self.assertEqual(self.mem.search("altbegriff"),[])
        self.assertEqual(len(self.mem.search("neubegriff")),1)
        self.mem.clear()
        self.assertEqual(self.mem.search("neubegriff"),[])
    def test_more_than_2000_sources(self):
        with self.mem.connect() as db:
            db.executemany("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [("scope1","a","gmail",str(i),"r","Test","2026-01-01","","Testwissen",0,0) for i in range(2500)])
        self.mem.put_doc("a","gmail","new","r",{"title":"Test","text":"neu"})
        self.mem.prepare()
        self.assertEqual(self.mem.status()["indexed"],2501)

    def test_mixed_cache_snapshot(self):
        r={"answer":"Vertrag gefunden","sources":[{"title":"Test"}],"warnings":[],"finished_at":"test"}
        self.assertTrue(self.mem.put_answer("Wer ist mein Arbeitgeber?","h",r,True))
        result=self.mem.get_answer("Wer ist mein Arbeitgeber?","h")
        self.assertEqual(result["memory"]["freshness"],"snapshot")
        with self.mem.connect() as db:
            created,expires=db.execute("SELECT created,expires FROM answers").fetchone()
        self.assertLessEqual(expires-created,120)
    def test_failed_or_sensitive_result_not_cached(self):
        r={"answer":"Test","sources":[{"title":"Test"}],"warnings":["Drive-Abruf fehlgeschlagen"]}
        self.assertFalse(self.mem.put_answer("Arbeitgeber","h",r,True))
        self.assertFalse(self.mem.put_answer("Passwort","h",{"answer":"Test","sources":[{}]},True))
        self.assertEqual(self.mem.status()["cached_answers"],0)
