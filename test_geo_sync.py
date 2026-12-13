import asyncio
import unittest
from pathlib import Path
import importlib.util
spec = importlib.util.spec_from_file_location("geo_sync", Path(__file__).parent / "custom_components/jarvis_live/geo_sync.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
def person(n, city="Paffrath"):
    return {"resourceName": "people/c"+str(n), "names":[{"displayName":"Test "+str(n)}], "addresses":[{"city":city}]}
class SyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_and_delta(self):
        async def first(p):
            return 200, {"connections":[person(1),person(2)],"nextSyncToken":"old"}
        old=await g.sync_contacts(first)
        async def delta(p):
            self.assertEqual(p["syncToken"],"old")
            return 200, {"connections":[person(1,"Hand"),person(3),{"resourceName":"people/c2","metadata":{"deleted":True}}],"nextSyncToken":"new"}
        fresh=await g.sync_contacts(delta,old)
        self.assertEqual((fresh["added"],fresh["changed"],fresh["deleted"]),(1,1,1))
        self.assertEqual(len(g.search_addresses(fresh["rows"],"Paffrath")),1)
        self.assertEqual(len(g.search_addresses(fresh["rows"],"Hand")),1)
    async def test_expired_token(self):
        async def get(p):
            if "syncToken" in p:return 410, {}
            return 200, {"connections":[person(3)],"nextSyncToken":"new"}
        old={"token":"expired","rows":g.apply_snapshot({},[person(1)])}
        out=await g.sync_contacts(get,old)
        self.assertEqual(list(out["rows"]),["people/c3"])
    async def test_pagination_error(self):
        old={"token":"x","rows":g.apply_snapshot({},[person(1)])}
        async def get(p):
            if "pageToken" in p:return 503, {}
            return 200, {"connections":[person(2)],"nextPageToken":"a"}
        with self.assertRaises(g.GeoSyncError):await g.sync_contacts(get,old)
        self.assertEqual(list(old["rows"]),["people/c1"])
    async def test_no_fake_address(self):
        rows=g.apply_snapshot({},[{"resourceName":"people/c1","names":[{"displayName":"Paffrath"}]}])
        self.assertEqual(g.search_addresses(rows,"Paffrath"),[])
    async def test_name_lookup(self):
        rows=g.apply_snapshot({},[
            {"resourceName":"people/c1","names":[{"displayName":"Test Person"}]},
            {"resourceName":"people/c2","names":[{"displayName":"Other Person"}],"addresses":[{"city":"Test Person"}]}
        ])
        self.assertEqual([x["id"] for x in g.search_addresses(rows,"test person","name")],["people/c1"])
        self.assertEqual(g.search_addresses(rows,"test person","name")[0]["addresses"],[])
        self.assertEqual([x["id"] for x in g.search_addresses(rows,"test person","address")],["people/c2"])
        self.assertEqual(len(g.search_addresses(rows,"test person","any")),2)
        self.assertEqual(g.search_addresses(rows,"test person","invalid"),[])
if __name__=="__main__":unittest.main()
