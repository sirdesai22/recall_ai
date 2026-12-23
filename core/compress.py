import os, sqlite3, datetime, threading, lancedb
from models import embed, chat, EMBED_DIM

DB_PATH = "frames.db"
LANCEDB_PATH = "lancedb"
SESSION_GAP = 300
MIN_FRAMES = 3
SUMMARY_WORD_CAP = 3000
TAIL_WORDS = 1000

# Held around every write that must keep frames.db and LanceDB in step.
write_lock = threading.Lock()


def group_into_sessions(rows):
    if not rows:
        return []
    sessions = []
    current = [rows[0]]
    for row in rows[1:]:
        gap = row["timestamp"] - current[-1]["timestamp"]
        if gap > SESSION_GAP or row["app_name"] != current[-1]["app_name"]:
            sessions.append(current)
            current = [row]
        else:
            current.append(row)
    sessions.append(current)
    return sessions


def heuristic_summary(session):
    titles = []
    seen = set()
    for r in session:
        t = (r.get("window_title") or "").strip()
        if t and t not in seen:
            seen.add(t)
            titles.append(t)
    base = f"{session[0]['app_name']} session ({len(session)} frames)"
    return f"{base}: {titles[0]}" if titles else base


def summarise_session(session):
    words = []
    for row in session:
        words.extend(row["raw_text"].split())
    if len(words) > SUMMARY_WORD_CAP:
        words = words[:TAIL_WORDS] + words[-(TAIL_WORDS):]
    text = " ".join(words)

    prompt = (
        "Summarise what the user was doing in 2-3 factual sentences. "
        "Include the app, the content/task, and specifics. "
        'Not "browsing the web" — "reading a GitHub PR about rate limiting in Go".\n\n'
        f"App: {session[0]['app_name']}\n"
        f"Screen content:\n{text}"
    )

    return chat([{"role": "user", "content": prompt}])


def ensure_summaries_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_timestamp REAL NOT NULL,
            end_timestamp REAL NOT NULL,
            app_name TEXT,
            summary_text TEXT,
            frame_count INTEGER
        )
    """)
    conn.commit()


def ensure_summaries_lancedb(db):
    try:
        tbl = db.open_table("summaries")
    except Exception:
        tbl = db.create_table("summaries", [
            {"vector": [0.0] * EMBED_DIM, "chunk_text": "", "frame_id": 0,
             "timestamp": 0.0, "app_name": "", "window_title": "",
             "is_summary": True}
        ], mode="overwrite")
        tbl.delete("frame_id >= 0")


def run_compression():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    ensure_summaries_table(conn)

    vec_db = lancedb.connect(LANCEDB_PATH)
    ensure_summaries_lancedb(vec_db)

    cutoff = datetime.datetime.now() - datetime.timedelta(days=30)
    rows = conn.execute(
        "SELECT * FROM frames WHERE timestamp < ? ORDER BY timestamp",
        (cutoff.timestamp(),),
    ).fetchall()

    if not rows:
        print(f"[compress] no frames older than 30 days", flush=True)
        return

    sessions = group_into_sessions([dict(r) for r in rows])
    print(f"[compress] {len(sessions)} sessions in {len(rows)} old frames", flush=True)

    for session in sessions:
        if len(session) >= MIN_FRAMES:
            summary = summarise_session(session)
        else:
            summary = heuristic_summary(session)
        start_ts = session[0]["timestamp"]
        end_ts = session[-1]["timestamp"]
        app_name = session[0]["app_name"]
        frame_paths = [r["frame_path"] for r in session if r.get("frame_path")]
        frame_ids = [r["id"] for r in session]

        embedding = embed([summary])[0]
        placeholders = ",".join("?" for _ in frame_ids)
        with write_lock:
            deleted = conn.execute(f"DELETE FROM frames WHERE id IN ({placeholders})", frame_ids).rowcount
            if deleted != len(frame_ids):
                conn.rollback()
                print(f"[compress] skipped a {app_name} session: some of its frames were purged meanwhile", flush=True)
                continue
            summary_id = conn.execute(
                "INSERT INTO summaries (start_timestamp, end_timestamp, app_name, summary_text, frame_count) "
                "VALUES (?, ?, ?, ?, ?)",
                (start_ts, end_ts, app_name, summary, len(session)),
            ).lastrowid
            conn.commit()
            vec_db.open_table("summaries").add([{
                "vector": embedding,
                "chunk_text": summary,
                "frame_id": None,
                "timestamp": start_ts,
                "app_name": app_name,
                "window_title": "",
                "is_summary": True,
            }])
            vec_db.open_table("chunks").delete(f"frame_id IN ({','.join(str(f) for f in frame_ids)})")
        delete_frame_files(frame_paths)

        print(f"[compress] summarised session: {app_name} ({len(session)} frames) → summary_id={summary_id}", flush=True)

    conn.close()
    print(f"[compress] done — {len(sessions)} sessions compressed", flush=True)


def optimize_vector_store():
    db = lancedb.connect(LANCEDB_PATH)
    for name in db.list_tables().tables:
        tbl = db.open_table(name)
        if tbl.count_rows() == 0:
            continue
        if not any(idx.columns == ["timestamp"] for idx in tbl.list_indices()):
            tbl.create_scalar_index("timestamp")
        tbl.optimize(cleanup_older_than=datetime.timedelta(days=1))
        print(f"[optimize] {name}: {tbl.count_rows()} rows, {len(tbl.list_versions())} versions kept", flush=True)


def delete_frame_files(frame_paths):
    for p in frame_paths:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"[cleanup] could not remove {p}: {e}", flush=True)


def purge_range(start_ts, end_ts):
    conn = sqlite3.connect(DB_PATH)
    ensure_summaries_table(conn)
    vec_db = lancedb.connect(LANCEDB_PATH)
    ensure_summaries_lancedb(vec_db)

    with write_lock:
        frames = conn.execute(
            "SELECT id, frame_path FROM frames WHERE timestamp >= ? AND timestamp <= ?",
            (start_ts, end_ts),
        ).fetchall()
        frame_ids = [f[0] for f in frames]
        frame_paths = [f[1] for f in frames if f[1]]
        # a summary overlaps the range if its session [start, end] intersects [start_ts, end_ts]
        summaries = conn.execute(
            "SELECT id, start_timestamp FROM summaries WHERE start_timestamp <= ? AND end_timestamp >= ?",
            (end_ts, start_ts),
        ).fetchall()

        conn.executemany("DELETE FROM frames WHERE id = ?", [(i,) for i in frame_ids])
        conn.executemany("DELETE FROM summaries WHERE id = ?", [(s[0],) for s in summaries])
        conn.commit()
        # by time range, not by id, so a retry also clears vectors left by a failed earlier purge
        vec_db.open_table("chunks").delete(f"timestamp >= {start_ts!r} AND timestamp <= {end_ts!r}")
        for _, s in summaries:
            vec_db.open_table("summaries").delete(f"timestamp >= {s - 0.001} AND timestamp <= {s + 0.001}")
    conn.close()
    delete_frame_files(frame_paths)
    n_summaries = len(summaries)
    print(f"[purge] deleted {len(frame_ids)} frames, {len(frame_paths)} images, {n_summaries} summaries", flush=True)
