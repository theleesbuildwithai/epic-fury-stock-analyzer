"""
Database Persistence — S3 backup/restore for the SQLite database.

App Runner uses ephemeral storage, so the SQLite file is wiped on every deploy
and restart. Everything that must outlive an instance — the verdict ledger, the
Symbols-to-Buy pick ledger, the day-pinned analysis cache, portfolio state —
lives in that one file, so this module is the only thing standing between a
restart and losing the system's entire track record.

Guarantees (each one closes a way the ledger used to be losable):

  1. CONSISTENT SNAPSHOTS. A backup is a transactionally consistent copy taken
     through SQLite itself (VACUUM INTO / the online backup API), never a raw
     upload of the live file. The database runs in WAL mode, so the live file
     alone can be missing every row that has not been checkpointed yet.

  2. VERIFIED BOTH WAYS. A snapshot is integrity-checked before it is uploaded
     and a download is integrity-checked before it replaces the local file. A
     torn or corrupt file is never promoted.

  3. A GOOD BACKUP IS NEVER DESTROYED. If the startup restore failed, the local
     database is an empty shell; uploading it over the real backup would erase
     everything. In that state snapshots are parked under a side key instead.

  4. NOTHING IS LOST TO A SECOND WRITER. During a deploy the outgoing instance
     keeps recording after the incoming one has restored. Before overwriting a
     backup this instance did not write, its ledger rows are merged in first.

  5. BACKUPS FOLLOW WRITES. request_backup() schedules a debounced background
     backup whenever a ledger row is written, instead of relying on some
     unrelated code path to happen to run one.
"""

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from urllib.parse import quote

logger = logging.getLogger(__name__)

# S3 configuration
S3_BUCKET = os.environ.get("DB_BACKUP_BUCKET", "epic-fury-portfolio-db")
S3_KEY = "portfolio/predictions.db"
DB_PATH = os.environ.get("DB_PATH", "predictions.db")

# Tables whose rows are the system's track record. They are append-mostly and
# keyed UNIQUE(ticker, date), which is what makes a row-level merge safe.
LEDGER_TABLES = ("verdict_ledger", "stb_pick_ledger", "news_ledger", "market_ledger")

BACKUP_DEBOUNCE_SECONDS = 45      # let a burst of writes settle into one upload
MIN_BACKUP_INTERVAL_SECONDS = 300  # floor between automatic backups

_STARTED_AT = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")

_s3_client = None
_backup_lock = threading.RLock()   # one snapshot/upload at a time
_sched_lock = threading.Lock()     # guards the debounce bookkeeping

_state = {
    # restored | no_backup | s3_unavailable | failed | corrupt_quarantined | None
    "restore": None,
    "restore_detail": "",
    "restored_ledger_rows": None,
    # ETag of the backup object this instance last read or wrote. None means
    # this instance has never been in sync with whatever is in S3.
    "synced_etag": None,
    "last_backup_at": None,
    "last_backup_ok": None,
    "last_backup_detail": "",
    "last_backup_ledger_rows": None,
    "last_backup_key": None,
    "last_backup_outcome": None,   # ok | parked | error
    "last_backup_ts": 0.0,
    # ETag of a backup object that was proven unreadable and copied aside.
    # That exact object may be replaced; anything else is a real backup.
    "unreadable_etag": None,
    "backups_ok": 0,
    "backups_failed": 0,
    "dirty": False,
    "timer_active": False,
}


def _get_s3():
    """Get or create S3 client."""
    global _s3_client
    if _s3_client is None:
        try:
            import boto3
            _s3_client = boto3.client("s3", region_name="us-east-1")
        except Exception as e:
            logger.warning(f"Could not create S3 client: {e}")
            return None
    return _s3_client


