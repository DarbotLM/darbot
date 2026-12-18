"""Exercise the wire contracts against a real loopback listener, without model weights."""
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from idle_learning import endpoints
from idle_learning.jobs import instruction, valid


MODEL = "lab/v1:release"
OUTPUT = '{"priority":"high"}'
MESSAGE = {"role": "assistant", "content": OUTPUT}
CHOICE = {"finish_reason": "stop", "message": MESSAGE}
CHAT = {"model": MODEL, "choices": [CHOICE]}
OLLAMA = {"model": MODEL, "done": True, "done_reason": "stop", "message": MESSAGE}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, data, self.headers))
        response, status, delay = self.server.reply
        body = response if isinstance(response, bytes) else json.dumps(response).encode()
        if delay:
            time.sleep(delay)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if status == 307:
            self.send_header("Location", "/unexpected")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # The timeout and size tests close the connection early.


class LocalEndpoints(unittest.TestCase):
    def setUp(self):
        server = self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = server.server_port
        server.calls = []
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def run_request(self, kind, reply, status=200, delay=0, strict=False):
        self.server.reply = (reply, status, delay)
        client = endpoints.load(kind, self.port, MODEL, strict=strict)
        return client(instruction("priority", "Interruption au café"))

    def test_wire_requests_and_responses(self):
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": "",
                                     "DARBOT_LEARNING_TOKEN": "must stay private"}):
            for kind in endpoints.KINDS:
                ollama = kind == "ollama"
                text = self.run_request(kind, OLLAMA if ollama else CHAT)
                self.assertEqual(valid("priority", "Interruption au café", text), OUTPUT)
                path, payload, headers = self.server.calls[-1]
                self.assertEqual(path, "/api/chat" if ollama else "/v1/chat/completions")
                self.assertNotIn("Authorization", headers)
                self.assertEqual(payload["model"], MODEL)
                self.assertIs(payload["stream"], False)
                self.assertEqual(payload["messages"], [
                    {"role": "user", "content": instruction("priority", "Interruption au café")}
                ])
                self.assertNotIn("tools", payload)
                if ollama:
                    self.assertEqual(payload["options"], {"temperature": 0, "num_predict": 128})
                else:
                    self.assertEqual(payload["max_tokens"], 128)
                    self.assertEqual(payload["temperature"], 0)

    def test_fail_closed_on_incomplete_or_untrusted_results(self):
        for kind, base in [("ollama", OLLAMA), ("bitnet.cpp", CHAT)]:
            for reply in (dict(base, model="replacement"), dict(base, error="bad"),
                          b'{"model":"a","model":"b"}', b"bad", b"[" * 65537, [], None):
                self.assertIsNone(self.run_request(kind, reply))
            for changed in ({"tool_calls": [{}]}, {"function_call": {"name": "run"}},
                            {"refusal": "declined"}, {"role": "user"}, {"content": []},
                            {"content": "x"*2001}, {"content": " "}):
                message = dict(MESSAGE, **changed)
                reply = (dict(base, message=message) if kind == "ollama"
                         else dict(base, choices=[dict(CHOICE, message=message)]))
                self.assertIsNone(self.run_request(kind, reply))
        for reply in (dict(OLLAMA, done=False), dict(OLLAMA, done_reason="length")):
            self.assertIsNone(self.run_request("ollama", reply))
        for choices in ([], [CHOICE, CHOICE], [dict(CHOICE, finish_reason="length")]):
            self.assertIsNone(self.run_request("openai-local", dict(CHAT, choices=choices)))

    def test_timeouts_redirects_and_errors_abstain(self):
        for status in (307, 500):
            self.assertIsNone(self.run_request("llama.cpp", CHAT, status))
        with patch.object(endpoints, "TIMEOUT", 0.05):
            self.assertIsNone(self.run_request("llama.cpp", CHAT, delay=0.15))
        self.assertEqual(len(self.server.calls), 3)

    def test_invalid_configuration_and_oversized_prompts_never_connect(self):
        for port in (0, -1, 65536, 8765, True, "8080"):
            with self.assertRaises(ValueError):
                endpoints.load("ollama", port, MODEL)
        for model in ("", " local", "a:cloud", "a:3b-cloud", "https://other", "x\ny"):
            with self.assertRaises(ValueError):
                endpoints.load("ollama", self.port, model)
        with self.assertRaises(ValueError):
            endpoints.load("openai", self.port, MODEL)
        predict = endpoints.load("ollama", self.port, MODEL)
        for prompt in ("", "x"*8001):
            self.assertIsNone(predict(prompt))
        self.assertFalse(self.server.calls)

    def test_strict_exam_rejects_unavailable_endpoints(self):
        for status in (307, 401, 503):
            with self.assertRaises(endpoints.EndpointUnavailable):
                self.run_request("bitnet.cpp", CHAT, status, strict=True)
        with patch.object(endpoints, "TIMEOUT", 0.05), self.assertRaises(endpoints.EndpointUnavailable):
            self.run_request("llama.cpp", CHAT, delay=0.15, strict=True)
        with patch.object(endpoints.HTTPConnection, "connect", side_effect=ConnectionRefusedError):
            with self.assertRaises(endpoints.EndpointUnavailable):
                self.run_request("openai-local", CHAT, strict=True)
        for kind, malformed in (
            ("ollama", dict(OLLAMA, model="unexpected")),
            ("ollama", dict(OLLAMA, done=False)),
            ("ollama", dict(OLLAMA, message={})),
            ("openai-local", dict(CHAT, choices=[])),
            ("openai-local", dict(CHAT, choices=[dict(CHOICE, finish_reason=None)])),
            ("bitnet.cpp", dict(CHAT, model="replaced")),
            ("llama.cpp", b"bad"),
            ("llama.cpp", b"x"*65537),
        ):
            with self.assertRaises(endpoints.EndpointUnavailable):
                self.run_request(kind, malformed, strict=True)

    def test_strict_exam_keeps_model_misses_distinct_from_outages(self):
        message = dict(MESSAGE, content="I cannot determine the priority.")
        for kind, reply in (
            ("ollama", dict(OLLAMA, message=message)),
            ("bitnet.cpp", dict(CHAT, choices=[dict(CHOICE, message=message)])),
        ):
            text = self.run_request(kind, reply, strict=True)
            self.assertEqual(text, message["content"])
            self.assertIsNone(valid("priority", "request", text))
        self.assertIsNone(self.run_request("ollama", dict(OLLAMA, done_reason="length"), strict=True))
        tools = dict(CHAT, choices=[dict(CHOICE, finish_reason="tool_calls")])
        self.assertIsNone(self.run_request("llama.cpp", tools, strict=True))
