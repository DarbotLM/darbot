"""Train and examine candidates in disposable workers. Only the parent publishes."""
import json
import re
import shutil
import time
import uuid

from . import cpu, endpoints, qwen
from .jobs import compact, instruction, valid
from .profiles import Catalog, fingerprint
from .store import Store


def backend_id(base):
    if isinstance(base, Catalog):
        return "adaptive-v1"
    if base is None:
        return "cpu-v1"
    qwen.check_base(base, "qwen")
    return "qwen-v1-" + fingerprint(base)


def artifact(store, model):
    if not re.fullmatch("[a-f0-9]{32}", model):
        raise ValueError("Invalid version")
    return store.models / model


def binding(store, profiles, model, job):
    """A matching profile name alone is insufficient to load an earned model."""
    path = artifact(store, model)
    record = json.loads((path / "manifest").read_text("utf8"))
    if record["job"] != job or record["engine"] != store.engine:
        raise ValueError("Model identity mismatch")
    if "profile" not in record and store.engine != "adaptive-v1":
        return profiles[0], record  # Original single-backend manifest
    for profile in profiles:
        if (not profile.issue and profile.name == record["profile"]
                and profile.fingerprint == record["fingerprint"]):
            return profile, record
    raise ValueError("Profile is unavailable or has changed")


def load(store, profiles, model, job, *, exam=False):
    profile, record = binding(store, profiles, model, job)
    path = artifact(store, model)
    if record["sha256"] != fingerprint(path):
        raise ValueError("Artifact checksum mismatch")
    if profile.kind == "cpu":
        return cpu.load(path, job)
    if profile.kind in endpoints.KINDS:
        predict = endpoints.load(profile.kind, profile.port, profile.model, strict=exam)
    else:
        predict = qwen.load(profile.base, None if record.get("frozen") else path, job,
                            family=profile.family, trainer=profile.trainer)
    return lambda prompt: predict(instruction(job, prompt))


def compare(old, new):
    if len(new) < 20 or len(old) != len(new):
        raise ValueError("Insufficient paired answers")
    wins = sum(b and not a for a, b in zip(old, new))
    losses = sum(a and not b for a, b in zip(old, new))
    passed = sum(new) * 10 >= len(new) * 9 and wins > losses
    return dict(nexam=len(new), old_hits=sum(old), hits=sum(new), wins=wins, losses=losses,
                outcome="promoted" if passed else "retained")


def prepare(store, profile, job, model, mode, pairs, cancelled):
    path = artifact(store, model)
    path.mkdir(mode=0o700)
    count = 0
    if mode == "fit":
        if profile.kind == "cpu":
            pairs = pairs[:512]
            cpu.train(path, job, pairs, cancelled)
        else:
            if profile.trainer == "unsloth":
                qwen.prepare_unsloth()
            fits = qwen.fits(profile.base, job, family=profile.family)
            formatted = ((instruction(job, text), answer) for text, answer in pairs)
            pairs = [pair for pair in formatted if fits(*pair)][:512]
            if len(pairs) < 40 or len({answer for _, answer in pairs}) < 2:
                raise ValueError("Insufficient eligible examples")
            qwen.train(profile.base, path, job, pairs, cancelled, family=profile.family,
                       trainer=profile.trainer, adapter=profile.adapter)
        count = len(pairs)
    record = dict(job=job, engine=store.engine, sha256=fingerprint(path), profile=profile.name,
                  fingerprint=profile.fingerprint, kind=profile.kind, frozen=mode == "base",
                  family=profile.family, trainer=profile.trainer, adapter=profile.adapter)
    (path / "manifest").write_text(compact(record), encoding="utf8")
    return {"ntrain": count}


def worker(root, engine, profile, job, model, mode, pairs, cancel, results):
    try:
        store = Store(root, engine)
        if mode == "score":
            predict = load(store, (profile,), model, job, exam=True)
            scores = []
            for prompt, expected in pairs:
                if cancel.is_set():
                    raise InterruptedError
                answer = valid(job, prompt, predict(prompt))
                scores.append(answer == expected)
            report = {"scores": scores}
        else:
            report = prepare(store, profile, job, model, mode, pairs, cancel.is_set)
    except InterruptedError:
        return
    except Exception as error:
        report = {"error": type(error).__name__}
    results.send(report)
    results.close()


