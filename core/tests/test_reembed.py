import sqlite3
import tempfile
import unittest
from unittest import mock

import lancedb

import capture
import query


def fake_embed(texts):
    return [[1.0] + [0.0] * (capture.EMBED_DIM - 1) for _ in texts]


class TestReembedOnModelChange(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE frames (id INTEGER PRIMARY KEY, timestamp REAL, app_name TEXT, "
                          "window_title TEXT, raw_text TEXT, frame_path TEXT)")
        self.conn.execute("CREATE TABLE summaries (id INTEGER PRIMARY KEY, start_timestamp REAL, end_timestamp REAL, "
                          "app_name TEXT, summary_text TEXT, frame_count INTEGER)")
        self.conn.executemany("INSERT INTO frames (id, timestamp, app_name, window_title, raw_text) VALUES (?, ?, ?, ?, ?)", [
            (1, 100.0, "Chrome", "PR", "reviewing the rate limiter pull request\nshort"),
            (2, 200.0, "Slack", "", "pricing discussion with the client " * 60),
        ])
        self.conn.execute("INSERT INTO summaries (start_timestamp, end_timestamp, app_name, summary_text, frame_count) "
                          "VALUES (5.0, 50.0, 'Notes', 'planned the Razr launch', 12)")
        old = lancedb.connect(self.dir)
        old.create_table("chunks", [{"vector": [0.5] * 768, "chunk_text": "stale", "frame_id": 1,
                                     "timestamp": 100.0, "app_name": "Chrome", "window_title": ""}])
        old.create_table("summaries", [{"vector": [0.5] * 768, "chunk_text": "stale summary", "frame_id": None,
                                        "timestamp": 5.0, "app_name": "Notes", "window_title": "", "is_summary": True}])
        self.patches = [mock.patch.object(capture, "LANCEDB_PATH", self.dir),
                        mock.patch.object(capture, "embed", fake_embed),
                        mock.patch.object(query, "LANCEDB_PATH", self.dir),
                        mock.patch.object(query, "embed", fake_embed)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_rebuilds_every_frame_and_summary_at_new_dimension(self):
        _, tbl = capture.init_vector_store(self.conn)
        rows = tbl.to_arrow().to_pydict()
        assert tbl.schema.field("vector").type.list_size == capture.EMBED_DIM
        assert sorted(set(rows["frame_id"])) == [1, 2]
        assert "stale" not in set(rows["chunk_text"])
        results, _ = query.retrieve("launch plans", top_k=10)
        assert "planned the Razr launch" in [r["chunk_text"] for r in results]

    def test_rebuild_runs_once(self):
        capture.init_vector_store(self.conn)
        with mock.patch.object(capture, "reembed", side_effect=AssertionError("rebuilt twice")):
            capture.init_vector_store(self.conn)
