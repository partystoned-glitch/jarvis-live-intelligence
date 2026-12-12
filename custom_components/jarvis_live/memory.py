"""Persistent source index with disk reserve and expiring answer cache."""
import hashlib
import json
import re
import sqlite3
import shutil
import time
from pathlib import Path
from contextlib import contextmanager

MAX_ANSWERS = 5000
MIB = 1024 * 1024

def storage_policy(total, free):
    reserve = max(512*MIB, min(2048*MIB, total//20))
    return {"disk_free_bytes":free,"disk_total_bytes":total,"reserve_bytes":reserve,
            "storage_state":"paused" if free < reserve else "warning" if free < 2*reserve else "ok"}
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

    def storage(self):
        usage = shutil.disk_usage(self.path.parent)
        return storage_policy(usage.total,usage.free)

    def can_grow(self):
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            return self.storage()["storage_state"] != "paused"
        except OSError:
            return False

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
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='documents_fts'").fetchone() and self.can_grow():
                try:
                    db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(title,body,content='documents',content_rowid='rowid',tokenize='unicode61');
                    CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
                      INSERT INTO documents_fts(rowid,title,body) VALUES(new.rowid,new.title,new.body);
                    END;
                    CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
                      INSERT INTO documents_fts(documents_fts,rowid,title,body) VALUES('delete',old.rowid,old.title,old.body);
                    END;
                    CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE OF title,body ON documents BEGIN
                      INSERT INTO documents_fts(documents_fts,rowid,title,body) VALUES('delete',old.rowid,old.title,old.body);
                      INSERT INTO documents_fts(rowid,title,body) VALUES(new.rowid,new.title,new.body);
                    END;
                    INSERT INTO documents_fts(documents_fts) VALUES('rebuild');
                    COMMIT;
                    """)
                except sqlite3.OperationalError as exc:
                    db.rollback()
                    if "no such module" not in str(exc).lower():
                        raise
            yield db
            db.commit()
        finally:
            db.close()

    def prepare(self):
        with self.connect() as db:
            db.execute("DELETE FROM documents WHERE scope != ?", (self.scope,))
            db.execute("DELETE FROM answers WHERE scope != ? OR expires <= ?", (self.scope,time.time()))

    def get_answer(self, query, fingerprint):
        if not fingerprint or SENSITIVE.search(query):
            return None
        with self.connect() as db:
            row = db.execute("SELECT payload,created FROM answers WHERE scope=? AND qkey=? AND fingerprint=? AND expires>?", (self.scope,question_key(query),fingerprint,time.time())).fetchone()
        if not row:
            return None
        result = json.loads(row[0])
        result["memory"] = {"mode":"cache","age_seconds":max(0,int(time.time()-row[1])),"checked_at":result.get("finished_at"),"freshness":"snapshot","cache_path":"local_first" if fingerprint=="local-snapshot-v1" else "history_checked"}
        # Drive and calendar can change independently of Gmail history. The
        # cached reply is a recent, explicitly dated snapshot, not a live check.
        return result

    def cache_rejection(self, query, fingerprint, result, local_snapshot=False):
        if not self.can_grow():
            return "storage_paused"
        if not fingerprint:
            return "fingerprint_unavailable"
        if not result.get("sources") or not result.get("answer"):
            return "no_sources"
        if SENSITIVE.search(query+" "+json.dumps(result,ensure_ascii=False)):
            return "sensitive"
        if any(re.search(r"keine prüfbare",w,re.I) for w in result.get("warnings",[])):
            return "no_sources"
        if not local_snapshot and any(re.search(r"fehlgeschlagen|nicht angemeldet|nicht erreichbar",w,re.I) for w in result.get("warnings",[])):
            return "partial_failure"
        return None

    def put_answer(self, query, fingerprint, result, mixed=False, local_snapshot=False):
        if self.cache_rejection(query,fingerprint,result,local_snapshot):
            return False
        # A local snapshot is intentionally not a live check. A source-backed
        # partial answer retains all warnings and has a shorter lifetime.
        partial = any(re.search(r"fehlgeschlagen|nicht angemeldet|nicht erreichbar",w,re.I) for w in result.get("warnings",[]))
        lifetime = min(ttl(query),120 if partial else 600) if local_snapshot else min(ttl(query),120 if mixed else 1800)
        now = time.time()
        payload = json.dumps({k:v for k,v in result.items() if k != "memory"}, ensure_ascii=False)
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO answers VALUES(?,?,?,?,?,?)",(self.scope,question_key(query),fingerprint,now,now+lifetime,payload))
            db.execute("DELETE FROM answers WHERE scope=? AND qkey NOT IN (SELECT qkey FROM answers WHERE scope=? ORDER BY created DESC LIMIT ?)",(self.scope,self.scope,MAX_ANSWERS))

        return True

    def get_doc(self, account, kind, source_id, revision):
        with self.connect() as db:
            row = db.execute("SELECT title,date,url,body FROM documents WHERE scope=? AND account=? AND kind=? AND source_id=? AND revision=?",(self.scope,account,kind,source_id,revision)).fetchone()
            if row:
                db.execute("UPDATE documents SET used=? WHERE scope=? AND account=? AND kind=? AND source_id=?",(time.time(),self.scope,account,kind,source_id))
        return dict(zip(("title","date","url","text"),row)) if row else None

    def put_doc(self, account, kind, source_id, revision, doc):
        if not self.can_grow() or not revision or not doc or SENSITIVE.search(" ".join(str(doc.get(k,"")) for k in ("title","text"))):
            return
        now = time.time()
        with self.connect() as db:
            db.execute("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(scope,account,kind,source_id) DO UPDATE SET revision=excluded.revision,title=excluded.title,date=excluded.date,url=excluded.url,body=excluded.body,indexed=excluded.indexed,used=excluded.used",(self.scope,account,kind,source_id,revision,str(doc.get("title",""))[:160],str(doc.get("date",""))[:60],str(doc.get("url",""))[:1000],str(doc.get("text",""))[:16000],now,now))

    def search(self, query):
        # A local, bounded text search; returns only metadata, never claims live validity.
        terms = [t for t in re.findall(r"[\w-]+",query.casefold()) if len(t)>2][:8]
        if not terms:
            return []
        clauses = ["(lower(title) LIKE ? ESCAPE '\\' OR lower(body) LIKE ? ESCAPE '\\')" for _ in terms]
        args = [self.scope]
        for term in terms:
            escaped = "%"+term.replace("\\","\\\\").replace("%","\\%").replace("_","\\_")+"%"
            args.extend((escaped,escaped))
        with self.connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='documents_fts'").fetchone():
                match = " AND ".join('"'+term.replace('"','""')+'"*' for term in terms)
                rows = db.execute("SELECT d.kind,d.title,d.date,d.url,d.indexed FROM documents_fts JOIN documents d ON d.rowid=documents_fts.rowid WHERE documents_fts MATCH ? AND d.scope=? ORDER BY rank LIMIT 20",(match,self.scope)).fetchall()
            else:
                rows = db.execute("SELECT kind,title,date,url,indexed FROM documents WHERE scope=? AND "+" AND ".join(clauses)+" ORDER BY indexed DESC LIMIT 20",args).fetchall()
        return [dict(zip(("kind","title","date","url","indexed_at"),row)) for row in rows]

    def status(self):
        with self.connect() as db:
            rows = db.execute("SELECT kind,count(*),max(indexed) FROM documents WHERE scope=? GROUP BY kind",(self.scope,)).fetchall()
            fts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='documents_fts'").fetchone())
            count = db.execute("SELECT count(*) FROM answers WHERE scope=? AND expires>?",(self.scope,time.time())).fetchone()[0]
        return {"indexed":sum(r[1] for r in rows),"by_kind":{r[0]:r[1] for r in rows},"last_indexed":max((r[2] for r in rows),default=None),"cached_answers":count,"retention_days":None,"max_documents":None,"database_bytes":self.path.stat().st_size,"search_engine":"fts5" if fts else "sqlite_scan",**self.storage()}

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
