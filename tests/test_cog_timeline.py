import sqlite3
import unittest

from palimpsest.cog_timeline import dispatch


class TimelineTests(unittest.TestCase):
    def test_disjoint_and_nested_writes_preserve_gaps_and_finite_ends(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)

        def day(n):
            return f"2024-01-{n:02}T00:00:00Z"

        for i, (a, b) in enumerate([(2, 8), (4, 6), (10, 12), (1, 2)]):
            dispatch(
                db,
                ("n", "w", "p"),
                "put",
                dict(
                    key="k",
                    value=i,
                    valid_from=day(a),
                    valid_to=day(b),
                    expected_revision=i or None,
                ),
                clock=lambda i=i: day(15 + i),
            )
        history = dispatch(
            db,
            ("n", "w", "p"),
            "range",
            dict(
                valid_from=day(10),
                valid_to=day(12),
                known_from=day(15),
                known_to=day(22),
            ),
        )["facts"]
        self.assertEqual(len(history), 1, "unrelated writes must not split known time")
        self.assertEqual(
            [
                [
                    r["value"]
                    for r in dispatch(
                        db,
                        ("n", "w", "p"),
                        "query",
                        dict(valid_at=day(n)),
                        clock=lambda: day(22),
                    )["facts"]
                ]
                for n in range(1, 13)
            ],
            [[3], [0], [0], [1], [1], [0], [0], [], [], [2], [2], []],
        )

    def test_put_query_half_open_valid_time(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)

        def clock():
            return "2025-01-01T00:00:00Z"

        dispatch(
            db,
            ("n", "w", "p"),
            "put",
            {
                "key": "color",
                "value": "blue",
                "valid_from": "2024-01-01T00:00:00Z",
                "valid_to": "2026-01-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=clock,
        )
        result = dispatch(
            db,
            ("n", "w", "p"),
            "query",
            {"valid_at": "2024-06-01T00:00:00Z", "known_at": "2025-01-01T00:00:00Z"},
            clock=clock,
        )
        self.assertEqual(result["facts"][0]["value"], "blue")
        self.assertEqual(
            dispatch(
                db,
                ("n", "w", "p"),
                "query",
                {
                    "valid_at": "2026-01-01T00:00:00Z",
                    "known_at": "2025-01-01T00:00:00Z",
                },
                clock=clock,
            )["facts"],
            [],
        )

    def test_timezone_offsets_normalize_and_naive_timestamps_fail_closed(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)

        def clock():
            return "2025-01-01T00:00:00+00:00"

        dispatch(
            db,
            ("n", "w", "p"),
            "put",
            {
                "key": "tz",
                "value": "ok",
                "valid_from": "2024-01-01T01:00:00+01:00",
                "valid_to": "2025-01-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=clock,
        )
        result = dispatch(
            db,
            ("n", "w", "p"),
            "query",
            {"valid_at": "2024-01-01T00:00:00Z", "known_at": "2025-01-01T00:00:00Z"},
            clock=clock,
        )
        self.assertEqual(
            result["facts"][0]["valid_from"], "2024-01-01T00:00:00.000000Z"
        )
        with self.assertRaises(ValueError):
            dispatch(
                db,
                ("n", "w", "p"),
                "query",
                {"valid_at": "2024-01-01T00:00:00", "known_at": "2025-01-01T00:00:00Z"},
                clock=clock,
            )

    def test_range_query_returns_intersecting_valid_interval(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)

        def clock():
            return "2025-01-01T00:00:00Z"

        dispatch(
            db,
            ("n", "w", "p"),
            "put",
            {
                "key": "k",
                "value": "v",
                "valid_from": "2024-01-01T00:00:00Z",
                "valid_to": "2025-01-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=clock,
        )
        out = dispatch(
            db,
            ("n", "w", "p"),
            "range",
            {
                "valid_from": "2024-12-01T00:00:00Z",
                "valid_to": "2025-02-01T00:00:00Z",
                "known_from": "2025-01-01T00:00:00Z",
                "known_to": "2025-02-01T00:00:00Z",
            },
            clock=clock,
        )
        self.assertEqual([f["value"] for f in out["facts"]], ["v"])
        self.assertEqual(
            dispatch(
                db,
                ("n", "w", "p"),
                "range",
                {
                    "valid_from": "2025-01-01T00:00:00Z",
                    "valid_to": "2025-02-01T00:00:00Z",
                    "known_from": "2025-01-01T00:00:00Z",
                    "known_to": "2025-02-01T00:00:00Z",
                },
                clock=clock,
            )["facts"],
            [],
        )

    def test_overlapping_correction_replaces_intersected_segments(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        ticks = iter(
            ["2025-01-01T00:00:00Z", "2025-02-01T00:00:00Z", "2025-03-01T00:00:00Z"]
        )

        def clock():
            return next(ticks)

        scope = ("n", "w", "p")
        dispatch(
            db,
            scope,
            "put",
            {
                "key": "k",
                "value": "base",
                "valid_from": "2024-01-01T00:00:00Z",
                "valid_to": "2024-12-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=clock,
        )
        dispatch(
            db,
            scope,
            "put",
            {
                "key": "k",
                "value": "first",
                "valid_from": "2024-06-01T00:00:00Z",
                "valid_to": "2024-07-01T00:00:00Z",
                "expected_revision": 1,
            },
            clock=clock,
        )
        dispatch(
            db,
            scope,
            "put",
            {
                "key": "k",
                "value": "second",
                "valid_from": "2024-05-01T00:00:00Z",
                "valid_to": "2024-08-01T00:00:00Z",
                "expected_revision": 2,
            },
            clock=clock,
        )

        def at(date):
            return dispatch(
                db,
                scope,
                "query",
                {"valid_at": date, "known_at": "2025-03-01T00:00:00Z"},
                clock=lambda: "2025-03-01T00:00:00Z",
            )["facts"][0]["value"]

        self.assertEqual(at("2024-03-01T00:00:00Z"), "base")
        self.assertEqual(at("2024-06-15T00:00:00Z"), "second")
        self.assertEqual(at("2024-11-01T00:00:00Z"), "base")

    def test_stale_writer_rejected_across_connections(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "concurrent.sqlite")
            scope = ("n", "w", "p")
            one = sqlite3.connect(path)
            two = sqlite3.connect(path)
            base = {
                "key": "k",
                "value": 0,
                "valid_from": "2024-01-01T00:00:00Z",
                "expected_revision": None,
            }
            dispatch(one, scope, "put", base, clock=lambda: "2025-01-01T00:00:00Z")
            one.commit()
            update = {
                "key": "k",
                "value": 1,
                "valid_from": "2024-01-01T00:00:00Z",
                "expected_revision": 1,
            }
            dispatch(one, scope, "put", update, clock=lambda: "2025-02-01T00:00:00Z")
            one.commit()
            update["value"] = 2
            with self.assertRaises(ValueError):
                dispatch(
                    two, scope, "put", update, clock=lambda: "2025-03-01T00:00:00Z"
                )
            one.close()
            two.close()

    def test_replay_after_database_reopen(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timeline.sqlite")
            scope = ("n", "w", "p")
            db = sqlite3.connect(path)
            dispatch(
                db,
                scope,
                "put",
                {
                    "key": "saved",
                    "value": {"v": 3},
                    "valid_from": "2024-01-01T00:00:00Z",
                    "expected_revision": None,
                },
                clock=lambda: "2025-01-01T00:00:00Z",
            )
            db.commit()
            db.close()
            reopened = sqlite3.connect(path)
            self.addCleanup(reopened.close)
            result = dispatch(
                reopened,
                scope,
                "query",
                {
                    "valid_at": "2024-06-01T00:00:00Z",
                    "known_at": "2025-01-01T00:00:00Z",
                },
                clock=lambda: "2025-01-01T00:00:00Z",
            )
            self.assertEqual(result["facts"][0]["value"], {"v": 3})
            self.assertEqual(
                dispatch(
                    reopened,
                    scope,
                    "put",
                    {
                        "key": "saved",
                        "value": {"v": 4},
                        "valid_from": "2024-01-01T00:00:00Z",
                        "expected_revision": 1,
                    },
                    clock=lambda: "2025-02-01T00:00:00Z",
                )["revision"],
                2,
            )

    def test_caller_rollback_reverts_fact_and_audit(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        scope = ("n", "w", "p")
        dispatch(
            db,
            scope,
            "put",
            {
                "key": "rolled",
                "value": 1,
                "valid_from": "2024-01-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=lambda: "2025-01-01T00:00:00Z",
        )
        db.rollback()
        self.assertEqual(
            db.execute(
                "SELECT count(*) FROM cog_timeline_facts WHERE fact_key='rolled'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            db.execute(
                "SELECT count(*) FROM cog_timeline_audit WHERE fact_key='rolled'"
            ).fetchone()[0],
            0,
        )

    def test_retract_hides_and_forget_erases_fact_versions(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        scope = ("n", "w", "p")
        dispatch(
            db,
            scope,
            "put",
            {
                "key": "secret",
                "value": "x",
                "valid_from": "2024-01-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=lambda: "2025-01-01T00:00:00Z",
        )
        dispatch(
            db,
            scope,
            "retract",
            {"key": "secret"},
            clock=lambda: "2025-02-01T00:00:00Z",
        )
        q = {"valid_at": "2024-06-01T00:00:00Z", "known_at": "2025-03-01T00:00:00Z"}
        self.assertEqual(
            dispatch(db, scope, "query", q, clock=lambda: "2025-03-01T00:00:00Z")[
                "facts"
            ],
            [],
        )
        dispatch(
            db, scope, "forget", {"key": "secret"}, clock=lambda: "2025-04-01T00:00:00Z"
        )
        self.assertEqual(
            db.execute(
                "SELECT count(*) FROM cog_timeline_facts WHERE fact_key='secret'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            db.execute(
                "SELECT count(*) FROM cog_timeline_audit WHERE action IN ('retract','forget')"
            ).fetchone()[0],
            2,
        )

    def test_audit_rows_cannot_be_changed_or_deleted(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        dispatch(
            db,
            ("n", "w", "p"),
            "put",
            {
                "key": "k",
                "value": "v",
                "valid_from": "2024-01-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=lambda: "2025-01-01T00:00:00Z",
        )
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("DELETE FROM cog_timeline_audit")

    def test_retroactive_correction_preserves_both_sides(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        times = iter(
            ["2025-01-01T00:00:00Z", "2025-02-01T00:00:00Z", "2025-02-01T00:00:01Z"]
        )

        def clock():
            return next(times)

        scope = ("n", "w", "p")
        dispatch(
            db,
            scope,
            "put",
            {
                "key": "k",
                "value": "old",
                "valid_from": "2024-01-01T00:00:00Z",
                "valid_to": "2024-12-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=clock,
        )
        dispatch(
            db,
            scope,
            "put",
            {
                "key": "k",
                "value": "new",
                "valid_from": "2024-06-01T00:00:00Z",
                "valid_to": "2024-07-01T00:00:00Z",
                "expected_revision": 1,
            },
            clock=clock,
        )

        def at(date):
            return dispatch(
                db,
                scope,
                "query",
                {"valid_at": date, "known_at": "2025-02-01T00:00:01Z"},
                clock=lambda: "2025-02-01T00:00:01Z",
            )["facts"][0]["value"]

        self.assertEqual(at("2024-03-01T00:00:00Z"), "old")
        self.assertEqual(at("2024-06-15T00:00:00Z"), "new")
        self.assertEqual(at("2024-08-01T00:00:00Z"), "old")

    def test_refs_rechecked_and_stale_rejected(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        scope = ("n", "w", "p")
        record = {"id": "r1", "revision": "v1", "content": "untrusted recalled text"}
        dispatch(
            db,
            scope,
            "remember",
            {"refs": [{"id": "r1", "revision": "v1"}], "records": [record]},
        )
        with self.assertRaises(ValueError):
            dispatch(
                db,
                scope,
                "remember",
                {"refs": [{"id": "r1", "revision": "stale"}], "records": [record]},
            )

    def test_scope_isolation_and_optimistic_revision(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)

        def clock():
            return "2025-01-01T00:00:00Z"

        dispatch(
            db,
            ("n", "w", "p"),
            "put",
            {
                "key": "x",
                "value": 1,
                "valid_from": "2025-01-01T00:00:00Z",
                "expected_revision": None,
            },
            clock=clock,
        )
        self.assertEqual(
            dispatch(
                db,
                ("n", "w", "other"),
                "query",
                {
                    "valid_at": "2025-01-01T00:00:00Z",
                    "known_at": "2025-01-01T00:00:00Z",
                },
                clock=clock,
            )["facts"],
            [],
        )
        with self.assertRaises(ValueError):
            dispatch(
                db,
                ("n", "w", "p"),
                "put",
                {
                    "key": "x",
                    "value": 2,
                    "valid_from": "2025-01-01T00:00:00Z",
                    "expected_revision": None,
                },
                clock=clock,
            )


if __name__ == "__main__":
    unittest.main()
