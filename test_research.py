"""Local tests without HA, Google credentials or network."""
import asyncio
import importlib.util
import pathlib
from datetime import date
import unittest
P = pathlib.Path(__file__).parent / 'custom_components/jarvis_live/research.py'
spec = importlib.util.spec_from_file_location('research', P)
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

class Tests(unittest.TestCase):
    def test_html(self):
        self.assertIn('399,99', r.html_text('<p>399,99 €</p><script>do not include</script>'))
        self.assertNotIn('do not include', r.html_text('<script>do not include</script>'))
    def test_ref(self):
        self.assertEqual(r.reference_queries([{'text':'Bestellnummer DEMO12345678\nSendungsnummer: 00000000001'}]), ['"DEMO12345678"','"00000000001"'])
    def test_plan_bounds(self):
        p = r.normalized_plan({'gmail':['a','b','c','d'], 'calendar':{'start':'2026-01-01','end':'2027-01-01'},'drive':['a'],'attachments':True},date(2026,12,12))
        self.assertEqual(p['gmail'], ['a','b','c'])
        self.assertIsNone(p['calendar'])
        self.assertTrue(p['attachments'])
    def test_local_day_dst(self):
        p = r.normalized_plan({'calendar':{'start':'2026-03-29','end':'2026-03-30'}},date(2026,3,29))
        self.assertTrue(p['calendar']['timeMin'].endswith('+01:00'))
        self.assertTrue(p['calendar']['timeMax'].endswith('+02:00'))
    def test_source_limits(self):
        e = r.Evidence()
        for i in range(50):
            e.add('x','',None,'abc')
        self.assertEqual(len(e.docs),r.MAX_DOCS)
        self.assertTrue(e.warnings)
    def test_pdf_limits(self):
        e = r.Evidence()
        for i in range(9): e.pdf('S1',b'%PDF-test')
        self.assertEqual(len(e.pdfs),r.MAX_ATTACH*2)
    def test_id_rejects_url(self):
        with self.assertRaises(r.ResearchError): r.safe_id('../bad')
    def test_mock_research(self):
        calls=[]
        async def fake_gemini(client,key,model,instruction,payload,extra_parts=None):
            calls.append(instruction)
            if instruction==r.PLAN:return {'gmail':['Beispielshop'],'attachments':True}
            return {'answer':'399,99 €; Lieferung angekündigt, nicht bestätigt.','source_ids':['S1','invented']}
        async def fake_get(client,token,url,params=None):
            if url.endswith('/messages'): return {'messages':[{'id':'abc'}]}
            if url.endswith('/messages/abc'):
                import base64
                return {'payload':{'headers':[{'name':'Subject','value':'Bestellung'}], 'mimeType':'text/plain','body':{'data':base64.urlsafe_b64encode('Bestellnummer AB123456; 399,99 €'.encode()).decode()}}}
            raise AssertionError(url)
        old1,old2=r.gemini,r.get_json
        r.gemini,r.get_json=fake_gemini,fake_get
        try:
            out=asyncio.run(r.research(None,[({'gemini_key':'fake','model':'gemini-test','email':'test@example.invalid'},'fake')],'Was kostet es?'))
            self.assertIn('399,99',out['answer']); self.assertEqual(len(out['sources']),1);self.assertEqual(len(calls),2)
        finally:r.gemini,r.get_json=old1,old2

if __name__ == '__main__': unittest.main()
