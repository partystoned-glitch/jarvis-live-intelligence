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
