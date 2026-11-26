"""Tests for the CPU queue drill (version switch / FIFO / window queries)."""
import os
import random
import shutil
import tempfile
import time
import unittest

from app import create_app
from app.queue_drill import (
    query_report_index,
    simulate_queue_drill,
)

G = "239.77.0.1"
CFG_A = {"listening": [{"source": None, "group": G, "ports": ["1", "2", "3"]}],
         "rules": []}
CFG_B = {"listening": [{"source": None, "group": G, "ports": ["4", "5", "6"]}],
         "rules": []}


def b(i, tick, n, source="10.0.0.1", group=G):
    return {"order": i, "tick": tick, "source": source, "group": group,
            "frames": n}


class HandComputedTest(unittest.TestCase):
    """The worked example from the implementation notes."""

    def setUp(self):
        batches = [b(0, 1, 5, "10.0.0.11"), b(1, 1, 8, "10.0.0.21"),
                   b(2, 2, 3, "10.0.0.31")]
        self.res = simulate_queue_drill(
            batches=batches, cfg_a=CFG_A, cfg_b=CFG_B,
            switch_tick=3, queue_capacity=10, cpu_rate=4)
        self.idx = self.res["query_index"]

    def test_totals_and_tail_drop(self):
        t = self.res["totals"]
        self.assertEqual(t["arrived_frames"], 16)
        self.assertEqual(t["accepted_frames"], 13)
        self.assertEqual(t["overflow_frames"], 3)
        self.assertEqual(t["served_frames"], 13)
        self.assertEqual(t["final_backlog"], 0)
        self.assertEqual(t["peak_backlog"], 10)
        self.assertEqual(t["drain_tick"], 4)

    def test_old_backlog_egresses_new_ports_after_switch(self):
        # Before switch: 8 frames on each old port at ticks 1,2.
        q = query_report_index(self.idx, port="1", start_tick=0, end_tick=2)
        self.assertEqual(q["sent"], 8)
        self.assertEqual(
            query_report_index(self.idx, "4", 0, 2)["sent"], 0)
        # Switch tick 3: 4 frames of old backlog go via NEW listening ports.
        self.assertEqual(
            query_report_index(self.idx, "4", 3, 3)["sent"], 4)
        self.assertEqual(
            query_report_index(self.idx, "4", 3, 4)["sent"], 5)
        self.assertEqual(
            query_report_index(self.idx, "1", 3, 9)["sent"], 0)

    def test_backlog_after_each_tick(self):
        for end, expected in [(0, 0), (1, 6), (2, 5), (3, 1), (4, 0),
                              (10**12, 0)]:
            q = query_report_index(self.idx, port=None,
                                   start_tick=0, end_tick=end)
            self.assertEqual(q["backlog"], expected, end)

    def test_drops_counted_by_arrival_tick_and_window_inclusive(self):
        self.assertEqual(
            query_report_index(self.idx, None, 1, 1)["dropped"], 3)
        self.assertEqual(
            query_report_index(self.idx, None, 0, 0)["dropped"], 0)
        self.assertEqual(
            query_report_index(self.idx, None, 2, 9)["dropped"], 0)
        self.assertEqual(
            query_report_index(self.idx, None, 1, 2)["dropped"], 3)

    def test_narrow_windows_do_not_leak(self):
        # Everything sent on port 1 happens at ticks 1 (4) and 2 (4).
        self.assertEqual(query_report_index(self.idx, "1", 1, 1)["sent"], 4)
        self.assertEqual(query_report_index(self.idx, "1", 2, 2)["sent"], 4)
        self.assertEqual(query_report_index(self.idx, "1", 1, 2)["sent"], 8)
        self.assertEqual(query_report_index(self.idx, "1", 0, 1)["sent"], 4)


class HugeNumbersTest(unittest.TestCase):
    def test_tick_span_and_frame_count_do_not_loop(self):
        # One enormous batch, rate 1: would take 1e12 ticks frame-by-frame.
        batches = [b(0, 0, 10**12), b(1, 10**12, 10**12)]
        t0 = time.perf_counter()
        res = simulate_queue_drill(
            batches=batches, cfg_a=CFG_A, cfg_b=CFG_B,
            switch_tick=5 * 10**11, queue_capacity=10**18, cpu_rate=1)
        self.assertLess(time.perf_counter() - t0, 3.0)
        idx = res["query_index"]
        self.assertEqual(res["totals"]["served_frames"], 2 * 10**12)
        self.assertEqual(res["totals"]["final_backlog"], 0)
        # The first batch drains across the switch: old ports before K,
        # new ports from K onward (exact split by tick).
        old = query_report_index(idx, "1", 0, 5 * 10**11 - 1)["sent"]
        new = query_report_index(idx, "4", 5 * 10**11, 10**18)["sent"]
        self.assertEqual(old, 5 * 10**11)
        # First batch remainder (5e11) + whole second batch (1e12).
        self.assertEqual(new, 15 * 10**11)
        # Backlog right before the switch is still huge.
        self.assertEqual(
            query_report_index(idx, None, 0, 5 * 10**11 - 1)["backlog"],
            10**12 - 5 * 10**11)


