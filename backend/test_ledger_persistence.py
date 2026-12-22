"""Ledger durability: snapshot, verify, restore, merge, park, quarantine.

Uses an in-memory fake S3 and a temp directory — no network, never touches
the real database. Run: python3 test_ledger_persistence.py
"""
import io
import os
import sys
import shutil
import sqlite3
import tempfile

TMP = tempfile.mkdtemp(prefix="ledger_persist_")
os.environ["DB_PATH"] = os.path.join(TMP, "predictions.db")
sys.path.insert(0, ".")

import predictions.db_persistence as dp
from predictions import verdict_ledger as vl

P = F = 0


def check(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print(f"FAIL  {name}  {detail}")


class _Missing(Exception):
    response = {"Error": {"Code": "404"}}


class _Body:
    def __init__(self, data):
        self._d = data

    def iter_chunks(self, n):
        for i in range(0, len(self._d), n):
            yield self._d[i:i + n]

    def close(self):
        pass


class FakeS3:
    def __init__(self):
        self.objs, self.n, self.fail_get = {}, 0, False

    def head_object(self, Bucket, Key):
        if Key not in self.objs:
            raise _Missing()
        o = self.objs[Key]
        return {"ETag": o["etag"], "Metadata": o["meta"]}

    def get_object(self, Bucket, Key):
        if self.fail_get:
            raise RuntimeError("network down")
        if Key not in self.objs:
            raise _Missing()
        o = self.objs[Key]
        return {"ETag": o["etag"], "Body": _Body(o["data"])}

    def put_object(self, Bucket, Key, Body, Metadata=None):
        self.n += 1
        data = Body.read() if hasattr(Body, "read") else Body
        self.objs[Key] = {"data": data, "etag": f'"e{self.n}"', "meta": dict(Metadata or {})}
        return {"ETag": self.objs[Key]["etag"]}

    def copy_object(self, Bucket, Key, CopySource, **kw):
        src = CopySource["Key"] if isinstance(CopySource, dict) else CopySource.split("/", 1)[1]
        self.n += 1
        self.objs[Key] = dict(self.objs[src], etag=f'"e{self.n}"')
        return {}

    def head_bucket(self, Bucket):
        return {}

    def create_bucket(self, **kw):
        return {}


def fresh_state():
    for k, v in list(dp._state.items()):
        dp._state[k] = 0 if isinstance(v, int) and not isinstance(v, bool) else None
    dp._state.update(restore_detail="", last_backup_detail="", last_backup_ts=0.0,
                     dirty=False, timer_active=False, backups_ok=0, backups_failed=0)


def wipe_local():
    for suf in ("", "-wal", "-shm"):
        try:
            os.remove(dp.DB_PATH + suf)
        except OSError:
            pass


def rows():
    c = sqlite3.connect(dp.DB_PATH)
    try:
        return c.execute("SELECT COUNT(*) FROM verdict_ledger").fetchone()[0], \
               c.execute("SELECT COUNT(*) FROM stb_pick_ledger").fetchone()[0]
    finally:
        c.close()


DEC = {"ok": True, "action": "ACCUMULATE", "stance": "BULLISH", "conviction": 40,
       "score": 61.0, "components": {"technical": 60}}
TIM = {"ok": True, "grade": "ACCUMULATE", "engine_grade": "BUY_NOW", "timing_score": 74}

s3 = FakeS3()
dp._get_s3 = lambda: s3
dp._s3_client = s3
fresh_state()

# 1. First backup: no remote object yet
vl.record_verdict("AAA", DEC, price=100.0, date="2026-11-02")
vl.record_verdict("BBB", DEC, price=50.0, date="2026-11-02")
check("stb pick recorded", vl.record_stb_pick("AAA", {"rank": 1, "confidence": 90, "stop_loss": 88,
      "target_price": 140}, TIM, DEC, price=100.0, date="2026-11-02"))
check("stb pick duplicate ignored", not vl.record_stb_pick("AAA", {"rank": 2}, TIM, DEC, price=101.0, date="2026-11-02"))
check("stb pick needs a graded verdict", not vl.record_stb_pick("CCC", {}, TIM, {"ok": False}, price=10, date="2026-11-02"))
check("stb pick needs a graded timing read", not vl.record_stb_pick("CCC", {}, {"ok": False}, DEC, price=10, date="2026-11-02"))
check("first backup writes the main object", dp.backup_db_to_s3() is True)
main = s3.objs.get(dp.S3_KEY)
check("backup object exists", main is not None)
check("backup carries ledger-rows metadata", (main or {}).get("meta", {}).get("ledger-rows") == "3", (main or {}).get("meta"))
ok, detail = dp.verify_sqlite_file(dp.DB_PATH)
check("live db verifies", ok, detail)

# 2. Restore into an empty directory
wipe_local(); fresh_state()
check("restore succeeds", dp.restore_db_from_s3() is True, dp._state)
check("restore state", dp._state["restore"] == "restored")
check("restored rows intact", rows() == (2, 1), rows())

# 3. Scoring both ledgers from one series
chart = [{"date": f"2026-11-{d:02d}", "close": 100.0 + d} for d in range(1, 31)] + \
        [{"date": f"2026-12-{d:02d}", "close": 140.0} for d in range(1, 15)]
n = vl.score_pending("AAA", chart, as_of="2026-12-15")
# Two outcome updates plus the pick's exit settling (the series reaches its 140 target).
check("score_pending updates both ledgers", n == 3, n)
check("the pick's exit is settled at its target",
      [r for r in vl.ledger_rows("stb") if r["ticker"] == "AAA"][0].get("exit_result") == "target")
r = [x for x in vl.ledger_rows("stb") if x["ticker"] == "AAA"][0]
check("stb 7d outcome = +9%", abs(r["outcome_7"] - 9.0) < 1e-6, r)
check("stb 30d outcome = +40%", abs(r["outcome_30"] - 40.0) < 1e-6, r)
check("stb 60d still pending", r["outcome_60"] is None)
short = [{"date": "2026-11-20", "close": 500.0}, {"date": "2026-12-10", "close": 500.0}]
check("series starting after the verdict date is not used", vl.score_pending("BBB", short, as_of="2026-12-15") == 0)
split = [{"date": f"2026-11-{d:02d}", "close": 5.0} for d in range(1, 31)] + [{"date": "2026-12-05", "close": 5.5}]
vl.score_pending("BBB", split, as_of="2026-12-15")
rb = [x for x in vl.ledger_rows("verdict") if x["ticker"] == "BBB"][0]
check("split-adjusted series is scored inside itself", abs(rb["outcome_30"] - 10.0) < 1e-6, rb)
vl.record_verdict("DDD", DEC, price=100.0, date="2026-12-01")
part = [{"date": "2026-12-01", "close": 100.0}, {"date": "2026-12-08", "close": 130.0}]
check("partial bar on as_of date is not a close", vl.score_pending("DDD", part, as_of="2026-12-08") == 0)
summ = vl.stb_accuracy_summary()
check("stb summary counts", summ["ok"] and summ["total_picks"] == 1 and summ["distinct_tickers"] == 1, summ)
check("stb summary by entry call", summ["by_entry_call"]["ACCUMULATE"]["hit_rate_30d_pct"] == 100.0, summ)
check("pending tickers listed", "AAA" in vl.pending_matured_tickers(as_of="2027-06-01"))

# 4. Another writer replaced the backup: its rows are merged, never lost
check("backup after scoring", dp.backup_db_to_s3() is True)
other = os.path.join(TMP, "other.db")
shutil.copy(dp.DB_PATH, other)
c = sqlite3.connect(other)
c.execute("INSERT INTO verdict_ledger (ticker, date, action, stance, conviction, composite, components, prob_up_30, price) "
          "VALUES ('ZZZ','2026-11-03','BUY','BULLISH',50,70,'{}',60,10)")
c.commit(); c.close()
with open(other, "rb") as fh:
    s3.put_object(Bucket=dp.S3_BUCKET, Key=dp.S3_KEY, Body=fh, Metadata={"ledger-rows": "5"})
vl.record_verdict("EEE", DEC, price=20.0, date="2026-11-04")
check("backup merges the other writer's rows", dp.backup_db_to_s3() is True, dp._state["last_backup_detail"])
tickers = {x["ticker"] for x in vl.ledger_rows("verdict")}
check("merged row present locally", "ZZZ" in tickers and "EEE" in tickers, tickers)
wipe_local(); fresh_state(); dp.restore_db_from_s3()
tickers = {x["ticker"] for x in vl.ledger_rows("verdict")}
check("union survives a restore", {"AAA", "BBB", "DDD", "ZZZ", "EEE"} <= tickers, tickers)

# 5. Restore failed -> the existing backup is never overwritten
before = s3.objs[dp.S3_KEY]["etag"]
wipe_local(); fresh_state()
s3.fail_get = True
check("restore reports failure", dp.restore_db_from_s3() is False)
check("restore state failed", dp._state["restore"] == "failed", dp._state["restore"])
s3.fail_get = False
vl.record_verdict("NEW", DEC, price=5.0, date="2026-11-05")
check("backup refuses to replace an unloaded backup", dp.backup_db_to_s3() is False)
check("main backup untouched", s3.objs[dp.S3_KEY]["etag"] == before)
check("snapshot parked aside", any(k.startswith("portfolio/unrestored/") for k in s3.objs), list(s3.objs))
check("status reports parked", dp.persistence_status().get("last_backup_outcome") == "parked", dp.persistence_status())

# 6. Shrink guard
wipe_local(); fresh_state(); dp.restore_db_from_s3()
c = sqlite3.connect(dp.DB_PATH); c.execute("DELETE FROM verdict_ledger"); c.commit(); c.close()
before = s3.objs[dp.S3_KEY]["etag"]
check("backup refuses to shrink the ledger", dp.backup_db_to_s3() is False, dp._state["last_backup_detail"])
check("main backup untouched by shrink", s3.objs[dp.S3_KEY]["etag"] == before)

# 7. Corrupt backup is quarantined and may then be replaced
s3.objs[dp.S3_KEY] = {"data": b"not a database" * 100, "etag": '"bad"', "meta": {}}
wipe_local(); fresh_state()
check("corrupt backup is not restored", dp.restore_db_from_s3() is False)
check("corrupt backup quarantined", dp._state["restore"] == "corrupt_quarantined"
      and any(k.startswith("portfolio/quarantine/") for k in s3.objs), (dp._state["restore"], list(s3.objs)))
vl.record_verdict("AFTER", DEC, price=5.0, date="2026-11-06")
check("healthy snapshot replaces the corrupt object", dp.backup_db_to_s3() is True, dp._state["last_backup_detail"])
check("no temp files left", not [f for f in os.listdir(TMP) if f.endswith(".tmp")], os.listdir(TMP))

# 8. request/flush never raise
dp.request_backup("test")
check("flush runs", dp.flush_backup() in (True, False, None))

shutil.rmtree(TMP, ignore_errors=True)
print("=" * 60)
print(f"RESULT: {P} passed, {F} failed")
print("=" * 60)
sys.exit(1 if F else 0)
