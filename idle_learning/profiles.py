"""A profile names a model, how to fit it and how to run it. No dynamic imports."""
import hashlib
import importlib.util
import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import qwen, endpoints
from .jobs import JOBS, compact, digest

ENDPOINTS = endpoints.KINDS


def fingerprint(directory: Path):
    hashes = {}
    for path in sorted(directory.iterdir()):
        if path.is_file() and path.suffix in (".json", ".safetensors", ".txt", ".jinja", ".model"):
            with path.open("rb") as stream:
                hashes[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest(compact(hashes))


@dataclass(frozen=True)
class Profile:
    name: str
    kind: str
    fingerprint: str
    base: Path | None = None
    family: str = ""
    trainer: str = ""
    adapter: str = ""
    port: int = 0
    model: str = ""
    issue: str = ""

    def summary(self):
        required = []
        if self.base:
            required = ["torch", "transformers", "peft"]
            if self.trainer == "unsloth":
                required.append("unsloth")
        return dict(profile=self.name, kind=self.kind, family=self.family or None,
                    trainer=self.trainer or None, adapter=self.adapter or None,
                    trainable=self.kind not in ENDPOINTS, fingerprint=self.fingerprint,
                    issue=self.issue or None, missing=[p for p in required if not importlib.util.find_spec(p)])


@dataclass(frozen=True)
class Catalog:
    profiles: dict[str, Profile]
    default: tuple[str, ...]
    agents: dict[str, dict[str, tuple[str, ...]]]
    source: Path | None = None
    signature: str = ""

    def select(self, agent, job):
        overrides = self.agents.get(agent, {})
        names = overrides.get(job, overrides.get("*", self.default))
        return tuple(self.profiles[name] for name in names)


def _only(row, keys):
    if set(row) != set(keys):
        raise ValueError("Missing or unknown profile fields")


def _parse(name, row, parent, hashes):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name) or not isinstance(row, dict):
        raise ValueError("Invalid profile name or entry")
    kind = row.get("kind")
    if kind == "cpu":
        _only(row, ("kind",))
        return Profile(name, kind, "cpu-v1")
    if kind in ENDPOINTS:
        _only(row, ("kind", "model", "port", "revision"))
        if (type(row["port"]) is not int or not 1 <= row["port"] <= 65535 or row["port"] == 8765
                or not all(isinstance(row[k], str) and row[k].strip() and row[k].isprintable()
                           and len(row[k]) <= 256 for k in ("model", "revision"))
                or row["model"].lower().endswith((":cloud", "-cloud"))):
            raise ValueError(f"{name} needs an explicit local model, port and immutable revision")
        endpoints.load(kind, row["port"], row["model"])  # validate without contacting it
        return Profile(name, kind, digest(compact(row)), port=row["port"], model=row["model"])
    if kind != "transformers":
        raise ValueError(f"Unknown provider for {name}")
    _only(row, ("kind", "base", "family", "trainer", "adapter"))
    family, trainer, adapter = (row[k] for k in ("family", "trainer", "adapter"))
    if not all(isinstance(v, str) for v in (family, trainer, adapter)):
        raise ValueError("Invalid training options")
    qwen.check_options(family, trainer, adapter)
    if not isinstance(row["base"], str) or not row["base"].strip():
        raise ValueError("A local checkpoint directory is required")
    base = (parent / Path(row["base"]).expanduser()).resolve()
    if not base.exists():
        return Profile(name, kind, "", base, family, trainer, adapter, issue="missing_base")
    if not base.is_dir() or not any(base.glob("*.safetensors")):
        raise ValueError(f"{name} requires an unpacked training snapshot")
    qwen.check_base(base, family)
    if base not in hashes:
        hashes[base] = fingerprint(base)
    identity = digest(compact([kind, family, hashes[base], trainer, adapter]))
    return Profile(name, kind, identity, base, family, trainer, adapter)


def read(path: Path):
    def unique(items):
        if len(dict(items)) != len(items):
            raise ValueError("Duplicate configuration key")
        return dict(items)

    text = path.read_text("utf-8-sig")
    config = json.loads(text, object_pairs_hook=unique)
    if not isinstance(config, dict) or set(config) - {"profiles", "default", "agents"}:
        raise ValueError("Unknown configuration keys")
    raw = config.get("profiles")
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 32:
        raise ValueError("Define 1 to 32 profiles")
    hashes = {}
    profiles = {name: _parse(name, row, path.parent, hashes) for name, row in raw.items()}

    def names(items):
        if (not isinstance(items, list) or not 1 <= len(items) <= 8
                or any(not isinstance(k, str) or k not in profiles for k in items)
                or len(set(items)) != len(items)):
            raise ValueError("Expected 1 to 8 unique known profile names")
        return tuple(items)

    agents = config.get("agents", {})
    if not isinstance(agents, dict):
        raise ValueError("agents must map agent IDs to job overrides")
    routes = {}
    for agent, jobs in agents.items():
        if (not agent.strip() or not isinstance(jobs, dict)
                or any(job not in (*JOBS, "*") for job in jobs)):
            raise ValueError("Unknown agent override or job")
        routes[agent] = {job: names(values) for job, values in jobs.items()}
    return Catalog(profiles, names(config.get("default")), routes, path, digest(text))


def single(base, identity):
    # The original CPU and --base entry points remain separate for existing installs.
    profile = (Profile("qwen", "transformers", identity, base, "qwen", "peft", "lora")
               if base else Profile("cpu", "cpu", identity))
    return Catalog({profile.name: profile}, (profile.name,), {})