class OracleTest(unittest.TestCase):
    """Randomised equivalence against a literal tick/frame oracle."""

    @staticmethod
    def _brute(batches, K, C, R, port_map):
        queue = []
        port_tick = {}
        drop_tick = {}
        backlog = {}
        max_t = max(x["tick"] for x in batches) if batches else 0
        by_tick = {}
        for x in batches:  # input order preserved per tick
            by_tick.setdefault(x["tick"], []).append(x)
        last = 0
        for t in range(0, max_t + 5000):
            ep = "a" if t < K else "b"
            for x in by_tick.get(t, []):
                for _ in range(x["frames"]):
                    if len(queue) >= C:
                        drop_tick[t] = drop_tick.get(t, 0) + 1
                    else:
                        queue.append((x["source"], x["group"]))
            for _ in range(min(R, len(queue))):
                sg = queue.pop(0)
                for p in port_map.get((ep, sg[1]), []):
                    port_tick[(t, p)] = port_tick.get((t, p), 0) + 1
            backlog[t] = len(queue)
            if t >= max_t and not queue:
                last = t
                break
        return port_tick, drop_tick, backlog, last

    def test_random_cases(self):
        rng = random.Random(20261126)
        groups = ["239.1.1.1", "239.2.2.2", "239.3.3.3"]
        sources = ["10.0.0.1", "10.0.0.2"]
        port_map = {
            ("a", groups[0]): ["7"], ("b", groups[0]): ["8", "9"],
            ("a", groups[1]): ["1", "2"], ("b", groups[1]): ["3"],
        }
        cfg_a = {"listening": [
            {"source": None, "group": g, "ports": port_map[("a", g)]}
            for g in groups if ("a", g) in port_map], "rules": []}
        cfg_b = {"listening": [
            {"source": None, "group": g, "ports": port_map[("b", g)]}
            for g in groups if ("b", g) in port_map], "rules": []}

        for trial in range(120):
            n = rng.randint(1, 12)
            batches = [
                b(i, rng.randint(0, 10), rng.randint(0, 8),
                  source=rng.choice(sources), group=rng.choice(groups))
                for i in range(n)]
            K = rng.randint(1, 11)
            C = rng.randint(1, 10)
            R = rng.randint(1, 4)
            idx = simulate_queue_drill(
                batches=batches, cfg_a=cfg_a, cfg_b=cfg_b,
                switch_tick=K, queue_capacity=C, cpu_rate=R)["query_index"]
            pt, dt, bl, last = self._brute(batches, K, C, R, port_map)
            for T in range(0, last + 2):
                for p in ["1", "2", "3", "7", "8", "9"]:
                    got = query_report_index(idx, p, 0, T)["sent"]
                    exp = sum(v for (tt, pp), v in pt.items()
                              if pp == p and tt <= T)
                    self.assertEqual(got, exp, (trial, T, p, K, C, R))
                self.assertEqual(
                    query_report_index(idx, None, 0, T)["backlog"],
                    bl.get(T, 0), (trial, T))
            for _ in range(4):
                a = rng.randint(0, last + 1)
                z = rng.randint(a, last + 1)
                got = query_report_index(idx, "8", a, z)["sent"]
                exp = sum(v for (tt, pp), v in pt.items()
                          if pp == "8" and a <= tt <= z)
                self.assertEqual(got, exp, ("window", trial, a, z))
                gd = query_report_index(idx, None, a, z)["dropped"]
                ed = sum(v for tt, v in dt.items() if a <= tt <= z)
                self.assertEqual(gd, ed, ("dropwin", trial, a, z))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="queue-test-")
        self.app = create_app({
            "TESTING": True,
            "DB_PATH": os.path.join(self.tmp, "q.db"),
            "PUBLISH_DELAY": 0, "PUBLISH_FAIL_RATE": 0})
        self.client = self.app.test_client()
        self.id_a = self._publish(CFG_A["listening"])
        self.id_b = self._publish(CFG_B["listening"])

    def tearDown(self):
        self.app.extensions["drill_storage"].close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _publish(self, listening):
        r = self.client.post("/api/drills", json={
            "listening": listening, "traffic": [],
            "limits": {"hw": 16, "cpu": 10**15}})
        self.assertEqual(r.status_code, 201, r.data)
        return r.get_json()["revision_id"]

    def _create(self, **over):
        body = {
            "revision_id_a": self.id_a, "revision_id_b": self.id_b,
            "switch_tick": 3, "queue_capacity": 10, "cpu_rate": 4,
            "batches": [b(0, 1, 5, "10.0.0.11"),
                        b(1, 1, 8, "10.0.0.21"),
                        b(2, 2, 3, "10.0.0.31")],
        }
        body.update(over)
        return self.client.post("/api/queue-drills", json=body)

    def test_create_query_and_aliases(self):
        r = self._create()
        self.assertEqual(r.status_code, 201, r.data)
        j = r.get_json()
        self.assertTrue(j["ok"])
        self.assertIn("report_id", j)
        self.assertEqual(j["report_id"], j["id"])
        rid = j["report_id"]

        for path in [f"/api/queue-drills/{rid}/query",
                     "/api/queue-drill/query",
                     "/api/queue_drills/query",
                     "/api/cpu-drill/query",
                     "/api/queue/query"]:
            sep = "&" if "?" in path else "?"
            url = (f"{path}{sep}report_id={rid}&port=1"
                   "&start_tick=0&end_tick=2")
            q = self.client.get(url)
            self.assertEqual(q.status_code, 200, (path, q.data))
            self.assertEqual(q.get_json()["sent"], 8, path)

        q = self.client.post("/api/queue-drills/query", json={
            "report_id": rid, "port": "4", "start": 3, "end": 4}).get_json()
        self.assertEqual(q["sent"], 5)
        self.assertEqual(q["backlog"], 0)

    def test_404_for_unknown_report(self):
        r = self.client.get("/api/queue-drills/999/query?port=1&start=0&end=9")
        self.assertEqual(r.status_code, 404)
        self.assertFalse(r.get_json()["ok"])

    def test_positive_integer_validation(self):
        for field, value in [("switch_tick", 0), ("switch_tick", -1),
                             ("queue_capacity", 0), ("cpu_rate", -4)]:
            r = self._create(**{field: value})
            self.assertEqual(r.status_code, 400, (field, value))
            self.assertEqual(r.get_json()["code"], "invalid_input")

    def test_bad_batch_row_rejected(self):
        r = self._create(batches=[{"tick": "x", "source": "10.0.0.1",
                                   "group": G, "frames": 3}])
        self.assertEqual(r.status_code, 400)

    def test_hardware_direct_sent_at_arrival_tick(self):
        # Seed revision #1 hardware-offloads (*,239.10.1.1) -> ports 1,2.
        r = self.client.post("/api/queue-drills", json={
            "revision_id_a": 1, "revision_id_b": 1,
            "switch_tick": 50, "queue_capacity": 10, "cpu_rate": 1,
            "batches": [{"tick": 7, "source": "10.10.0.99",
                         "group": "239.10.1.1", "frames": 25}]})
        self.assertEqual(r.status_code, 201, r.data)
        rid = r.get_json()["report_id"]
        q = self.client.get(
            f"/api/queue-drills/{rid}/query?port=2&start=7&end=7").get_json()
        self.assertEqual(q["sent"], 25)
        self.assertEqual(q["backlog"], 0)
        q2 = self.client.get(
            f"/api/queue-drills/{rid}/query?port=2&start=8&end=8").get_json()
        self.assertEqual(q2["sent"], 0)

    def test_write_failure_returns_no_report_number(self):
        storage = self.app.extensions["drill_storage"]

        def boom(**kwargs):
            raise RuntimeError("simulated disk failure")

        storage.insert_queue_drill_report = boom
        r = self._create()
        self.assertEqual(r.status_code, 500)
        body = r.get_json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "write_failed")
        self.assertNotIn("report_id", body)
        self.assertNotIn("id", body)
        # No report number became queryable.
        listing = self.client.get("/api/queue-drills").get_json()["reports"]
        self.assertEqual(listing, [])

    def test_report_survives_new_publish_and_restart(self):
        rid = self._create().get_json()["report_id"]
        # Publish something new after the report.
        self._publish([{"source": None, "group": "239.88.88.1",
                        "ports": ["8", "9", "10"]}])
        q = self.client.get(
            f"/api/queue-drills/{rid}/query?port=1&start=0&end=2")
        self.assertEqual(q.get_json()["sent"], 8)

        # Full restart: brand new app/storage on the same SQLite file.
        db_path = self.app.config["DB_PATH"]
        self.app.extensions["drill_storage"].close()
        app2 = create_app({"TESTING": True, "DB_PATH": db_path,
                           "PUBLISH_DELAY": 0})
        try:
            c2 = app2.test_client()
            q2 = c2.get(
                f"/api/queue-drills/{rid}/query?port=4&start=3&end=4")
            self.assertEqual(q2.status_code, 200)
            self.assertEqual(q2.get_json()["sent"], 5)
        finally:
            app2.extensions["drill_storage"].close()


class ScaleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="queue-scale-")
        self.app = create_app({
            "TESTING": True,
            "DB_PATH": os.path.join(self.tmp, "scale.db"),
            "PUBLISH_DELAY": 0})
        self.client = self.app.test_client()
        r = self.client.post("/api/drills", json={
            "listening": CFG_A["listening"], "traffic": [],
            "limits": {"hw": 16, "cpu": 10**15}})
        self.rid_cfg = r.get_json()["revision_id"]

    def tearDown(self):
        self.app.extensions["drill_storage"].close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_20k_batches_huge_ticks_and_counts(self):
        n = 20_000
        batches = [{
            "tick": i * 50_000_000,           # last ~= 1e12
            "source": f"10.0.{(i // 254) % 256}.{i % 254 + 1}",
            "group": G, "frames": 10**12,
        } for i in range(n)]

        t0 = time.perf_counter()
        r = self.client.post("/api/queue-drills", json={
            "revision_id_a": self.rid_cfg, "revision_id_b": self.rid_cfg,
            "switch_tick": 5 * 10**11,
            "queue_capacity": 10**18, "cpu_rate": 1,
            "batches": batches})
        create_seconds = time.perf_counter() - t0
        self.assertEqual(r.status_code, 201, r.data[:400])
        self.assertLess(create_seconds, 15.0)
        rid = r.get_json()["report_id"]

        summary = r.get_json()
        self.assertEqual(summary["arrived_frames"], n * 10**12)
        self.assertEqual(summary["overflow_frames"], 0)
        self.assertEqual(summary["served_frames"], n * 10**12)
        self.assertEqual(summary["final_backlog"], 0)
        self.assertGreater(summary["drain_tick"], 10**12)

        # Narrow query is fast and does not rerun the drill.
        t0 = time.perf_counter()
        q = self.client.get(
            f"/api/queue-drills/{rid}/query?port=1"
            "&start_tick=100000000000&end_tick=100000000099")
        self.assertLess(time.perf_counter() - t0, 3.0)
        self.assertEqual(q.status_code, 200)
        body = q.get_json()
        self.assertIn("backlog", body)
        self.assertGreater(body["backlog"], 0)

        # Repeated query hits the parsed-index cache.
        t0 = time.perf_counter()
        for _ in range(50):
            self.client.get(
                f"/api/queue-drills/{rid}/query?port=1"
                "&start=0&end=1000000000000000000")
        self.assertLess(time.perf_counter() - t0, 3.0)


class WebQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="queue-web-")
        self.app = create_app({
            "TESTING": True,
            "DB_PATH": os.path.join(self.tmp, "web.db"),
            "PUBLISH_DELAY": 0})
        self.client = self.app.test_client()

    def tearDown(self):
        self.app.extensions["drill_storage"].close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_replay_page_has_queue_section(self):
        text = self.client.get("/replay").data.decode()
        self.assertIn("CPU 队列演练", text)
        self.assertIn('id="cpu-queue"', text)

    def test_html_form_creates_and_query_renders(self):
        pub = self.client.post("/api/drills", json={
            "listening": CFG_A["listening"], "traffic": [],
            "limits": {"hw": 16, "cpu": 10**15}}).get_json()
        rid_cfg = pub["revision_id"]
        r = self.client.post("/queue-drills", data={
            "rev_a": str(rid_cfg), "rev_b": str(rid_cfg),
            "switch_tick": "2", "queue_capacity": "4", "cpu_rate": "2",
            "batches_text":
                '[{"tick":1,"source":"10.0.0.1","group":"239.77.0.1","frames":6}]'
        })
        self.assertEqual(r.status_code, 302)
        self.assertIn("report=1", r.headers["Location"])
        page = self.client.get("/replay?report=1&qport=1&start=1&end=1")
        self.assertEqual(page.status_code, 200)
        text = page.data.decode()
        self.assertIn("报告号 #1", text)
        # 6 arrived, cap 4 => 2 drops at tick1; dequeue 2 same tick => port1=2
        self.assertIn(">2<", text)


if __name__ == "__main__":
    unittest.main()
