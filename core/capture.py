import mss, time, sqlite3, threading
from PIL import Image
from AppKit import NSWorkspace
import Quartz
import Vision
import lancedb
from ocr import clean_text, chunk_text
from blocklist import is_sensitive
from models import embed, EMBED_DIM
from compress import ensure_summaries_table, ensure_summaries_lancedb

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


def reembed(conn, db):
    print(f"[reembed] vectors are not {EMBED_DIM}-d; rebuilding them from {DB_PATH}", flush=True)
    if "summaries" in db.list_tables().tables:
        db.drop_table("summaries")
    tbl = create_chunks_table(db)
    rows = []
    for frame in conn.execute("SELECT id, timestamp, app_name, window_title, raw_text FROM frames").fetchall():
        rows.extend(chunk_rows(*frame))
        if len(rows) >= 500:
            tbl.add(rows)
            rows = []
    if rows:
        tbl.add(rows)

    ensure_summaries_table(conn)
    summaries = conn.execute("SELECT start_timestamp, app_name, summary_text FROM summaries").fetchall()
    if summaries:
        ensure_summaries_lancedb(db)
        db.open_table("summaries").add([
            {"vector": vector, "chunk_text": text, "frame_id": None, "timestamp": ts,
             "app_name": app, "window_title": "", "is_summary": True}
            for (ts, app, text), vector in zip(summaries, embed([s[2] for s in summaries]))
        ])
    print(f"[reembed] done: {tbl.count_rows()} chunks, {len(summaries)} summaries", flush=True)
    return tbl


def init_vector_store(conn):
    db = lancedb.connect(LANCEDB_PATH)
    if "chunks" not in db.list_tables().tables:
        return db, create_chunks_table(db)
    tbl = db.open_table("chunks")
    if tbl.schema.field("vector").type.list_size != EMBED_DIM:
        tbl = reembed(conn, db)
    return db, tbl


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
        cur = conn.execute(
            "INSERT INTO frames (timestamp, app_name, window_title, raw_text) VALUES (?, ?, ?, ?)",
            (ts, app_name, win_title, raw_text),
        )
        frame_id = cur.lastrowid
        conn.commit()

        rows = chunk_rows(frame_id, ts, app_name, win_title, raw_text)
        if rows:
            vec_tbl.add(rows)
        print(f"embedded {len(rows)} chunks from frame {frame_id}", flush=True)

        self._prev_hash = h

    def _loop(self):
        conn = init_db()
        vec_db, vec_tbl = init_vector_store(conn)
        self._prev_hash = None

        with mss.MSS() as sct:
            while self._running:
                self._paused.wait()
                started = time.monotonic()
                try:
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
