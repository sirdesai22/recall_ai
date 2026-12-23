import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import lancedb

import capture
import compress
import query


def fake_embed(texts):
    return [[1.0] + [0.0] * (capture.EMBED_DIM - 1) for _ in texts]


class StoreFixture(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.dir, "frames.db")
        self.lance_path = os.path.join(self.dir, "lancedb")
        self.patches = [mock.patch.object(m, attr, val) for m, attr, val in [
            (capture, "DB_PATH", self.db_path), (compress, "DB_PATH", self.db_path),
            (capture, "LANCEDB_PATH", self.lance_path), (compress, "LANCEDB_PATH", self.lance_path),
            (query, "LANCEDB_PATH", self.lance_path),
            (capture, "embed", fake_embed), (query, "embed", fake_embed),
        ]]
        for p in self.patches:
            p.start()
        self.conn = capture.init_db()
        compress.ensure_summaries_table(self.conn)
        self.conn.executemany("INSERT INTO frames (id, timestamp, app_name, window_title, raw_text) VALUES (?, ?, ?, ?, ?)",
                              [(i, float(i), "Chrome", "", f"frame number {i} about rate limiting") for i in range(1, 51)])
        self.conn.execute("INSERT INTO summaries (start_timestamp, end_timestamp, app_name, summary_text, frame_count) "
                          "VALUES (0.5, 0.9, 'Notes', 'planned the Razr launch', 12)")
        self.conn.commit()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def indexed_frames(self):
        return capture.column(lancedb.connect(self.lance_path).open_table("chunks"), "frame_id")

    def sync(self, **kw):
        db, _ = capture.init_vector_store()
        capture.sync_vectors(self.conn, db, **kw)

class TestSyncVectors(StoreFixture):
    def test_upgrade_from_old_dimension_reembeds_frames_and_summaries(self):
        old = lancedb.connect(self.lance_path)
        old.create_table("chunks", [{"vector": [0.5] * 768, "chunk_text": "stale", "frame_id": 1,
                                     "timestamp": 1.0, "app_name": "Chrome", "window_title": ""}])
        self.sync()
        assert self.indexed_frames() == set(range(1, 51))
        results, _ = query.retrieve("launch plans", top_k=60)
        assert "planned the Razr launch" in [r["chunk_text"] for r in results]

    def test_interrupted_sync_resumes_on_next_start(self):
        calls = {"n": 0}

        def flaky(texts):
            calls["n"] += 1
            if calls["n"] == 25:
                raise RuntimeError("offline")
            return fake_embed(texts)

        with mock.patch.object(capture, "embed", flaky), self.assertRaises(RuntimeError):
            self.sync(batch=10)
        assert self.indexed_frames() == set(range(1, 21))
        self.sync(batch=10)
        assert self.indexed_frames() == set(range(1, 51))
        assert capture.column(lancedb.connect(self.lance_path).open_table("summaries"), "timestamp") == {0.5}

    def test_vectors_of_purged_rows_are_dropped(self):
        self.sync()
        self.conn.execute("DELETE FROM frames WHERE id > 25")
        self.conn.execute("DELETE FROM summaries")
        self.conn.commit()
        self.sync()
        assert self.indexed_frames() == set(range(1, 26))
        assert capture.column(lancedb.connect(self.lance_path).open_table("summaries"), "timestamp") == set()

    def test_second_sync_embeds_nothing(self):
        self.sync()
        with mock.patch.object(capture, "embed", side_effect=AssertionError("re-embedded")):
            self.sync()

    def test_purge_removes_frames_and_vectors_before_any_compression(self):
        self.conn.execute("DROP TABLE summaries")
        self.conn.commit()
        self.sync()
        compress.purge_range(10.0, 20.0)
        assert self.indexed_frames() == set(range(1, 51)) - set(range(10, 21))
        assert self.conn.execute("SELECT COUNT(*) FROM frames WHERE id BETWEEN 10 AND 20").fetchone()[0] == 0


class TestConcurrentWrites(StoreFixture):
    def test_purge_during_sync_leaves_no_vectors_for_purged_frames(self):
        import threading
        reached = threading.Event()
        calls = {"n": 0}

        def slow(texts):
            calls["n"] += 1
            if calls["n"] == 10:
                reached.set()
            return fake_embed(texts)

        db, _ = capture.init_vector_store()
        with mock.patch.object(capture, "embed", slow):
            worker = threading.Thread(target=capture.sync_vectors,
                                      args=(sqlite3.connect(self.db_path, check_same_thread=False), db),
                                      kwargs={"batch": 5})
            worker.start()
            reached.wait(5)
            compress.purge_range(30.0, 50.0)
            worker.join()
        assert self.indexed_frames() == set(range(1, 30))

    def test_purge_during_compression_drops_the_session_summary(self):
        self.sync()

        def summarise_then_user_purges(session):
            compress.purge_range(0.0, 100.0)
            return "user typed a bank password"

        with mock.patch.object(compress, "summarise_session", summarise_then_user_purges), \
             mock.patch.object(compress, "embed", fake_embed):
            compress.run_compression()
        texts = [r[0] for r in self.conn.execute("SELECT summary_text FROM summaries")]
        assert "user typed a bank password" not in texts
        tbl = lancedb.connect(self.lance_path).open_table("summaries")
        assert "user typed a bank password" not in capture.column(tbl, "chunk_text")

    def test_purge_retry_clears_vectors_a_failed_purge_left_behind(self):
        self.sync()
        self.conn.execute("DELETE FROM frames WHERE timestamp BETWEEN 10 AND 20")  # rows gone, vectors stayed
        self.conn.commit()
        compress.purge_range(10.0, 20.0)
        assert self.indexed_frames() == set(range(1, 51)) - set(range(10, 21))
