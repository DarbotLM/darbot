import json
import tempfile
import unittest
from pathlib import Path

from idle_learning import profiles
from idle_learning.store import Store


class Configuration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "profiles.json"
        self.base = {"kind": "transformers", "family": "qwen", "adapter": "lora",
                     "trainer": "peft", "base": "./missing"}
        self.data = {"profiles": {"edge": {"kind": "cpu"}, "student": self.base},
                     "default": ["student", "edge"]}

    def read(self, data):
        self.path.write_text(json.dumps(data), encoding="utf8")
        return profiles.read(self.path)

    def test_exact_job_then_wildcard_then_default(self):
        config = self.read(dict(self.data, agents={"agent-a": {"*": ["edge"], "intent": ["student"]}}))
        self.assertEqual(config.select("agent-a", "priority")[0].name, "edge")
        self.assertEqual(config.select("agent-a", "intent")[0].issue, "missing_base")
        self.assertEqual(len(config.select("agent-b", "intent")), 2)

    def test_reject_unsupported_or_ambiguous_settings(self):
        for data in [
            dict(self.data, default=["unknown"]), dict(self.data, default=["edge", "edge"]),
            dict(self.data, agents={"a": {"run": ["edge"]}}), dict(self.data, host="example.test"),
            dict(self.data, profiles={"student": dict(self.base, family="bitnet", adapter="dora"),
                                      "edge": {"kind": "cpu"}}),
            dict(self.data, profiles={"student": dict(self.base, trainer="unsloth", adapter="ia3"),
                                      "edge": {"kind": "cpu"}}),
        ]:
            with self.assertRaises(ValueError):
                self.read(data)
        self.path.write_text('{"profiles": {}, "profiles": {"x": {"kind":"cpu"}}, "default":["x"]}')
        with self.assertRaises(ValueError):
            profiles.read(self.path)

    def test_identity_changes_on_weight_or_adapter_change(self):
        # A minimal safetensors header exercises metadata and byte hashing only.
        path = self.root / "missing"
        path.mkdir()
        (path / "config.json").write_text('{"model_type":"qwen2"}', encoding="utf8")
        header = b'{"test.weight":{"dtype":"F32","shape":[1],"data_offsets":[0,4]}}'
        tensor = path / "model.safetensors"
        tensor.write_bytes(len(header).to_bytes(8, "little") + header + bytes(4))
        initial = self.read(self.data).profiles["student"].fingerprint
        self.base["adapter"] = "dora"
        other = self.read(self.data).profiles["student"].fingerprint
        tensor.write_bytes(tensor.read_bytes()[:-1] + b"\x01")
        changed = self.read(self.data).profiles["student"].fingerprint
        self.assertEqual(len({initial, other, changed}), 3)

    def test_deleted_bucket_cannot_publish_pre_deletion_snapshot(self):
        store = Store(self.root, "adaptive-v1")
        sample = dict(scope="a" * 64, agent="new", job="intent", prompt="ticket")
        store.predict(sample, None)
        work = dict(store.status()[0], latest=42)
        store.control(work["id"], "forget")
        store.predict(sample, None)
        self.assertFalse(store.finish(work, "old-version", {"outcome": "promoted"}))
        self.assertIsNone(store.status()[0]["active"])
