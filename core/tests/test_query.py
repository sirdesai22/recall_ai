import tempfile
import unittest
from unittest import mock

import lancedb

import query
from compress import optimize_vector_store

DIM = 4


def chunk(vec, text, frame_id, ts):
    return {"vector": vec, "chunk_text": text, "frame_id": frame_id,
            "timestamp": ts, "app_name": "Chrome", "window_title": ""}


def summary(vec, text, ts):
    return {**chunk(vec, text, None, ts), "is_summary": True}


class TestRetrieve(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        db = lancedb.connect(self.dir)
        db.create_table("chunks", [
            chunk([1.0, 0, 0, 0], "rate limiting PR", 1, 1000.0),
            chunk([0.9, 0.1, 0, 0], "rate limiting PR again", 1, 1000.0),
            chunk([0, 1.0, 0, 0], "slack pricing thread", 2, 2000.0),
        ])
        db.create_table("summaries", [summary([0.95, 0, 0.05, 0], "old: reading a Go rate limiter", 10.0)])
        self.patches = [
            mock.patch.object(query, "LANCEDB_PATH", self.dir),
            mock.patch.object(query, "embed", lambda texts: [[1.0, 0, 0, 0] for _ in texts]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_compressed_summaries_are_searchable(self):
        results, _ = query.retrieve("rate limiting")
        assert [r["chunk_text"] for r in results][:2] == ["rate limiting PR", "old: reading a Go rate limiter"]

    def test_one_result_per_frame(self):
        results, _ = query.retrieve("rate limiting")
        frame_ids = [r["frame_id"] for r in results if not r.get("is_summary")]
        assert frame_ids == [1, 2]

    def test_time_range_filters_both_tables(self):
        results, _ = query.retrieve("rate limiting", start_ts=1500.0, end_ts=2500.0)
        assert [r["chunk_text"] for r in results] == ["slack pricing thread"]

    def test_results_carry_no_vectors(self):
        results, _ = query.retrieve("rate limiting")
        assert all("vector" not in r for r in results)

    def test_works_before_first_compression(self):
        lancedb.connect(self.dir).drop_table("summaries")
        results, _ = query.retrieve("rate limiting")
        assert [r["frame_id"] for r in results] == [1, 2]

    def test_optimize_keeps_results_and_indexes_timestamp(self):
        before, _ = query.retrieve("rate limiting")
        with mock.patch("compress.LANCEDB_PATH", self.dir):
            optimize_vector_store()
            optimize_vector_store()
        after, _ = query.retrieve("rate limiting", start_ts=0.0, end_ts=5000.0)
        assert [r["chunk_text"] for r in after] == [r["chunk_text"] for r in before]
        tbl = lancedb.connect(self.dir).open_table("chunks")
        assert any(i.columns == ["timestamp"] for i in tbl.list_indices())