def _rm(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _err_code(exc):
    try:
        return str(getattr(exc, "response", {}).get("Error", {}).get("Code", "") or "")
    except Exception:
        return ""


def _is_missing(exc):
    """True when an S3 error means "that object/bucket does not exist"."""
    if _err_code(exc) in ("404", "NoSuchKey", "NoSuchBucket", "NotFound"):
        return True
    return type(exc).__name__ in ("NoSuchKey", "NoSuchBucket")


def _immutable_uri(path):
    # immutable=1: read the file exactly as it is, without creating -wal/-shm
    # side files. Required for a WAL-mode database copied without its WAL.
    return "file:" + quote(os.path.abspath(path)) + "?immutable=1"


def verify_sqlite_file(path):
    """(ok, detail) — a file is accepted only if it is a healthy SQLite database.

    Checks the 16-byte header and runs PRAGMA quick_check. Never raises.
    """
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 100:
            return False, "missing_or_truncated"
        with open(path, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return False, "not_a_sqlite_database"
        conn = sqlite3.connect(_immutable_uri(path), uri=True, timeout=30)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
        finally:
            conn.close()
        if not row or str(row[0]).lower() != "ok":
            return False, f"quick_check: {row[0] if row else 'no result'}"
        return True, "ok"
    except Exception as e:
        return False, f"verify_error: {str(e)[:120]}"


def count_ledger_rows(path):
    """Total rows across the ledger tables of a database FILE, or None.

    A missing table counts as zero. None only when the file cannot be read.
    """
    try:
        conn = sqlite3.connect(_immutable_uri(path), uri=True, timeout=30)
    except Exception:
        return None
    try:
        total = 0
        have = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for tbl in LEDGER_TABLES:
            if tbl in have:
                total += int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        return total
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _live_ledger_rows():
    """Ledger rows in the live database (normal connection), or None."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=30)
    except Exception:
        return None
    try:
        total = 0
        have = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for tbl in LEDGER_TABLES:
            if tbl in have:
                total += int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        return total
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _snapshot(dst):
    """Write a transactionally consistent copy of the live database to `dst`.

    VACUUM INTO produces a compact, self-contained file that includes every
    committed row regardless of WAL checkpoint state. The online backup API is
    the fallback for an SQLite build without VACUUM INTO. Raises on failure.
    """
    _rm(dst)
    src = sqlite3.connect(DB_PATH, timeout=120)
    try:
        src.execute("PRAGMA busy_timeout=120000")
        try:
            src.execute("VACUUM INTO ?", (dst,))
        except sqlite3.Error:
            _rm(dst)
            out = sqlite3.connect(dst, timeout=120)
            try:
                src.backup(out)
            finally:
                out.close()
    finally:
        src.close()


def _download(s3, key, dst):
    """Stream one object version to `dst`. Returns its ETag. Raises on error."""
    _rm(dst)
    resp = s3.get_object(Bucket=S3_BUCKET, Key=key)
    etag = resp.get("ETag")
    body = resp["Body"]
    with open(dst, "wb") as fh:
        for chunk in body.iter_chunks(1024 * 1024):
            if chunk:
                fh.write(chunk)
    try:
        body.close()
    except Exception:
        pass
    return etag


def _remote_head(s3, key=S3_KEY):
    """{"exists": True|False|None, "etag": str|None, "rows": int|None}.

    exists is None when S3 could not be asked (unknown, not "missing").
    """
    try:
        h = s3.head_object(Bucket=S3_BUCKET, Key=key)
    except Exception as e:
        if _is_missing(e):
            return {"exists": False, "etag": None, "rows": None}
        return {"exists": None, "etag": None, "rows": None}
    rows = None
    try:
        raw = (h.get("Metadata") or {}).get("ledger-rows")
        if raw is not None and int(raw) >= 0:
            rows = int(raw)
    except (TypeError, ValueError):
        rows = None
    return {"exists": True, "etag": h.get("ETag"), "rows": rows}


def _put(s3, key, path, ledger_rows):
    """Upload a verified snapshot. Returns the new object's ETag."""
    meta = {"snapshot-utc": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "instance-started": _STARTED_AT}
    if ledger_rows is not None:
        meta["ledger-rows"] = str(int(ledger_rows))
    with open(path, "rb") as fh:
        resp = s3.put_object(Bucket=S3_BUCKET, Key=key, Body=fh, Metadata=meta)
    return (resp or {}).get("ETag")


def merge_ledgers_from(path):
    """Merge the ledger rows of the database file at `path` into the live DB.

    Rows the live database lacks are inserted; for rows both hold, outcomes the
    live row is still missing are filled from the other copy. Existing live
    values are never overwritten, so the merge is safe to repeat. Only columns
    present in both copies are touched. Returns the number of rows inserted;
    raises on failure (the caller then refuses to overwrite the backup).
    """
    inserted = 0
    # URI-enabled connection: ATTACH only honours a file: URI (and therefore
    # immutable=1) on one. Without it SQLite would quietly create an empty
    # database named after the URI and the merge would "succeed" with nothing.
    conn = sqlite3.connect("file:" + quote(os.path.abspath(DB_PATH)),
                           uri=True, timeout=120)
    conn.execute("PRAGMA busy_timeout=120000")
    try:
        conn.execute("ATTACH DATABASE ? AS other", (_immutable_uri(path),))
    except Exception:
        conn.close()
        raise
    try:
        theirs = {r[0] for r in conn.execute(
            "SELECT name FROM other.sqlite_master WHERE type='table'")}
        if not theirs:
            raise RuntimeError("the other database holds no tables — nothing was read")
        ours = {r[0] for r in conn.execute(
            "SELECT name FROM main.sqlite_master WHERE type='table'")}
        with conn:
            for tbl in LEDGER_TABLES:
                if tbl not in theirs:
                    continue
                if tbl not in ours:
                    # Recreate the table exactly as the other copy defines it.
                    ddl = conn.execute(
                        "SELECT sql FROM other.sqlite_master "
                        "WHERE type='table' AND name=?", (tbl,)).fetchone()
                    if not ddl or not ddl[0]:
                        continue
                    conn.execute(ddl[0])
                cols_o = [r[1] for r in conn.execute(f"PRAGMA other.table_info({tbl})")]
                cols_m = [r[1] for r in conn.execute(f"PRAGMA main.table_info({tbl})")]
                shared = [c for c in cols_m if c in cols_o and c != "id"]
                if "ticker" not in shared or "date" not in shared:
                    continue
                col_list = ", ".join(shared)
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO main.{tbl} ({col_list}) "
                    f"SELECT {col_list} FROM other.{tbl}")
                inserted += max(0, cur.rowcount or 0)
                fill = [c for c in shared
                        if c.startswith("outcome_") or c == "scored_at"]
                for c in fill:
                    conn.execute(
                        f"UPDATE main.{tbl} SET {c} = ("
                        f"  SELECT o.{c} FROM other.{tbl} o"
                        f"  WHERE o.ticker = main.{tbl}.ticker AND o.date = main.{tbl}.date)"
                        f" WHERE {c} IS NULL AND EXISTS ("
                        f"  SELECT 1 FROM other.{tbl} o"
                        f"  WHERE o.ticker = main.{tbl}.ticker AND o.date = main.{tbl}.date"
                        f"    AND o.{c} IS NOT NULL)")
        return inserted
    finally:
        try:
            conn.execute("DETACH DATABASE other")
        except Exception:
            pass
        conn.close()


def restore_db_from_s3():
    """Restore the SQLite database from S3 on startup.

    The backup is downloaded to a temporary file, integrity-checked, and only
    then moved into place. Returns True when a verified backup was restored.
    Sets the restore state that later decides whether backups may overwrite:
      restored             verified backup is now the local database
      no_backup            nothing in S3 yet — first run, start fresh
      s3_unavailable       no S3 client — local-only operation
      corrupt_quarantined  the backup itself was unreadable and has been copied
                           aside; starting fresh is the only option
      failed               the backup exists but could not be loaded — it must
                           NOT be overwritten by this instance
    """
    s3 = _get_s3()
    if not s3:
        logger.info("S3 not available — starting with local DB")
        _state.update(restore="s3_unavailable", restore_detail="no S3 client")
        return False

    tmp = DB_PATH + ".restore.tmp"
    last_detail = ""
    verify_failures = 0
    etag = None
    try:
        for attempt in range(3):
            try:
                logger.info(f"Restoring database from s3://{S3_BUCKET}/{S3_KEY} "
                            f"(attempt {attempt + 1})")
                etag = _download(s3, S3_KEY, tmp)
            except Exception as e:
                if _is_missing(e):
                    logger.info("No S3 backup found — starting fresh (first run)")
                    _state.update(restore="no_backup", restore_detail="no backup object")
                    return False
                last_detail = f"download: {str(e)[:160]}"
                logger.warning(f"Could not download backup: {e}")
                time.sleep(1 + 2 * attempt)
                continue

            ok, detail = verify_sqlite_file(tmp)
            if not ok:
                verify_failures += 1
                last_detail = f"verify: {detail}"
                logger.warning(f"Downloaded backup failed verification ({detail})")
                time.sleep(1 + 2 * attempt)
                continue

            rows = count_ledger_rows(tmp)
            # A WAL or shared-memory file left beside the old database would be
            # replayed into the restored one — remove them before the swap.
            _rm(DB_PATH + "-wal")
            _rm(DB_PATH + "-shm")
            os.replace(tmp, DB_PATH)
            _state.update(restore="restored", restore_detail="ok",
                          restored_ledger_rows=rows, synced_etag=etag)
            logger.info(f"Database restored from S3 ({os.path.getsize(DB_PATH):,} bytes, "
                        f"{rows} ledger rows)")
            return True

        if verify_failures >= 3:
            # Three separate downloads all failed the integrity check: the
            # backup object itself is damaged. Keep a copy for forensics so the
            # next healthy backup may take its place.
            qkey = f"portfolio/quarantine/predictions-{_STARTED_AT}.db"
            try:
                s3.copy_object(Bucket=S3_BUCKET, Key=qkey,
                               CopySource={"Bucket": S3_BUCKET, "Key": S3_KEY})
                _state.update(restore="corrupt_quarantined",
                              restore_detail=f"{last_detail}; copy kept at {qkey}",
                              unreadable_etag=etag)
                logger.error(f"S3 backup is corrupt ({last_detail}) — copied to {qkey}; "
                             f"starting fresh")
                return False
            except Exception as qe:
                last_detail += f"; quarantine copy failed: {str(qe)[:120]}"

        _state.update(restore="failed", restore_detail=last_detail)
        logger.error(f"S3 RESTORE FAILED ({last_detail}). Starting with an empty local "
                     f"database; the existing backup will NOT be overwritten.")
        return False
    finally:
        _rm(tmp)


def _overwrite_guard(s3, snapshot_rows):
    """Decide whether the main backup object may be replaced.

    Returns (allowed, reason, resnapshot). `resnapshot` is True when ledger
    rows were merged into the live database and the snapshot must be retaken.
    """
    if _state["restore"] == "failed":
        return False, ("startup restore failed — the existing backup was never "
                       "loaded, so it must not be replaced"), False

    head = _remote_head(s3)
    if head["exists"] is False:
        return True, "", False
    if head["exists"] is None:
        # S3 could not be asked. With a completed restore this instance is the
        # backup's lineage, so proceed; otherwise stay conservative.
        if _state["synced_etag"] is not None:
            return True, "", False
        return False, "backup object state unknown and never synced", False

    if head["etag"] is not None and head["etag"] == _state.get("unreadable_etag"):
        # The object in place is the one proven corrupt at startup; a copy was
        # kept in quarantine, so a healthy snapshot may take its place.
        return True, "", False

    if head["etag"] != _state["synced_etag"]:
        # Another writer (typically the outgoing instance during a deploy)
        # replaced the backup after this instance last read or wrote it.
        tmp = DB_PATH + ".merge.tmp"
        try:
            etag = _download(s3, S3_KEY, tmp)
            ok, detail = verify_sqlite_file(tmp)
            if not ok:
                return False, f"backup changed underneath us and is unreadable ({detail})", False
            added = merge_ledgers_from(tmp)
            _state["synced_etag"] = etag
            logger.warning(f"S3 backup was replaced by another writer — merged "
                           f"{added} ledger row(s) from it before overwriting")
            return True, "", True
        except Exception as e:
            return False, f"could not merge the newer backup: {str(e)[:160]}", False
        finally:
            _rm(tmp)

    if (head["rows"] is not None and snapshot_rows is not None
            and snapshot_rows < head["rows"]):
        return False, (f"local database holds {snapshot_rows} ledger rows but the "
                       f"backup holds {head['rows']} — refusing to shrink it"), False
    return True, "", False


def backup_db_to_s3(force=False):
    """Backup the SQLite database to S3.

    Takes a consistent snapshot, verifies it, and uploads it. When replacing
    the main backup would lose data (see _overwrite_guard) the snapshot is
    parked under a side key instead and False is returned. `force=True` skips
    the guard — for an operator who has decided the local copy is the truth.

    Returns True only when the MAIN backup object was updated.
    """
    s3 = _get_s3()
    if not s3:
        logger.debug("S3 not available — skipping backup")
        return False
    if not os.path.exists(DB_PATH):
        logger.debug("No local DB to backup")
        return False

    tmp = DB_PATH + ".backup.tmp"
    with _backup_lock:
        try:
            _snapshot(tmp)
            ok, detail = verify_sqlite_file(tmp)
            if not ok:
                raise RuntimeError(f"snapshot failed verification: {detail}")
            rows = count_ledger_rows(tmp)

            key = S3_KEY
            blocked = ""
            if not force:
                allowed, blocked, resnapshot = _overwrite_guard(s3, rows)
                if allowed and resnapshot:
                    _snapshot(tmp)
                    ok, detail = verify_sqlite_file(tmp)
                    if not ok:
                        raise RuntimeError(f"snapshot failed verification: {detail}")
                    rows = count_ledger_rows(tmp)
                if not allowed:
                    key = f"portfolio/unrestored/predictions-{_STARTED_AT}.db"

            _ensure_bucket(s3)
            size = os.path.getsize(tmp)
            etag = _put(s3, key, tmp, rows)
            now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            main = key == S3_KEY
            if main:
                _state["synced_etag"] = etag
                _state["backups_ok"] += 1
                logger.info(f"Database backed up to s3://{S3_BUCKET}/{key} "
                            f"({size:,} bytes, {rows} ledger rows)")
            else:
                _state["backups_failed"] += 1
                logger.error(f"BACKUP WITHHELD from s3://{S3_BUCKET}/{S3_KEY}: {blocked}. "
                             f"Snapshot parked at {key} ({size:,} bytes, {rows} ledger rows).")
            _state.update(last_backup_at=now, last_backup_ok=main,
                          last_backup_detail=("ok" if main else f"parked: {blocked}"),
                          last_backup_outcome=("ok" if main else "parked"),
                          last_backup_ledger_rows=rows, last_backup_key=key,
                          last_backup_ts=time.time())
            return main
        except Exception as e:
            _state["backups_failed"] += 1
            _state.update(last_backup_at=datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                          last_backup_ok=False,
                          last_backup_detail=f"error: {str(e)[:200]}",
                          last_backup_outcome="error",
                          last_backup_ts=time.time())
            logger.warning(f"Could not backup to S3: {e}")
            return False
        finally:
            _rm(tmp)


def request_backup(reason=""):
    """Mark the database dirty and schedule one debounced background backup.

    Cheap and non-blocking — call it after any write that must survive a
    restart. Bursts collapse into a single upload, and uploads are spaced at
    least MIN_BACKUP_INTERVAL_SECONDS apart. Never raises.
    """
    try:
        with _sched_lock:
            _state["dirty"] = True
            if _state["timer_active"]:
                return
            _state["timer_active"] = True
        threading.Thread(target=_debounced_backup, name="db-backup",
                         daemon=True).start()
    except Exception as e:  # pragma: no cover
        logger.debug(f"request_backup failed (non-fatal): {e}")


def _debounced_backup():
    rearm = False
    try:
        since = time.time() - float(_state.get("last_backup_ts") or 0.0)
        wait = max(BACKUP_DEBOUNCE_SECONDS, MIN_BACKUP_INTERVAL_SECONDS - since)
        time.sleep(max(0.0, wait))
        with _sched_lock:
            # Cleared BEFORE the snapshot: a write landing during the upload
            # re-arms the flag and gets its own backup.
            _state["dirty"] = False
        if not backup_db_to_s3() and _state.get("last_backup_outcome") == "error":
            # A failed upload (not a deliberate park) leaves work outstanding;
            # the re-arm below retries after the minimum interval.
            with _sched_lock:
                _state["dirty"] = True
    except Exception as e:  # pragma: no cover
        logger.debug(f"debounced backup failed (non-fatal): {e}")
    finally:
        with _sched_lock:
            _state["timer_active"] = False
            rearm = bool(_state["dirty"])
    if rearm:
        request_backup("rearm")


def flush_backup():
    """Back up now if anything is outstanding. For shutdown / periodic ticks.

    Returns True when a backup ran and updated the main object, False when it
    failed or was withheld, None when there was nothing to flush.
    """
    with _sched_lock:
        if not _state["dirty"]:
            return None
        _state["dirty"] = False
    ok = backup_db_to_s3()
    if not ok and _state.get("last_backup_outcome") == "error":
        with _sched_lock:
            _state["dirty"] = True
    return ok


def persistence_status():
    """Read-only view of restore/backup health for /api/system-health."""
    out = {k: _state.get(k) for k in (
        "restore", "restore_detail", "restored_ledger_rows", "last_backup_at",
        "last_backup_ok", "last_backup_detail", "last_backup_ledger_rows",
        "last_backup_key", "last_backup_outcome", "backups_ok", "backups_failed",
        "dirty")}
    out["live_ledger_rows"] = _live_ledger_rows()
    out["bucket"] = S3_BUCKET
    out["key"] = S3_KEY
    # True when this instance is refusing to replace the main backup because
    # it never managed to load it (snapshots are parked under a side key).
    out["overwrite_blocked"] = _state.get("restore") == "failed"
    return out


def _ensure_bucket(s3):
    """Create the S3 bucket if it doesn't exist."""
    try:
        s3.head_bucket(Bucket=S3_BUCKET)
    except Exception:
        try:
            # us-east-1 is the default — do NOT pass LocationConstraint
            # (AWS throws IllegalLocationConstraintException for us-east-1)
            s3.create_bucket(Bucket=S3_BUCKET)
            logger.info(f"Created S3 bucket: {S3_BUCKET}")
        except Exception as e:
            # Bucket might already exist or we don't have permissions
            # That's OK — the upload will tell us if there's a real problem
            logger.debug(f"Could not create bucket (may already exist): {e}")
