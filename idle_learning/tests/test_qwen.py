"""Local adapter mechanics, independent of the production job exams."""

import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path

from idle_learning import qwen


class WorkerGuards(unittest.TestCase):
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
            base, dest = Path(root) / "base", Path(root) / "adapter"
            dest.mkdir()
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

            qwen.train(base, dest, "intent", [("delay", "shipping")], lambda: False)
            weights = load_file(str(dest / "adapter_model.safetensors"))
            # PEFT initializes B to zero. A nonzero B requires an optimizer update.
            self.assertTrue(any("lora_B" in k and t.count_nonzero().item() for k, t in weights.items()))
            self.assertTrue(all(torch.isfinite(t).all() for t in weights.values()))
            self.assertEqual(hashlib.sha256((base / "model.safetensors").read_bytes()).digest(), digest)
            for adapter in (None, dest):
                predict = qwen.load(base, adapter, "intent")
                self.assertIsNone(predict("delay " * 768))
                # Random initialization checks greedy reproducibility, not task quality.
                self.assertEqual(predict("delay"), predict("delay"))
