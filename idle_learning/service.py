"""Loopback-only inference and activity signals. Administrative controls stay offline."""
import gc
import hmac
import json
import multiprocessing
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import engine, profiles
from .jobs import compact, digest


class School:
    def __init__(self, store, base, quiet):
        self.store, self.quiet = store, quiet
        self.catalog = base if isinstance(base, profiles.Catalog) else profiles.single(base, store.engine)
        self.source = self.catalog.source
        self.signature = self.catalog.signature
        self.lock = threading.Lock()
        self.device = threading.Lock()
        self.changed = threading.Event()
        self.stop = threading.Event()
        self.leases = {}
        self.last = time.monotonic()
        self.predictor = None
        self.cached = None
        self.training = False

    def refresh(self):
        """Install one validated configuration between rounds, evicting old weights."""
        if not self.source:
            return
        try:
            signature = digest(self.source.read_text("utf-8-sig"))
        except (OSError, UnicodeError):
            signature = "unreadable"
        if self.signature == signature:
            return
        # The watcher is the only writer. Keep serving on the teacher while
        # computing checkpoint hashes. Never reuse a loaded profile on a change.
        if not self.device.acquire(blocking=False):
            return
        try:
            self.release_model()
            self.catalog = None
            self.signature = signature
            try:
                self.catalog = profiles.read(self.source)
                self.signature = self.catalog.signature
                print("Idle learning profiles reloaded", flush=True)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                print("Invalid profile change. Using teacher until corrected.", flush=True)
        finally:
            self.device.release()

    def activity(self, path, body):
        with self.lock:
            self.last = time.monotonic()
            self.changed.set()
            if path in ("/begin", "/end"):
                lease = str(uuid.UUID(body["lease"]))
                if path == "/begin":
                    self.leases[lease] = self.last + 90
                else:
                    self.leases.pop(lease, None)

    def release_model(self):
        self.predictor = self.cached = None
        gc.collect()
        # A child trainer cannot reuse GPU blocks cached in the parent.
        torch = sys.modules.get("torch")
        if torch and torch.cuda.is_initialized():
            torch.cuda.empty_cache()

    def infer(self, agent, model, job, prompt):
        if not self.catalog or not self.device.acquire(blocking=False):
            return None
        answer = None

        def predict():
            nonlocal answer
            try:
                if self.cached != model:
                    self.release_model()
                    choices = self.catalog.select(agent, job)
                    self.predictor = engine.load(self.store, choices, model, job)
                    self.cached = model
                answer = self.predictor(prompt)
            except Exception as error:
                print("Local inference unavailable", type(error).__name__, flush=True)
            finally:
                self.device.release()

        # Both clients wait five seconds. Cold starts can outlive this turn,
        # but should not prevent collecting a valid teacher response.
        thread = threading.Thread(target=predict, daemon=True)
        try:
            thread.start()
        except Exception:
            self.device.release()
            raise
        thread.join(4)
        return None if thread.is_alive() else answer

    def route(self, path, body):
        if path not in ("/begin", "/end", "/predict", "/observe"):
            raise ValueError("unknown endpoint")
        self.activity(path, body)
        if path == "/predict":
            return self.store.predict(body, lambda *args: self.infer(body["agent"], *args))
        if path == "/observe":
            return {"saved": self.store.observe(body)}
        return {}

    def claim(self):
        with self.lock:
            now = time.monotonic()
            self.leases = {key: expiry for key, expiry in self.leases.items() if expiry > now}
            if self.leases or now - self.last < self.quiet or self.stop.is_set():
                return None
            work = self.store.next_job()
            if work:
                self.changed.clear()
            return work

    def watch(self):
        context = multiprocessing.get_context("spawn")
        while not self.stop.wait(2):
            try:
                self.refresh()
                if not self.catalog:
                    continue
                work = self.claim()
                if work and self.device.acquire(blocking=False):
                    try:
                        self.release_model()
                        self.training = True
                        engine.run_round(self, work, context)
                    finally:
                        self.training = False
                        self.device.release()
            except Exception as error:
                print("Idle round unavailable", type(error).__name__, flush=True)
                self.stop.wait(30)


def handler(school, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def do_POST(self):
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                       ("Bearer " + token).encode()):
                self.send_error(401)
                return
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 65536 or self.headers.get_content_type() != "application/json":
                    raise ValueError("invalid request")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("invalid object")
                result = compact(school.route(self.path, data)).encode()
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                self.send_error(400)
                return
            except Exception:
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(result)

    return Handler


def serve(school, token):
    if not token or len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
        raise SystemExit("DARBOT_LEARNING_TOKEN must contain at least 32 printable non-space ASCII characters")
    with ThreadingHTTPServer(("127.0.0.1", 8765), handler(school, token)) as http:
        thread = threading.Thread(target=school.watch, daemon=True)
        thread.start()
        print("Idle learning listening on 127.0.0.1:8765", school.store.engine, flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            school.stop.set()
            school.changed.set()
            thread.join()
