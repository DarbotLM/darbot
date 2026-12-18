"""Small CPU baseline. Multiclass logistic regression trained by SGD, no downloads."""
import json
import math
import random
import re
from collections import defaultdict

from .jobs import CHOICES, FIELDS, IDENTIFIER, compact, digest, field


def _features(text):
    words = re.findall(r"[\w-]+", text.casefold())
    grams = set(words) | {f"{a} {b}" for a, b in zip(words, words[1:])}
    # Bound memory per example and avoid storing literal snippets as model keys.
    return [digest(token)[:8] for token in sorted(grams)[:128]]


def _tokens(text):
    for match in IDENTIFIER.finditer(text):
        prefix = re.findall(r"\w+", text[:match.start()].lower())[-3:]
        token = match.group()
        context = " ".join(prefix) + (" numeric" if any(c.isdigit() for c in token) else " word")
        yield token, _features(context)


def _probabilities(weights, features, count):
    logits = [0.] * count
    scale = 1 / math.sqrt(max(1, len(features)))
    for feature in features:
        row = weights.get(feature)
        if row:
            for i, value in enumerate(row):
                logits[i] += value * scale
    peak = max(logits)
    exps = [math.exp(v - peak) for v in logits]
    total = sum(exps)
    return [v / total for v in exps]


def train(dest, job, pairs, cancelled):
    labels = (*FIELDS, None) if job == "extract" else CHOICES[job]
    rows = []
    for prompt, encoded in pairs:
        answer = json.loads(encoded)
        if job == "extract":
            known = {value: name for name, value in answer.items() if value is not None}
            for token, features in _tokens(prompt):
                rows.append((features, labels.index(known.get(token))))
        else:
            rows.append((_features(prompt), labels.index(answer[field(job)])))
    if not rows or len({label for _, label in rows}) < 2:
        raise ValueError("insufficient class diversity")
    rng = random.Random(42)
    weights = defaultdict(lambda: [0.] * len(labels))
    for epoch in range(24):
        rng.shuffle(rows)
        for features, target in rows:
            if cancelled():
                raise InterruptedError
            probs = _probabilities(weights, features, len(labels))
            step = 0.8 / math.sqrt((1 + epoch / 8) * max(1, len(features)))
            for feature in features:
                for index, probability in enumerate(probs):
                    weights[feature][index] += step * ((index == target) - probability)
    (dest / "weights.json").write_text(compact(dict(weights)), encoding="utf8")


def load(dest, job):
    weights = json.loads((dest / "weights.json").read_text(encoding="utf8"))
    labels = (*FIELDS, None) if job == "extract" else CHOICES[job]

    def predict(prompt):
        if job != "extract":
            scores = _probabilities(weights, _features(prompt), len(labels))
            if max(scores) < 0.75:
                return None
            return compact({field(job): labels[scores.index(max(scores))]})
        result = dict.fromkeys(FIELDS)
        for token, features in _tokens(prompt):
            scores = _probabilities(weights, features, len(labels))
            if max(scores) < 0.75:
                return None
            name = labels[scores.index(max(scores))]
            if name:
                if result[name] not in (None, token):
                    return None
                result[name] = token
        return compact(result)

    return predict
