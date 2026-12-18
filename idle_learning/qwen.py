"""Local causal LM adapters. The caller owns the split and promotion."""

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from random import Random

from .jobs import JOBS

PROMPT_TOKENS = 768
ANSWER_TOKENS = 128
MODEL_TYPES = {
    "qwen": ("qwen2", "qwen3"),
    "llama": ("llama",),
    "gemma": ("gemma", "gemma2", "gemma3_text"),
    "phi": ("phi", "phi3"),
    "mistral": ("mistral",),
    "bitnet": ("bitnet",),
}


def check_options(family: str, trainer: str, adapter: str) -> None:
    if family not in MODEL_TYPES or trainer not in ("peft", "unsloth"):
        raise ValueError("Unknown local family or trainer")
    if adapter not in ("lora", "dora", "ia3"):
        raise ValueError("Unknown adapter")
    if family == "bitnet" and adapter != "lora":
        raise ValueError("BitNet currently accepts LoRA only")
    if trainer == "unsloth" and (family not in ("qwen", "llama") or adapter != "lora"):
        raise ValueError("Unsloth requires Qwen or Llama with LoRA")


def check_base(base: Path, family: str) -> str:
    """Validate local config and safetensors headers before loading any weights."""
    if not (base / "config.json").is_file() or (base / "adapter_config.json").exists():
        raise ValueError("Expected an unmodified local base")
    config = json.loads((base / "config.json").read_text("utf8"))
    model_type = config.get("model_type")
    if model_type not in MODEL_TYPES.get(family, ()):
        raise ValueError("Checkpoint family mismatch")
    quant = config.get("quantization_config")
    if family == "bitnet":
        # The BF16 master weights have online QAT metadata. Packed offline
        # BitLinear weights cannot take gradients through the attention layers.
        if (not isinstance(quant, dict) or quant.get("quant_method") != "bitnet"
                or quant.get("linear_class") != "autobitlinear"
                or quant.get("quantization_mode") != "online"
                or config.get("dtype", config.get("torch_dtype")) != "bfloat16"):
            raise ValueError("BitNet requires BF16 master weights with online AutoBitLinear")
    elif quant is not None or config.get("load_in_4bit") or config.get("load_in_8bit"):
        raise ValueError("Deployment quantization is unsupported")

    files = {"model.safetensors"}
    if not (base / "model.safetensors").is_file():
        index = base / "model.safetensors.index.json"
        if not index.is_file():
            raise ValueError("Expected local safetensors, not GGUF or pickle weights")
        files = set(json.loads(index.read_text("utf8"))["weight_map"].values())
    found = False
    for name in files:
        if "/" in name or "\\" in name or ":" in name or not name.endswith(".safetensors"):
            raise ValueError("Expected a local safetensors shard")
        with (base / name).open("rb") as stream:
            size = int.from_bytes(stream.read(8), "little")
            if not 0 < size <= 32 * 1024 * 1024:
                raise ValueError("Invalid safetensors header")
            header = json.loads(stream.read(size))
        for key, tensor in header.items():
            if not key.endswith(".weight"):
                continue
            found = True
            allowed = ("BF16",) if family == "bitnet" else ("F16", "BF16", "F32")
            if tensor["dtype"] not in allowed:
                raise ValueError("Unsupported quantized or non-master weights")
    if not found:
        raise ValueError("Expected floating point weight tensors")
    return model_type


def _tokenizer(base: Path, job: str):
    if job not in JOBS:
        raise ValueError("Unknown job")
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(
        str(base), local_files_only=True, trust_remote_code=False
    )
    if tokenizer.eos_token_id is None:
        raise ValueError("Expected a tokenizer with EOS")
    return tokenizer


def _model(base: Path, family: str):
    import torch
    from transformers import AutoModelForCausalLM

    cuda = torch.cuda.is_available()
    dtype = torch.bfloat16 if cuda and torch.cuda.is_bf16_supported() else torch.float32
    if not cuda:
        torch.set_num_threads(min(torch.get_num_threads(), 4))
    if family == "bitnet":
        dtype = torch.bfloat16
    model = AutoModelForCausalLM.from_pretrained(
        str(base), local_files_only=True, trust_remote_code=False,
        use_safetensors=True, dtype=dtype
    ).to("cuda" if cuda else "cpu")
    if family == "bitnet" and not getattr(getattr(model, "hf_quantizer", None), "is_trainable", False):
        raise ValueError("This BitNet quantizer does not support training")
    return model