def isolated(school, context, profile, job, model, mode, rows):
    """Keep Unsloth patches and GPU allocations out of other candidates and serving."""
    store = school.store
    receive, send = context.Pipe(duplex=False)
    cancel = context.Event()
    process = context.Process(target=worker, args=(
        store.root, store.engine, profile, job, model, mode, rows, cancel, send))
    try:
        if school.changed.is_set():
            raise InterruptedError
        process.start()
        send.close()
        deadline = time.monotonic() + 4 * 3600
        while process.is_alive():
            if school.changed.wait(0.1) or time.monotonic() > deadline:
                cancel.set()
                process.join(0.5)
                if school.changed.is_set():
                    raise InterruptedError
                return {"error": "Deadline"}
        process.join()
        if process.exitcode == 0 and receive.poll():
            try:
                return receive.recv()
            except EOFError:
                pass
        return {"error": "WorkerExit"}
    finally:
        if process.pid and process.is_alive():
            process.kill()
            process.join()
        send.close()
        receive.close()


def run_round(school, work, context):
    """Score each provider on identical held-out rows. A tie keeps the incumbent."""
    store = school.store
    job = work["job"]
    profiles = school.catalog.select(work["agent"], job)
    train = [tuple(row) for row in store.snapshot(work, False)]
    exam = [tuple(row) for row in store.snapshot(work, True)[:96]]
    attempts = []
    staged = set()
    best = None
    old = [False] * len(exam)
    current = None
    try:
        if len(train) < 40 or len(exam) < 20 or min(len({a for _, a in items}) for items in (train, exam)) < 2:
            store.finish(work, uuid.uuid4().hex, dict(outcome="insufficient_diversity", ntrain=len(train),
                                                       nexam=len(exam)))
            return
        if work["active"]:
            try:
                current, _ = binding(store, profiles, work["active"], job)
            except (ValueError, KeyError, OSError):
                attempts.append(dict(mode="incumbent", error="UnavailableBinding"))
            if current:
                prior = isolated(school, context, current, job, work["active"], "score", exam)
                if "error" in prior:
                    # A runtime failure isn't evidence that a challenger improved quality.
                    store.finish(work, uuid.uuid4().hex, dict(outcome="incumbent_error", trials=[prior]))
                    return
                old = prior["scores"]
                attempts.append(dict(profile=current.name, mode="incumbent", hits=sum(old)))

        for profile in profiles:
            if profile.issue:
                attempts.append(dict(profile=profile.name, error=profile.issue))
                continue
            if profile.kind in endpoints.KINDS:
                if profile == current:
                    continue  # Same immutable endpoint, already examined above.
                modes = ["endpoint"]
            elif profile.base and not current:
                modes = ["base", "fit"]
            else:
                modes = ["fit"]
            for mode in modes:
                model = uuid.uuid4().hex
                staged.add(model)
                trial = dict(profile=profile.name, fingerprint=profile.fingerprint, mode=mode)
                attempts.append(trial)
                try:
                    if mode == "fit":
                        trained = isolated(school, context, profile, job, model, mode, train)
                    else:
                        trained = prepare(store, profile, job, model, mode, [], school.changed.is_set)
                    trial.update(trained)
                    if "error" in trial:
                        continue
                    scored = isolated(school, context, profile, job, model, "score", exam)
                    if "error" in scored:
                        trial.update(scored)
                        continue
                    comparison = compare(old, scored["scores"])
                    trial.update({k: v for k, v in comparison.items() if k != "outcome"})
                    trial["qualified"] = comparison["outcome"] == "promoted"
                    if best is None or trial["hits"] > best[1]["hits"]:
                        best = (model, trial)
                except InterruptedError:
                    raise
                except Exception as error:
                    trial["error"] = type(error).__name__

        if best:
            candidate, winner = best
            result = dict(winner, outcome="promoted" if winner["qualified"] else "retained")
            winner["selected"] = winner["qualified"]
            if result["outcome"] == "promoted" and winner["mode"] == "base":
                result["outcome"] = "promoted_base"
        else:
            candidate = uuid.uuid4().hex
            result = dict(outcome="retained" if current and len(attempts) == 1 else "unavailable",
                          old_hits=sum(old), nexam=len(exam))
        result["trials"] = attempts
        with school.lock:
            if school.changed.is_set():
                return
            keep = store.finish(work, candidate, result)
            if keep:
                staged.remove(candidate)
        if keep and work["previous"]:
            shutil.rmtree(artifact(store, work["previous"]), ignore_errors=True)
    except InterruptedError:
        return
    finally:
        for model in staged:
            shutil.rmtree(artifact(store, model), ignore_errors=True)
