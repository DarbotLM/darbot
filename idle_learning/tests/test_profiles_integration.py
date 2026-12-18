"""Exercise adaptive promotion via loopback HTTP and real CPU training.

The controlled terms and HTTP responder are test fixtures, never performance data.
"""
import itertools
import json
import multiprocessing
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from idle_learning import engine, profiles
from idle_learning.jobs import compact, group, instruction
from idle_learning.service import School
from idle_learning.store import Store


class PriorityEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        packet = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        text = packet["messages"][0]["content"]
        self.server.requests.append(text)
        if not self.server.available:
            self.send_error(503)
            return
        priority = "high" if self.server.understands_outages and "outage" in text else "low"
        message = {"role": "assistant", "content": compact({"priority": priority})}
        reply = compact({"model": "local-exam", "choices": [
            {"finish_reason": "stop", "message": message}
        ]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


class AdaptiveRouting(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "store", "adaptive-v1")
        self.endpoint = ThreadingHTTPServer(("127.0.0.1", 0), PriorityEndpoint)
        self.endpoint.requests = []
        self.endpoint.available = True
        self.endpoint.understands_outages = True
        thread = threading.Thread(target=self.endpoint.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.endpoint.server_close)
        self.addCleanup(self.endpoint.shutdown)
        self.task = {"agent": "support", "job": "priority", "scope": "a" * 64,
                     "prompt": "our outage stopped all operations at checkout"}
        # Exercise the local path deterministically after promotion. The separate
        # teacher sampling policy would otherwise occasionally skip this assertion.
        sampling = patch("idle_learning.store.secrets.randbelow", return_value=1)
        sampling.start()
        self.addCleanup(sampling.stop)

    def app(self, revision="v1", *, challenge=False):
        config = {
            "profiles": {"edge": {"kind": "cpu"},
                         "service": {"kind": "openai-local", "port": self.endpoint.server_port,
                                     "model": "local-exam", "revision": revision}},
            "default": ["service", "edge"],
            "agents": {"knowledge": {"priority": ["edge"]},
                       "specialist": {"priority": ["service", "edge"] if challenge else ["service"]}},
        }
        path = self.root / "profiles.json"
        path.write_text(json.dumps(config), encoding="utf8")
        return School(self.store, profiles.read(path), 1)

    def train(self, school, *, expect_promotion=True, batch=""):
        # Use the actual route IDs and split. Supply exactly 20 training and
        # 10 held-out items per class, all from distinct prompt families.
        for label, topic in [("high", "outage stopped all operations"),
                             ("low", "minor documentation spelling correction")]:
            remaining = {True: 10, False: 20}
            for day, place, who in itertools.product(
                "today yesterday again just Monday Tuesday Friday".split(),
                "checkout dashboard store portal website helpdesk warehouse".split(),
                ("my", "our"),
            ):
                text = f"{batch}{who} {topic} {place} {day}"
                exam = int(group(text), 16) % 5 == 0
                if not remaining[exam]:
                    continue
                request = dict(self.task, prompt=text)
                decision = school.route("/predict", request)
                self.assertEqual(decision["model"], "teacher")
                lesson = dict(request, route=decision["route"], answer=compact({"priority": label}))
                self.assertTrue(school.route("/observe", lesson)["saved"])
                remaining[exam] -= 1
            self.assertEqual(sum(remaining.values()), 0)
        self.assertEqual(self.endpoint.requests, [])
        school.last -= 2
        work = school.claim()
        self.assertIsNotNone(work)
        held_out = {instruction("priority", row["prompt"]) for row in self.store.snapshot(work, True)}
        engine.run_round(school, work, multiprocessing.get_context("spawn"))
        version = self.store.status()[0]["active"]
        if not expect_promotion:
            self.assertIsNone(version)
            return None, held_out
        self.assertIsNotNone(version)
        manifest = json.loads((self.store.models / version / "manifest").read_text(encoding="utf8"))
        self.assertTrue(manifest["fingerprint"])
        return manifest, held_out

    def test_agent_override_keeps_private_examples_off_endpoint(self):
        self.task["agent"] = "knowledge"
        manifest, _ = self.train(self.app())
        self.assertEqual(manifest["profile"], "edge")
        self.assertEqual(self.app().route("/predict", self.task)["answer"], '{"priority":"high"}')
        self.assertEqual(self.endpoint.requests, [])

    def test_valid_json_below_agreement_threshold_stays_on_teacher(self):
        self.task["agent"] = "specialist"
        self.endpoint.understands_outages = False
        _, held_out = self.train(self.app(), expect_promotion=False)
        self.assertEqual(set(self.endpoint.requests), held_out)
        self.endpoint.requests.clear()
        self.assertEqual(self.app().route("/predict", self.task)["model"], "teacher")
        self.assertEqual(self.endpoint.requests, [])

    def test_unavailable_challenger_does_not_block_cpu_learning(self):
        self.endpoint.available = False
        manifest, held_out = self.train(self.app())
        self.assertEqual(manifest["profile"], "edge")
        self.assertTrue(self.endpoint.requests)
        self.assertLessEqual(set(self.endpoint.requests), held_out)
        self.endpoint.requests.clear()
        self.assertEqual(self.app().route("/predict", self.task)["answer"], '{"priority":"high"}')
        self.assertEqual(self.endpoint.requests, [])

    def test_fresh_exam_can_switch_profile_and_rollback(self):
        self.task["agent"] = "specialist"
        manifest, first_exam = self.train(self.app())
        self.assertEqual(manifest["profile"], "service")
        first = self.store.status()[0]
        self.endpoint.requests.clear()
        self.endpoint.understands_outages = False
        # Force the ordinary teacher sampling branch for this batch so no
        # outputs from the incumbent are reused as training labels.
        with patch("idle_learning.store.secrets.randbelow", return_value=0):
            manifest, second_exam = self.train(self.app(challenge=True), batch="later ")
        self.assertTrue(first_exam.isdisjoint(second_exam))
        self.assertEqual(set(self.endpoint.requests), second_exam)
        self.assertEqual(manifest["profile"], "edge")
        second = self.store.status()[0]
        self.assertEqual(second["previous"], first["active"])
        self.assertNotEqual(second["active"], first["active"])
        app = self.app(challenge=True)
        self.endpoint.requests.clear()
        self.assertEqual(app.route("/predict", self.task)["answer"], '{"priority":"high"}')
        self.assertEqual(self.endpoint.requests, [])
        self.endpoint.understands_outages = True
        self.store.control(first["id"], "rollback")
        self.assertEqual(app.route("/predict", self.task)["answer"], '{"priority":"high"}')
        self.assertEqual(self.endpoint.requests, [instruction("priority", self.task["prompt"])])

    def test_reload_evicts_cached_winner_and_invalid_config_stays_on_teacher(self):
        self.task["agent"] = "specialist"
        app = self.app()
        self.train(app)
        self.assertTrue(app.route("/predict", self.task)["answer"])
        self.endpoint.requests.clear()
        app.source.write_text("{", encoding="utf8")
        app.refresh()
        self.assertIsNone(app.route("/predict", self.task)["answer"])
        self.app("v2")
        app.refresh()
        self.assertIsNone(app.route("/predict", self.task)["answer"])
        self.assertEqual(self.endpoint.requests, [])
        self.app()
        app.refresh()
        self.assertTrue(app.route("/predict", self.task)["answer"])

    def test_outage_cannot_be_counted_as_evidence_against_incumbent(self):
        self.task["agent"] = "specialist"
        self.train(self.app())
        prior = self.store.status()[0]
        self.endpoint.requests.clear()
        self.endpoint.available = False
        with patch("idle_learning.store.secrets.randbelow", return_value=0):
            self.train(self.app(challenge=True), batch="later ")
        after = self.store.status()[0]
        self.assertEqual(after["active"], prior["active"])
        self.assertEqual(after["watermark"], prior["watermark"])
        with self.store.connection() as db:
            last = db.execute("SELECT outcome FROM rounds ORDER BY created DESC LIMIT 1").fetchone()
        self.assertEqual(last[0], "incumbent_error")

    def test_earned_endpoint_does_not_transfer_across_scopes_or_revisions(self):
        self.task["agent"] = "specialist"
        manifest, held_out = self.train(self.app())
        self.assertEqual(manifest["profile"], "service")
        self.assertEqual(set(self.endpoint.requests), held_out)
        self.endpoint.requests.clear()
        app = self.app()
        self.assertEqual(app.route("/predict", self.task)["answer"], '{"priority":"high"}')
        self.assertEqual(self.endpoint.requests, [instruction("priority", self.task["prompt"])])
        self.endpoint.requests.clear()
        for field, value in (("scope", "b" * 64), ("agent", "knowledge"), ("job", "intent")):
            self.assertIsNone(app.route("/predict", dict(self.task, **{field: value}))["answer"])
        self.assertIsNone(self.app("v2").route("/predict", self.task)["answer"])
        self.assertEqual(self.endpoint.requests, [])
