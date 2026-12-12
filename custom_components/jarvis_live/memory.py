"""Bounded local cache and source index. Never stores tokens or PDF binaries."""
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from contextlib import contextmanager

DAYS = 30 * 86400
MAX_DOCS = 2000
MAX_ANSWERS = 200
SENSITIVE = re.compile(r"\b(?:passwort|kennwort|password|passcode|einmalcode|sicherheitscode|verification code|one.time code|api.key|access.token|refresh.token|private.key|reisepass|personalausweis|steueridentifikationsnummer|iban|kreditkartennummer|pin.code|recovery.code)\b", re.I)

def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def question_key(query):
    first, sep, rest = query.partition("\n")
    first = re.sub(r"[.!?]+$", "", " ".join(first.casefold().split()))
    return digest(first + "\n" + " ".join(rest.casefold().split()))

def ttl(query):
    question = query.partition("\n")[0].casefold()
    return 120 if re.search(r"\b(?:heute|morgen|gestern|wann|aktuell|lieferung|liefertermin|paket|sendung|termin|kalender|status|neueste[nr]?)\b", question) else 1800

class Memory:
    def __init__(self, path, scope):
        self.path = Path(path)
        self.scope = scope

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS documents(
              scope TEXT, account TEXT, kind TEXT, source_id TEXT, revision TEXT,
              title TEXT, date TEXT, url TEXT, body TEXT, indexed REAL, used REAL,
              PRIMARY KEY(scope,account,kind,source_id));
            CREATE INDEX IF NOT EXISTS docs_used ON documents(scope,used);
            CREATE TABLE IF NOT EXISTS answers(
              scope TEXT, qkey TEXT, fingerprint TEXT, created REAL, expires REAL,
              payload TEXT, PRIMARY KEY(scope,qkey));
            """)
            yield db
            db.commit()
        finally:
            db.close()

    def prepare(self):
        with self.connect() as db:
            db.execute("DELETE FROM documents WHERE scope != ? OR used < ?", (self.scope, time.time()-DAYS))
            db.execute("DELETE FROM answers WHERE scope != ? OR expires <= ?", (self.scope,time.time()))

    def get_answer(self, query, fingerprint):
        if not fingerprint or SENSITIVE.search(query):
            return None
        with self.connect() as db:
            row = db.execute("SELECT payload,created FROM answers WHERE scope=? AND qkey=? AND fingerprint=? AND expires>?", (self.scope,question_key(query),fingerprint,time.time())).fetchone()
        if not row:
            return None
        result = json.loads(row[0])
        result["memory"] = {"mode":"cache","age_seconds":max(0,int(time.time()-row[1])),"checked_at":result.get("finished_at")}
        return result

    def put_answer(self, query, fingerprint, result):
        if not fingerprint or not result.get("sources") or SENSITIVE.search(query+" "+json.dumps(result,ensure_ascii=False)):
            return
        if any(re.search(r"fehlgeschlagen|nicht angemeldet|nicht erreichbar|keine prüfbare",w,re.I) for w in result.get("warnings",[])):
            return
        now = time.time()
        payload = json.dumps({k:v for k,v in result.items() if k != "memory"}, ensure_ascii=False)
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO answers VALUES(?,?,?,?,?,?)",(self.scope,question_key(query),fingerprint,now,now+ttl(query),payload))
            db.execute("DELETE FROM answers WHERE scope=? AND qkey NOT IN (SELECT qkey FROM answers WHERE scope=? ORDER BY created DESC LIMIT ?)",(self.scope,self.scope,MAX_ANSWERS))

    def get_doc(self, account, kind, source_id, revision):
        with self.connect() as db:
            row = db.execute("SELECT title,date,url,body FROM documents WHERE scope=? AND account=? AND kind=? AND source_id=? AND revision=? AND used>?",(self.scope,account,kind,source_id,revision,time.time()-DAYS)).fetchone()
            if row:
                db.execute("UPDATE documents SET used=? WHERE scope=? AND account=? AND kind=? AND source_id=?",(time.time(),self.scope,account,kind,source_id))
        return dict(zip(("title","date","url","text"),row)) if row else None

    def put_doc(self, account, kind, source_id, revision, doc):
        if not revision or not doc or SENSITIVE.search(" ".join(str(doc.get(k,"")) for k in ("title","text"))):
            return
        now = time.time()
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?)",(self.scope,account,kind,source_id,revision,str(doc.get("title",""))[:160],str(doc.get("date",""))[:60],str(doc.get("url",""))[:1000],str(doc.get("text",""))[:16000],now,now))
            db.execute("DELETE FROM documents WHERE scope=? AND rowid NOT IN (SELECT rowid FROM documents WHERE scope=? ORDER BY used DESC LIMIT ?)",(self.scope,self.scope,MAX_DOCS))

    def search(self, query):
        # A local, bounded text search; returns only metadata, never claims live validity.
        terms = [t for t in re.findall(r"[\w-]+",query.casefold()) if len(t)>2][:8]
        if not terms:
            return []
        clauses = ["(lower(title) LIKE ? ESCAPE '\\' OR lower(body) LIKE ? ESCAPE '\\')" for _ in terms]
        args = [self.scope,time.time()-DAYS]
        for term in terms:
            escaped = "%"+term.replace("\\","\\\\").replace("%","\\%").replace("_","\\_")+"%"
            args.extend((escaped,escaped))
        with self.connect() as db:
            rows = db.execute("SELECT kind,title,date,url,indexed FROM documents WHERE scope=? AND used>? AND "+" AND ".join(clauses)+" ORDER BY indexed DESC LIMIT 20",args).fetchall()
        return [dict(zip(("kind","title","date","url","indexed_at"),row)) for row in rows]

    def status(self):
        with self.connect() as db:
            rows = db.execute("SELECT kind,count(*),max(indexed) FROM documents WHERE scope=? AND used>? GROUP BY kind",(self.scope,time.time()-DAYS)).fetchall()
            count = db.execute("SELECT count(*) FROM answers WHERE scope=? AND expires>?",(self.scope,time.time())).fetchone()[0]
        return {"indexed":sum(r[1] for r in rows),"by_kind":{r[0]:r[1] for r in rows},"last_indexed":max((r[2] for r in rows),default=None),"cached_answers":count,"retention_days":30,"max_documents":MAX_DOCS}

    def clear(self):
        with self.connect() as db:
            db.execute("DELETE FROM documents")
            db.execute("DELETE FROM answers")

class AsyncMemory:
    def __init__(self, hass, memory):
        self.hass = hass
        self.memory = memory
    async def call(self, method, *args):
        try:
            return await self.hass.async_add_executor_job(getattr(self.memory,method),*args)
        except (sqlite3.Error,OSError,ValueError):
            return None