def _prefix(tokenizer, prompt: str) -> list[int]:
    # The caller already provided the job instructions and the output schema.
    # A literal chat sentinel in user text would otherwise create a new role.
    if not prompt.strip() or any(tag in prompt for tag in tokenizer.all_special_tokens):
        raise ValueError("Invalid prompt")
    if tokenizer.chat_template:
        ids = tokenizer.apply_chat_template(
            [{"role": "user", "content": prompt}], tokenize=True,
            add_generation_prompt=True, enable_thinking=False,
        )
    else:
        ids = tokenizer.encode(prompt + "\nAnswer:\n", add_special_tokens=True)
    if not 0 < len(ids) <= PROMPT_TOKENS:
        raise ValueError("Prompt outside the token budget")
    return ids


def _example(tokenizer, prompt: str, answer: str) -> tuple[list[int], list[int]]:
    prefix = _prefix(tokenizer, prompt)
    tokens = tokenizer.encode(answer, add_special_tokens=False)
    if (not answer.strip() or not 0 < len(tokens) < ANSWER_TOKENS
            or set(tokens).intersection(tokenizer.all_special_ids)):
        raise ValueError("Invalid or oversized target")
    # Position len(prefix)-1 predicts the first answer token. The last answer
    # token predicts EOS. No prompt token contributes to the loss.
    return prefix + tokens, tokens + [tokenizer.eos_token_id]


def fits(base: Path, job: str, *, family: str = "qwen") -> Callable[[str, str], bool]:
    """Check eligibility before splitting, with the same tokenizer as training."""
    check_base(base, family)
    tokenizer = _tokenizer(base, job)

    def eligible(prompt: str, answer: str) -> bool:
        try:
            _example(tokenizer, prompt, answer)
        except ValueError:
            return False
        return True

    return eligible


def prepare_unsloth() -> None:
    """Only called in the dedicated training interpreter. Unsloth patches HF imports."""
    if "unsloth" not in sys.modules and any(
        name in sys.modules for name in ("transformers", "peft", "trl")
    ):
        raise RuntimeError("Unsloth requires a clean training interpreter")
    os.environ.update(
        HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
        UNSLOTH_DISABLE_AUTO_UPDATES="1", UNSLOTH_DISABLE_STATISTICS="1",
    )
    import unsloth

    if not hasattr(unsloth, "FastLanguageModel"):
        raise RuntimeError("Unsloth FastLanguageModel is unavailable")


def _trainable(base, family, model_type, trainer, adapter):
    import torch

    # Phi-3 has a single fused QKV projection. Its IA3 vector therefore
    # scales all three projections, unlike independent K/V scaling.
    fused = model_type == "phi3"
    targets = ["qkv_proj"] if fused else ["q_proj", "v_proj"]
    if trainer == "unsloth":
        from unsloth import FastLanguageModel

        if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
            raise RuntimeError("The Unsloth profile requires BF16 CUDA")
        model, _ = FastLanguageModel.from_pretrained(
            model_name=str(base), max_seq_length=PROMPT_TOKENS + ANSWER_TOKENS,
            dtype=torch.bfloat16, load_in_4bit=False, load_in_8bit=False, load_in_16bit=True,
            local_files_only=True, use_exact_model_name=True, use_safetensors=True,
            trust_remote_code=False,
        )
        return FastLanguageModel.get_peft_model(
            model, r=8, lora_alpha=16, lora_dropout=0.0, bias="none",
            target_modules=targets, use_gradient_checkpointing="unsloth", random_state=123,
        )

    from peft import IA3Config, LoraConfig, get_peft_model

    if adapter == "ia3":
        feedforward = "fc2" if model_type == "phi" else "down_proj"
        attention = ["qkv_proj"] if fused else ["k_proj", "v_proj"]
        config = IA3Config(
            task_type="CAUSAL_LM", target_modules=[*attention, feedforward],
            feedforward_modules=[feedforward],
        )
    else:
        config = LoraConfig(
            task_type="CAUSAL_LM", r=8, lora_alpha=16, lora_dropout=0.0,
            target_modules=targets, bias="none", use_dora=adapter == "dora",
        )
    model = get_peft_model(_model(base, family), config)
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    return model


