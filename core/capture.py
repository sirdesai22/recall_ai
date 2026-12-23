import mss, time, sqlite3, threading
from PIL import Image
import objc
from AppKit import NSWorkspace
import Quartz
import Vision
import lancedb
from ocr import clean_text, chunk_text
from blocklist import is_sensitive
from models import embed, EMBED_DIM
from compress import ensure_summaries_table, ensure_summaries_lancedb, write_lock

DB_PATH = "frames.db"
LANCEDB_PATH = "lancedb"
INTERVAL = 5
HASH_THRESHOLD = 8


def active_window():
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return "", ""
    pid = app.processIdentifier()
    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    title = next((w["kCGWindowName"] for w in windows
                  if w["kCGWindowOwnerPID"] == pid and w["kCGWindowLayer"] == 0 and w.get("kCGWindowName")), "")
    return app.localizedName() or "", title


def dhash(img):
    small = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = small.tobytes()
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col + 1] > px[row * 9 + col])
    return bits


def hash_distance(a, b):
    return (a ^ b).bit_count()


def ocr(shot):
    w, h = shot.size
    provider = Quartz.CGDataProviderCreateWithData(None, shot.bgra, len(shot.bgra), None)
    image = Quartz.CGImageCreate(
        w, h, 8, 32, w * 4, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGBitmapByteOrder32Little | Quartz.kCGImageAlphaNoneSkipFirst,
        provider, None, False, Quartz.kCGRenderingIntentDefault,
    )
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(image, None)
    ok, err = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError(f"vision OCR failed: {err}")
    return "\n".join(o.topCandidates_(1)[0].string() for o in request.results() or [])


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS frames (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            app_name TEXT,
            window_title TEXT,
            raw_text TEXT,
            frame_path TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_frames_timestamp ON frames(timestamp)")
    conn.commit()
    return conn


def chunk_rows(frame_id, ts, app_name, win_title, raw_text):
    cleaned = clean_text(raw_text or "")
    if not cleaned:
        return []
    chunks = chunk_text(cleaned)
    return [
        {"vector": vector, "chunk_text": chunk, "frame_id": frame_id,
         "timestamp": ts, "app_name": app_name, "window_title": win_title}
        for chunk, vector in zip(chunks, embed(chunks))
    ]


def create_chunks_table(db):
    tbl = db.create_table("chunks", [
        {"vector": [0.0] * EMBED_DIM, "chunk_text": "", "frame_id": 0,
         "timestamp": 0.0, "app_name": "", "window_title": ""}
    ], mode="overwrite")
    tbl.delete("frame_id >= 0")
    return tbl


def column(tbl, name):
    return set(tbl.search().select([name]).limit(None).to_arrow()[name].to_pylist())


def init_vector_store():
    db = lancedb.connect(LANCEDB_PATH)
    with write_lock:
        if "chunks" in db.list_tables().tables:
            tbl = db.open_table("chunks")
            if tbl.schema.field("vector").type.list_size == EMBED_DIM:
                return db, tbl
            print(f"[sync] vectors are not {EMBED_DIM}-d; re-embedding everything from {DB_PATH}", flush=True)
            if "summaries" in db.list_tables().tables:
                db.drop_table("summaries")
        return db, create_chunks_table(db)


def sync_vectors(conn, db, batch=200):
    """Make LanceDB match frames.db: embed rows that have no vectors, drop vectors whose rows are gone."""
    ensure_summaries_table(conn)
    ensure_summaries_lancedb(db)

    # Tables are opened inside the lock: a LanceDB handle does not see rows other handles add later.
    with write_lock:
        chunks = db.open_table("chunks")
        frame_ids = {r[0] for r in conn.execute("SELECT id FROM frames")}
        indexed = column(chunks, "frame_id")
        orphans = indexed - frame_ids
        if orphans:
            chunks.delete(f"frame_id IN ({','.join(map(str, orphans))})")
    missing = sorted(frame_ids - indexed)
    print(f"[sync] {len(missing)} frames to embed, {len(orphans)} stale frames dropped", flush=True)
    for i in range(0, len(missing), batch):
        ids = missing[i:i + batch]
        with write_lock:
            frames = conn.execute(
                f"SELECT id, timestamp, app_name, window_title, raw_text FROM frames WHERE id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
            rows = [row for frame in frames for row in chunk_rows(*frame)]
            if rows:
                db.open_table("chunks").add(rows)

    with write_lock:
        summaries_tbl = db.open_table("summaries")
        summaries = conn.execute("SELECT start_timestamp, app_name, summary_text FROM summaries").fetchall()
        indexed = column(summaries_tbl, "timestamp")
        stale = indexed - {s[0] for s in summaries}
        for ts in stale:
            summaries_tbl.delete(f"timestamp = {ts!r}")
        todo = [s for s in summaries if s[0] not in indexed]
        if todo:
            summaries_tbl.add([
                {"vector": vector, "chunk_text": text, "frame_id": None, "timestamp": ts,
                 "app_name": app, "window_title": "", "is_summary": True}
                for (ts, app, text), vector in zip(todo, embed([s[2] for s in todo]))
            ])
    print(f"[sync] done: {len(todo)} summaries embedded, {len(stale)} stale summaries dropped", flush=True)


def run_sync():
    try:
        sync_vectors(sqlite3.connect(DB_PATH), lancedb.connect(LANCEDB_PATH))
    except Exception as e:
        print(f"[sync] error (will retry on next start): {e}", flush=True)


class CaptureEngine:
    def __init__(self):
        self._running = False
        self._paused = threading.Event()
        self._paused.set()
        self._thread = None
        self._sensitive_reason = None
        self._prev_hash = None

    @property
    def paused(self):
        return not self._paused.is_set()

    @property
    def sensitive_reason(self):
        return self._sensitive_reason

    def start(self):
        if self._running:
            return
        self._running = True
        self._paused.set()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        self._paused.set()
        self._thread = None

    def pause(self):
        self._paused.clear()

    def resume(self):
        self._paused.set()

    def _tick(self, sct, conn, vec_tbl):
        app_name, win_title = active_window()
        reason = is_sensitive(app_name, win_title)
        if reason:
            print(f"blocked: {reason}", flush=True)
            self._sensitive_reason = reason
            return
        self._sensitive_reason = None

        shot = sct.grab(sct.monitors[0])
        h = dhash(Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX"))

        if self._prev_hash is not None:
            dist = hash_distance(h, self._prev_hash)
            print(f"distance: {dist}", flush=True)
            if dist <= HASH_THRESHOLD:
                return

        ts = time.time()
        raw_text = ocr(shot)
        rows = chunk_rows(None, ts, app_name, win_title, raw_text)
        with write_lock:
            frame_id = conn.execute(
                "INSERT INTO frames (timestamp, app_name, window_title, raw_text) VALUES (?, ?, ?, ?)",
                (ts, app_name, win_title, raw_text),
            ).lastrowid
            conn.commit()
            if rows:
                vec_tbl.add([{**row, "frame_id": frame_id} for row in rows])
        print(f"embedded {len(rows)} chunks from frame {frame_id}", flush=True)

        self._prev_hash = h

    def _loop(self):
        conn = init_db()
        vec_db, vec_tbl = init_vector_store()
        threading.Thread(target=run_sync, daemon=True).start()
        self._prev_hash = None

        with mss.MSS() as sct:
            while self._running:
                self._paused.wait()
                started = time.monotonic()
                try:
                    with objc.autorelease_pool():
                        self._tick(sct, conn, vec_tbl)
                except Exception as e:
                    print(f"[capture] error: {e}", flush=True)
                time.sleep(max(0.0, INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    engine = CaptureEngine()
    engine.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        engine.stop()
        print("stopped", flush=True)
