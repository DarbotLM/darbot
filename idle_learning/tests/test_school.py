"""Offline protocol and real CPU learning tests. No production measurements."""
import itertools
import json
import multiprocessing
import tempfile
import threading
import time
import unittest
import uuid
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from idle_learning import engine
from idle_learning.jobs import compact, group, request_key, valid
from idle_learning.service import School, ThreadingHTTPServer, handler
from idle_learning.store import Store


def example(prompt="My invoice was charged twice", **overrides):
    return {"scope": "a" * 64, "job": "intent", "agent": "general-assistant",
            "prompt": prompt, **overrides}


class Contracts(unittest.TestCase):
    def test_all_tasks_strict(self):
        self.assertEqual(valid("intent", "", '{ "intent": "refund" }'), '{"intent":"refund"}')
        self.assertIsNone(valid("intent", "", '{"intent":"other","intent":"billing"}'))
        self.assertIsNone(valid("intent", "", '{"intent":"other","call":"execute"}'))
        self.assertIsNone(valid("priority", "", "urgent"))
        self.assertIsNone(valid("refund", "", '{"recommendation":"issue"}'))
        self.assertTrue(valid("refund", "", '{"recommendation":"request_details"}'))
        self.assertTrue(valid("priority", "", '{"priority":"high"}'))
        ids = '{"orderId":"AB-123","ticketId":null}'
        self.assertIsNone(valid("extract", "order AB-1234", ids))
        self.assertEqual(valid("extract", "order AB-123", ids), ids)
        self.assertIsNone(valid("extract", "A1", '{"orderId":"A1","ticketId":"A1"}'))

    def test_credential_rejection_and_related_prompts(self):
        for text in ["token=example", "person@example.org", "Bearer test", "x"*4001]:
            with self.assertRaises(ValueError):
                request_key(example(text))
        self.assertEqual(group(" ORDER A-224 missing "), group("order 9931  MISSING"))

    def test_gate_threshold_ties_and_regressions(self):
        target = [True]*18 + [False]*2
        self.assertEqual(engine.compare([False]*20, target)["outcome"], "promoted")
        self.assertEqual(engine.compare(target, target[::-1])["outcome"], "retained")
        self.assertEqual(engine.compare([True]*20, target)["outcome"], "retained")
        self.assertEqual(engine.compare([False]*20, [True]*17 + [False]*3)["outcome"], "retained")
        with self.assertRaises(ValueError):
            engine.compare([False]*19, [True]*19)


