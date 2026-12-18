"""Private local store. Only schema-validated teacher misses become examples."""
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .jobs import compact, digest, group, instruction, request_key, valid

SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets(
 id TEXT PRIMARY KEY, agent TEXT, job TEXT, engine TEXT,
 active TEXT, previous TEXT, revision INTEGER DEFAULT 0, watermark INTEGER DEFAULT 0,
 attempted REAL DEFAULT 0, retry REAL DEFAULT 0, paused INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS routes(
 id TEXT PRIMARY KEY, bucket TEXT, created REAL, prompt_hash TEXT,
 model TEXT, answer TEXT, accepted INTEGER DEFAULT 0, correct INTEGER);
CREATE TABLE IF NOT EXISTS examples(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, bucket TEXT, family TEXT,
 prompt TEXT, answer TEXT, exam INTEGER, route TEXT UNIQUE, UNIQUE(bucket, family));
CREATE TABLE IF NOT EXISTS rounds(
 candidate TEXT PRIMARY KEY, bucket TEXT, created REAL, incumbent TEXT,
 ntrain INTEGER, nexam INTEGER, old_hits INTEGER, hits INTEGER, wins INTEGER, losses INTEGER,
 outcome TEXT);
CREATE TABLE IF NOT EXISTS comparisons(
 candidate TEXT PRIMARY KEY, bucket TEXT, trials TEXT);
CREATE INDEX IF NOT EXISTS by_bucket ON examples(bucket, exam, seq);
CREATE INDEX IF NOT EXISTS by_date ON routes(created);
"""


class Store:
    def __init__(self, root: Path, engine: str):
        self.root, self.engine = root, engine
        self.models = root / "models"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.models.mkdir(mode=0o700, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.root / "school.sqlite3", timeout=3)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def key(self, identity):
        return digest(compact([self.engine, *identity]))

    def predict(self, body, infer):
        identity, prompt = request_key(body)
        bucket = self.key(identity)
        _, agent, job = identity
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO buckets(id,agent,job,engine,revision) VALUES(?,?,?,?,?)",
                       (bucket, agent, job, self.engine, secrets.randbits(62)))
            current = db.execute("SELECT active, revision FROM buckets WHERE id=? AND paused=0",
                                 (bucket,)).fetchone()
        answer = model = None
        # Keep sampling the teacher even after a job has earned the local route.
        if current and current[0] and secrets.randbelow(10) != 0:
            model = current[0]
            try:
                answer = valid(job, prompt, infer(model, job, prompt))
            except Exception:
                # Never echo user data or model exception contents.
                answer = None
        route = str(uuid.uuid4())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not current or not db.execute(
                "SELECT 1 FROM buckets WHERE id=? AND paused=0 AND revision=?",
                (bucket, current["revision"])
            ).fetchone():
                return {"route": None, "model": "teacher", "answer": None,
                        "teacherPrompt": instruction(job, prompt)}
            if answer and not db.execute(
                "SELECT 1 FROM buckets WHERE id=? AND paused=0 AND active=?", (bucket, model)
            ).fetchone():
                answer = None
            if not answer:
                model = "teacher"
            db.execute("INSERT INTO routes(id,bucket,created,prompt_hash,model,answer) VALUES(?,?,?,?,?,?)",
                       (route, bucket, time.time(), digest(prompt), model, answer))
        return {"route": route, "model": model, "answer": answer,
                "teacherPrompt": None if answer else instruction(job, prompt)}

    def observe(self, body):
        identity, prompt = request_key(body)
        bucket = self.key(identity)
        target = valid(identity[2], prompt, body["answer"])
        if not target or not isinstance(body["route"], str):
            return False
        family = group(prompt)
        exam = int(int(family, 16) % 5 == 0)
        with self.connection() as db:
            bound = db.execute(
                """UPDATE routes SET accepted=1,answer=? WHERE id=? AND bucket=? AND prompt_hash=?
                AND model='teacher' AND accepted=0 AND created>=?
                AND EXISTS(SELECT 1 FROM buckets b WHERE b.id=routes.bucket AND b.paused=0)""",
                (target, body["route"], bucket, digest(prompt), time.time() - 900))
            if not bound.rowcount:
                return False
            return bool(db.execute(
                "INSERT OR IGNORE INTO examples(bucket,family,prompt,answer,exam,route) VALUES(?,?,?,?,?,?)",
                (bucket, family, prompt, target, exam, body["route"])).rowcount)

    def next_job(self):
        with self.connection() as db:
            row = db.execute(
                """SELECT b.*, max(e.seq) as latest FROM buckets b JOIN examples e ON e.bucket=b.id
                WHERE engine=? AND paused=0 AND retry<=? GROUP BY b.id
                HAVING sum(1-e.exam)>=40 AND sum(e.exam)>=20
                AND sum(e.seq>b.watermark AND e.exam=1)>=20
                AND sum(e.seq>b.watermark AND e.exam=0)>=10
                ORDER BY attempted, latest LIMIT 1""", (self.engine, time.time())).fetchone()
            if row:
                db.execute("UPDATE buckets SET attempted=? WHERE id=?", (time.time(), row["id"]))
                return dict(row)
        return None

    def snapshot(self, work, exam):
        with self.connection() as db:
            return db.execute(
                """SELECT prompt,answer FROM examples WHERE bucket=? AND seq>? AND seq<=?
                AND exam=? ORDER BY seq DESC LIMIT ?""",
                (work["id"], work["watermark"] if exam else 0, work["latest"],
                 int(exam), 192 if exam else 1024)).fetchall()

    def finish(self, work, candidate, report):
        """Compare-and-swap prevents a late promotion after pause or rollback."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM buckets WHERE id=?", (work["id"],)).fetchone()
            if (not row or row["paused"] or row["revision"] != work["revision"]
                    or row["active"] != work["active"] or row["watermark"] != work["watermark"]):
                return False
            outcome = report["outcome"]
            promoted = outcome in ("promoted", "promoted_base")
            if promoted:
                db.execute("UPDATE buckets SET previous=active,active=? WHERE id=?",
                           (candidate, work["id"]))
            if promoted or outcome == "retained":
                db.execute("UPDATE buckets SET watermark=?,retry=0 WHERE id=?", (work["latest"], work["id"]))
            else:
                db.execute("UPDATE buckets SET retry=? WHERE id=?", (time.time() + 1800, work["id"]))
            db.execute("INSERT INTO rounds VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (candidate, work["id"], time.time(), work["active"],
                        *(report.get(k) for k in ("ntrain", "nexam", "old_hits", "hits", "wins", "losses")),
                        outcome))
            if "trials" in report:
                db.execute("INSERT INTO comparisons VALUES(?,?,?)",
                           (candidate, work["id"], compact(report["trials"])))
            return promoted

    def control(self, bucket, action):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM buckets WHERE id=?", (bucket,)).fetchone()
            if not row:
                raise ValueError("unknown bucket")
            db.execute("UPDATE buckets SET revision=revision+1 WHERE id=?", (bucket,))
            if action == "forget":
                for table in ("routes", "examples", "rounds", "comparisons"):
                    db.execute(f"DELETE FROM {table} WHERE bucket=?", (bucket,))
                db.execute("DELETE FROM buckets WHERE id=?", (bucket,))
            elif action == "rollback":
                db.execute("UPDATE buckets SET active=previous,previous=NULL WHERE id=?", (bucket,))
            else:
                db.execute("UPDATE buckets SET paused=?,retry=0 WHERE id=?", (int(action == "pause"), bucket))
        if action == "forget":
            return [row["active"], row["previous"]]
        return [row["active"]] if action == "rollback" else []

    def status(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT b.*,coalesce(sum(1-e.exam),0) AS train,coalesce(sum(e.exam),0) AS exam,
                coalesce(sum(e.exam=1 and e.seq>b.watermark),0) AS fresh_exam
                FROM buckets b LEFT JOIN examples e ON e.bucket=b.id GROUP BY b.id ORDER BY agent,job""")]

    def grade(self, route, correct):
        with self.connection() as db:
            if not db.execute("UPDATE routes SET correct=? WHERE id=? AND answer IS NOT NULL",
                              (int(correct), route)).rowcount:
                raise ValueError("no completed route")
            if not correct:
                # Invalidate in-flight snapshots and remove a known-bad label.
                db.execute("""UPDATE buckets SET revision=revision+1 WHERE id IN
                           (SELECT bucket FROM examples WHERE route=?)""", (route,))
                db.execute("DELETE FROM examples WHERE route=?", (route,))

    def weekly(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT date(created,'unixepoch','-6 days','weekday 1') AS week, bucket,
                count(*) AS tagged, sum(model!='teacher') AS local,
                sum(model!='teacher' AND correct IS NOT NULL) AS graded_local,
                sum(CASE WHEN model!='teacher' AND correct=1 THEN 1 ELSE 0 END) AS correct_local
                FROM routes GROUP BY week,bucket ORDER BY week,bucket""")]
