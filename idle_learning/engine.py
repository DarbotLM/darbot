"""Run an isolated training round. Only the parent may change serving state."""
import gc
import hashlib
import json
import re
import shutil
import time
import uuid
from pathlib import Path

from . import cpu, qwen
from .jobs import compact, digest, instruction, valid
from .store import Store


def fingerprint(directory: Path):
    hashes = {}
    for path in sorted(directory.iterdir()):
        if path.is_file() and path.suffix in (".json", ".safetensors", ".txt", ".jinja", ".model"):
            with path.open("rb") as stream:
                hashes[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest(compact(hashes))


def backend_id(base):
    if base is None:
        return "cpu-v1"
    if not (base / "config.json").is_file() or not any(base.glob("*.safetensors")):
        raise ValueError("Supply a local Qwen2.5-Instruct safetensors directory")
    return "qwen-v1-" + fingerprint(base)


def artifact(store, model):
    if not re.fullmatch("[a-f0-9]{32}", model):
        raise ValueError("Invalid version")
    return store.models / model


def load(store, base, model, job):
    path = artifact(store, model)
    record = json.loads((path / "manifest").read_text("utf8"))
    if (record["job"] != job or record["engine"] != store.engine
            or record["sha256"] != fingerprint(path)):
        raise ValueError("Model identity mismatch")
    if base is None:
        return cpu.load(path, job)
    predict = qwen.load(base, None if record.get("frozen") else path, job)
    return lambda prompt: predict(instruction(job, prompt))


def compare(old, new):
    if len(new) < 20 or len(old) != len(new):
        raise ValueError("Insufficient paired answers")
    wins = sum(b and not a for a, b in zip(old, new))
    losses = sum(a and not b for a, b in zip(old, new))
    passed = sum(new) * 10 >= len(new) * 9 and wins > losses
    return dict(nexam=len(new), old_hits=sum(old), hits=sum(new), wins=wins, losses=losses,
                outcome="promoted" if passed else "retained")


def evaluate(store, base, work, dest, cancelled):
    job = work["job"]
    fits = qwen.fits(base, job) if base else None

    def samples(exam, cap):
        pairs = []
        for prompt, target in store.snapshot(work, exam):
            if not fits or fits(instruction(job, prompt), target):
                pairs.append((prompt, target))
                if len(pairs) == cap:
                    break
        return pairs

    train = samples(False, 512)
    exam = samples(True, 96)
    if (len(train) < 40 or len(exam) < 20 or len({a for _, a in train}) < 2
            or len({a for _, a in exam}) < 2):
        return dict(outcome="insufficient_diversity_or_tokens", ntrain=len(train), nexam=len(exam))

    def grade(predict):
        scores = []
        for prompt, expected in exam:
            if cancelled():
                raise InterruptedError
            scores.append(valid(job, prompt, predict(prompt)) == expected)
        return scores

    # Sequential loading keeps only one set of frozen weights resident at a time.
    if work["active"]:
        old = grade(load(store, base, work["active"], job))
    elif base:
        frozen = qwen.load(base, None, job)
        old = grade(lambda text: frozen(instruction(job, text)))
        del frozen
    else:
        # No CPU classifier exists before the first round. Abstention earns zero.
        old = [False] * len(exam)
    gc.collect()
    if base:
        formatted = [(instruction(job, prompt), answer) for prompt, answer in train]
        qwen.train(base, dest, job, formatted, cancelled)
    else:
        cpu.train(dest, job, train, cancelled)
    gc.collect()
    manifest = dict(job=job, engine=store.engine, sha256=fingerprint(dest))
    (dest / "manifest").write_text(compact(manifest), encoding="utf8")
    scores = grade(load(store, base, dest.name, job))
    result = compare(old, scores)
    # If vanilla Qwen already passes the first exam, a tie or a worse
    # fine-tune should retain that base instead of discarding its earned job.
    if (base and not work["active"] and result["outcome"] == "retained"
            and sum(old) * 10 >= len(old) * 9):
        shutil.rmtree(dest)
        dest.mkdir(mode=0o700)
        manifest.update(frozen=True, sha256=fingerprint(dest))
        (dest / "manifest").write_text(compact(manifest), encoding="utf8")
        result["outcome"] = "promoted_base"
    return dict(ntrain=len(train), **result)


def worker(root, engine, base, work, candidate, cancel, results):
    try:
        store = Store(root, engine)
        dest = artifact(store, candidate)
        dest.mkdir(mode=0o700)
        report = evaluate(store, base, work, dest, cancel.is_set)
    except InterruptedError:
        return
    except Exception as error:
        # Do not put prompts, responses, or filesystem paths into diagnostics.
        report = {"outcome": "failed_" + type(error).__name__}
    results.send(report)
    results.close()


def run_round(school, work, context):
    """Bound preemption even during a long GPU operation or model initialization."""
    store = school.store
    candidate = uuid.uuid4().hex
    receive, send = context.Pipe(duplex=False)
    cancel = context.Event()
    process = context.Process(target=worker, daemon=True, args=(
        store.root, store.engine, school.base, work, candidate, cancel, send))
    keep = False
    try:
        process.start()
        send.close()
        deadline = time.monotonic() + 4 * 3600
        while process.is_alive():
            if school.changed.wait(0.2) or time.monotonic() > deadline:
                cancel.set()
                process.join(0.5)
                if process.is_alive():
                    process.kill()
                process.join()
                return
        process.join()
        report = {"outcome": "worker_exit"}
        if process.exitcode == 0 and receive.poll():
            try:
                report = receive.recv()
            except EOFError:
                pass
        with school.lock:
            if school.changed.is_set():
                return
            keep = store.finish(work, candidate, report)
        if keep and work["previous"]:
            shutil.rmtree(artifact(store, work["previous"]), ignore_errors=True)
    finally:
        if process.pid and process.is_alive():
            process.kill()
            process.join()
        send.close()
        receive.close()
        if not keep:
            shutil.rmtree(artifact(store, candidate), ignore_errors=True)