def _loss(model, sequence, target, trainer):
    import torch

    if trainer == "unsloth":
        # The fused kernel need not expose logits. Feed EOS and mask the
        # full prompt because causal-LM loss shifts labels internally.
        ids = sequence + [target[-1]]
        labels = [-100] * (len(ids) - len(target)) + target
        return model(
            input_ids=torch.tensor([ids], device=model.device),
            labels=torch.tensor([labels], device=model.device), use_cache=False,
        ).loss
    # Avoid allocating a full vocabulary projection for all prompt tokens.
    logits = model(
        input_ids=torch.tensor([sequence], device=model.device),
        logits_to_keep=len(target), use_cache=False,
    ).logits[0]
    return torch.nn.functional.cross_entropy(
        logits.float(), torch.tensor(target, device=model.device)
    )


def train(
    base: Path,
    dest: Path,
    job: str,
    pairs: list[tuple[str, str]],
    cancelled: Callable[[], bool],
    *,
    family: str = "qwen",
    trainer: str = "peft",
    adapter: str = "lora",
) -> None:
    """Train a fresh adapter in a private staging directory, never in the base."""
    def checkpoint():
        if cancelled():
            raise InterruptedError("Training was preempted")

    checkpoint()
    if not 1 <= len(pairs) <= 512 or not dest.is_dir() or any(dest.iterdir()):
        raise ValueError("Expected 1..512 pairs and an empty staging directory")
    check_options(family, trainer, adapter)
    model_type = check_base(base, family)
    if trainer == "unsloth":
        prepare_unsloth()
    tokenizer = _tokenizer(base, job)
    examples = []
    for prompt, answer in pairs:
        checkpoint()
        examples.append(_example(tokenizer, prompt, answer))

    import torch

    checkpoint()
    torch.manual_seed(123)
    model = _trainable(base, family, model_type, trainer, adapter)
    checkpoint()
    model.train()
    params = []
    for name, parameter in model.named_parameters():
        if parameter.requires_grad:
            if not any(tag in name for tag in ("lora_", "ia3_")):
                raise RuntimeError("Unexpected trainable base parameter")
            params.append(parameter)
    optimizer = torch.optim.AdamW(params, lr=2e-4)
    order = Random(123)
    for _ in range(2):
        order.shuffle(examples)
        for sequence, target in examples:
            checkpoint()
            optimizer.zero_grad(set_to_none=True)
            loss = _loss(model, sequence, target, trainer)
            if not torch.isfinite(loss):
                raise ArithmeticError("Non-finite adapter loss")
            checkpoint()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
            optimizer.step()
            del loss
    checkpoint()
    model.save_pretrained(str(dest), safe_serialization=True, save_embedding_layers=False)
    checkpoint()


def load(
    base: Path, dest: Path | None, job: str, *,
    family: str = "qwen", trainer: str = "peft",
) -> Callable[[str], str | None]:
    """Use the same greedy decoder for the frozen base and each saved adapter."""
    check_options(family, trainer, "lora")
    check_base(base, family)
    tokenizer = _tokenizer(base, job)
    import torch
    from transformers import GenerationConfig

    # Unsloth produces a PEFT artifact. Never patch the serving process.
    model = _model(base, family)
    if dest is not None:
        from peft import PeftModel

        if not (dest / "adapter_model.safetensors").is_file():
            raise ValueError("Missing local adapter")
        model = PeftModel.from_pretrained(
            model, str(dest), is_trainable=False, local_files_only=True
        )
    model.eval()
    eos = tokenizer.eos_token_id
    config = GenerationConfig(
        max_new_tokens=ANSWER_TOKENS, do_sample=False, num_beams=1,
        eos_token_id=eos, pad_token_id=eos, use_cache=True,
    )

    @torch.inference_mode()
    def predict(prompt: str) -> str | None:
        try:
            prefix = _prefix(tokenizer, prompt)
        except ValueError:
            return None
        ids = torch.tensor([prefix], device=model.device)
        generated = model.generate(
            input_ids=ids, attention_mask=torch.ones_like(ids), generation_config=config
        )[0, len(prefix):].tolist()
        # A capped answer may be a plausible but incomplete label or JSON object.
        if not generated or generated[-1] != eos:
            return None
        if set(generated[:-1]).intersection(tokenizer.all_special_ids):
            return None
        answer = tokenizer.decode(generated[:-1], clean_up_tokenization_spaces=False).strip()
        return answer if answer and "\ufffd" not in answer else None

    return predict
