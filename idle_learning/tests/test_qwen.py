"""Local adapter mechanics, independent of the production job exams."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from idle_learning import qwen


class WorkerGuards(unittest.TestCase):
    def test_supported_combinations(self):
        for family in qwen.MODEL_TYPES:
            qwen.check_options(family, "peft", "lora")
            if family != "bitnet":
                for adapter in ("ia3", "dora"):
                    qwen.check_options(family, "peft", adapter)
        for family in ("qwen", "llama"):
            qwen.check_options(family, "unsloth", "lora")
        for options in (("qwen", "unsloth", "dora"), ("phi", "unsloth", "lora"),
                        ("bitnet", "peft", "ia3"), ("qwen", "peft", "unknown")):
            with self.assertRaises(ValueError):
                qwen.check_options(*options)

    def test_mismatched_and_deployment_only_bases(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            config = path / "config.json"
            config.write_text(json.dumps({"model_type": "llama"}), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "mismatch"):
                qwen.check_base(path, "gemma")
            with self.assertRaisesRegex(ValueError, "safetensors"):
                qwen.check_base(path, "llama")
            config.write_text(json.dumps({
                "model_type": "llama", "quantization_config": {"quant_method": "gptq"},
            }), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "quantization"):
                qwen.check_base(path, "llama")
            quant = {"quant_method": "bitnet", "linear_class": "autobitlinear",
                     "quantization_mode": "offline"}
            metadata = {"model_type": "bitnet", "torch_dtype": "bfloat16",
                        "quantization_config": quant}
            config.write_text(json.dumps(metadata), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "master"):
                qwen.check_base(path, "bitnet")
            # Changing metadata alone cannot make packed byte weights trainable.
            quant["quantization_mode"] = "online"
            config.write_text(json.dumps(metadata), encoding="utf8")
            header = json.dumps({"q_proj.weight": {"dtype": "U8", "shape": [1],
                                                    "data_offsets": [0, 1]}}).encode()
            (path / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"\0")
            with self.assertRaisesRegex(ValueError, "non-master"):
                qwen.check_base(path, "bitnet")

    def test_preempted_before_model_load(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            with self.assertRaises(InterruptedError):
                qwen.train(path, path, "intent", [("a", "b")], lambda: True)
            self.assertEqual(list(path.iterdir()), [])

    def test_refuse_empty_or_excessive_input_and_existing_artifacts(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            for length in (0, 513):
                with self.assertRaises(ValueError):
                    qwen.train(path, path, "intent", [("a", "b")] * length, lambda: False)
            saved = path / "adapter_model.safetensors"
            saved.touch()
            with self.assertRaises(ValueError):
                qwen.train(path, path, "intent", [("a", "b")], lambda: False)
            self.assertEqual(saved.stat().st_size, 0)


@unittest.skipUnless(
    all(importlib.util.find_spec(package) for package in ("torch", "transformers", "peft")),
    "Install idle_learning/requirements-qwen.txt to run the offline LoRA integration test",
)
class LocalQwen(unittest.TestCase):
    def test_real_gradient_saved_reload_and_base_unchanged(self):
        import torch
        from safetensors.torch import load_file
        from tokenizers import Tokenizer, models, pre_tokenizers
        from transformers import PreTrainedTokenizerFast, Qwen2Config, Qwen2ForCausalLM

        with tempfile.TemporaryDirectory() as root:
            base = Path(root) / "base"
            vocab = {"<unk>": 0, "<eos>": 1, "assistant": 2, "delay": 3, "shipping": 4}
            words = Tokenizer(models.WordLevel(vocab, unk_token="<unk>"))
            words.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
            tokenizer = PreTrainedTokenizerFast(
                tokenizer_object=words, unk_token="<unk>", eos_token="<eos>",
                chat_template="{{ messages[0]['content'] }} assistant",
            )
            tokenizer.save_pretrained(base)
            torch.manual_seed(123)
            tiny = Qwen2ForCausalLM(Qwen2Config(
                vocab_size=len(vocab), hidden_size=16, intermediate_size=32,
                num_hidden_layers=1, num_attention_heads=2, num_key_value_heads=2,
                max_position_embeddings=1024, eos_token_id=1, bos_token_id=0,
            ))
            tiny.save_pretrained(base, safe_serialization=True)
            original = (base / "model.safetensors").read_bytes()
            digest = hashlib.sha256(original).digest()

            eligible = qwen.fits(base, "intent")
            self.assertTrue(eligible("delay", "shipping"))
            self.assertFalse(eligible("delay " * 768, "shipping"))
            self.assertFalse(eligible("delay", "shipping " * 128))
            self.assertFalse(eligible("delay <eos>", "shipping"))
            self.assertEqual(qwen._example(tokenizer, "delay", "shipping"), ([3, 2, 4], [4, 1]))

            for adapter in ("lora", "dora", "ia3"):
                with self.subTest(adapter=adapter):
                    dest = Path(root) / adapter
                    dest.mkdir()
                    qwen.train(base, dest, "intent", [("delay", "shipping")], lambda: False,
                               adapter=adapter)
                    weights = load_file(str(dest / "adapter_model.safetensors"))
                    self.assertTrue(all(torch.isfinite(t).all() for t in weights.values()))
                    # PEFT initializes LoRA B to zero and IA3 to identity.
                    if adapter == "ia3":
                        self.assertTrue(any("ia3_" in k and (t != 1).any() for k, t in weights.items()))
                    else:
                        self.assertTrue(any("lora_B" in k and t.count_nonzero() for k, t in weights.items()))
                    self.assertEqual(any("magnitude" in k for k in weights), adapter == "dora")
                    predict = qwen.load(base, dest, "intent")
                    self.assertIsNone(predict("delay " * 768))
                    # Random initialization checks greedy reproducibility, not task quality.
                    self.assertEqual(predict("delay"), predict("delay"))
            self.assertEqual(hashlib.sha256((base / "model.safetensors").read_bytes()).digest(), digest)
            self.assertIsNone(qwen.load(base, None, "intent")("delay " * 768))