class Integration(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.store = Store(Path(home.name), engine.backend_id(None))
        self.school = School(self.store, None, 1)

    def observe(self, task, answer):
        response = self.school.route("/predict", task)
        self.assertIsNone(response["answer"])
        self.assertIn("additionalProperties", response["teacherPrompt"])
        return self.school.route("/observe", dict(task, route=response["route"], answer=answer))["saved"]

    def populate(self):
        # Deliberately controlled vocabulary for a deterministic plumbing test.
        locations = ["store", "portal", "account", "dashboard", "app", "website", "checkout"]
        contexts = ["today", "yesterday", "again", "recently", "twice", "Monday", "Tuesday"]
        topics = {"billing": "invoice payment charged incorrectly", "shipping": "shipment delivery package missing"}
        for (label, text), place, when, who in itertools.product(
            topics.items(), locations, contexts, ("my", "our")
        ):
            self.assertTrue(self.observe(example(f"{who} {text} {place} {when}"), compact({"intent": label})))
        return self.store.next_job()

    def test_miss_binding_and_replay(self):
        task = example()
        route = self.school.route("/predict", task)["route"]
        row = dict(task, route=route, answer='{"intent":"billing"}')
        for field, value in (("scope", "b"*64), ("prompt", "different"), ("agent", "knowledge"),
                             ("job", "priority"), ("route", "made-up"), ("answer", "broken")):
            self.assertFalse(self.store.observe(dict(row, **{field: value})))
        self.assertTrue(self.store.observe(row))
        self.assertFalse(self.store.observe(row))
        self.assertFalse(self.observe(example("MY INVOICE WAS CHARGED TWICE"), row["answer"]))
        self.assertIsNone(self.store.next_job())

    def test_pause_and_incorrect_review_prevent_training(self):
        task = example()
        route = self.school.route("/predict", task)["route"]
        row = dict(task, route=route, answer='{"intent":"billing"}')
        bucket = self.store.status()[0]["id"]
        self.store.control(bucket, "pause")
        self.assertFalse(self.store.observe(row))
        self.assertIsNone(self.school.route("/predict", task)["route"])
        self.store.control(bucket, "resume")
        self.assertTrue(self.store.observe(row))
        self.store.grade(route, False)
        status = self.store.status()[0]
        self.assertEqual(status["train"] + status["exam"], 0)
        self.store.control(bucket, "forget")
        self.assertEqual(self.store.status(), [])
        self.assertEqual(self.store.weekly(), [])

    def test_publication_checks_freshness_and_retains_the_active_model(self):
        work = self.populate()
        result = dict(ntrain=100, **engine.compare([False]*20, [True]*20))
        self.assertTrue(self.store.finish(work, "v1", result))
        self.assertFalse(self.store.finish(work, "stale", result))
        newer = dict(work, active="v1", watermark=work["latest"])
        tie = dict(ntrain=100, **engine.compare([True]*20, [True]*20))
        self.assertFalse(self.store.finish(newer, "v2", tie))
        self.assertEqual(self.store.status()[0]["active"], "v1")
        self.store.control(work["id"], "pause")
        self.store.control(work["id"], "resume")
        self.assertFalse(self.store.finish(newer, "late", result))

    def test_busy_stale_and_cancelled(self):
        lease = {"lease": str(uuid.uuid4())}
        self.school.route("/begin", lease)
        self.school.last -= 100
        with patch.object(self.store, "next_job", return_value={"ready": True}):
            self.assertIsNone(self.school.claim())
            self.school.route("/end", lease)
            self.assertIsNone(self.school.claim())
            self.school.last -= 100
            self.assertTrue(self.school.claim())
            self.school.route("/begin", lease)
            self.assertTrue(self.school.changed.is_set())
            self.school.last -= 100
            self.school.leases[lease["lease"]] = time.monotonic() - 1
            self.assertTrue(self.school.claim())

    def test_train_reload_isolation_fallback_and_rollback(self):
        work = self.populate()
        self.assertIsNotNone(work)
        training = {group(r[0]) for r in self.store.snapshot(work, False)}
        held_out = {group(r[0]) for r in self.store.snapshot(work, True)}
        self.assertTrue(training.isdisjoint(held_out))
        self.school.changed.clear()
        engine.run_round(self.school, work, multiprocessing.get_context("spawn"))
        active = self.store.status()[0]["active"]
        self.assertTrue(active)
        self.assertIsNone(self.store.next_job())
        # A restart must load the winning weights, not reuse the training process.
        app = School(Store(self.store.root, self.store.engine), None, 1)
        task = example("shipment delivery package missing from my app")
        with patch("idle_learning.store.secrets.randbelow", return_value=1):
            local = app.route("/predict", task)
            self.assertEqual(local["answer"], '{"intent":"shipping"}')
            self.assertFalse(self.store.observe(dict(task, route=local["route"], answer=local["answer"])))
            self.assertEqual(self.store.weekly()[0]["graded_local"], 0)
            self.store.grade(local["route"], True)
            self.assertEqual(self.store.weekly()[0]["correct_local"], 1)
            for change in ({"agent": "knowledge"}, {"scope": "b"*64}, {"job": "priority"}):
                self.assertIsNone(app.route("/predict", dict(task, **change))["answer"])
            self.store.control(work["id"], "pause")
            self.assertIsNone(app.route("/predict", task)["answer"])
            self.store.control(work["id"], "resume")
            self.assertTrue(app.route("/predict", task)["answer"])
            self.assertIsNone(app.route("/predict", example("outofdistribution"))["answer"])
            (self.store.models / active / "weights.json").write_text("{}")
            self.assertIsNone(School(self.store, None, 1).route("/predict", task)["answer"])
            self.store.control(work["id"], "rollback")
            self.assertIsNone(app.route("/predict", task)["answer"])

    def test_activity_preempts_worker_without_publishing(self):
        work = self.populate()
        self.school.changed.clear()
        worker = threading.Thread(target=engine.run_round, args=(
            self.school, work, multiprocessing.get_context("spawn")))
        worker.start()
        self.school.route("/begin", {"lease": str(uuid.uuid4())})
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(self.store.status()[0]["active"])
        self.assertEqual(list(self.store.models.iterdir()), [])
        self.assertTrue(self.store.next_job())

    def test_loopback_protocol(self):
        token = "t" * 40
        with ThreadingHTTPServer(("127.0.0.1", 0), handler(self.school, token)) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()

            def post(payload, key=token):
                client = HTTPConnection(*server.server_address, timeout=3)
                try:
                    client.request("POST", "/predict", json.dumps(payload),
                                   {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
                    reply = client.getresponse()
                    return reply.status, reply.read()
                finally:
                    client.close()

            try:
                self.assertEqual(post(example(), "wrong")[0], 401)
                self.assertEqual(post(example(job="tool"))[0], 400)
                status, response = post(example())
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(response)["model"], "teacher")
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
