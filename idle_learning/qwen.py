"""Offline Qwen2.5-Instruct LoRA worker. The caller owns the split and promotion."""

from collections.abc import Callable
from pathlib import Path
from random import Random

from .jobs import JOBS

PROMPT_TOKENS = 768
ANSWER_TOKENS = 128


def _tokenizer(base: Path, job: str):
    if job not in JOBS or not base.is_dir() or (base / "adapter_config.json").exists():
        raise ValueError("Expected a supported job and an unmodified local base")
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(
        str(base), local_files_only=True, trust_remote_code=False
    )
    if not tokenizer.chat_template or tokenizer.eos_token_id is None:
        raise ValueError("Expected a chat tokenizer with EOS")
    return tokenizer


def _model(base: Path):
    import torch
    from transformers import Qwen2ForCausalLM

    cuda = torch.cuda.is_available()
    dtype = torch.bfloat16 if cuda and torch.cuda.is_bf16_supported() else torch.float32
    if not cuda:
        torch.set_num_threads(min(torch.get_num_threads(), 4))
    return Qwen2ForCausalLM.from_pretrained(
        str(base), local_files_only=True, use_safetensors=True, dtype=dtype
    ).to("cuda" if cuda else "cpu")


def _prefix(tokenizer, prompt: str) -> list[int]:
    # The caller already provided the job instructions and the output schema.
    # A literal chat sentinel in user text would otherwise create a new role.
    if not prompt.strip() or any(tag in prompt for tag in tokenizer.all_special_tokens):
        raise ValueError("Invalid prompt")
    ids = tokenizer.apply_chat_template(
        [{"role": "user", "content": prompt}], tokenize=True, add_generation_prompt=True
    )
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


def fits(base: Path, job: str) -> Callable[[str, str], bool]:
    """Check eligibility before splitting, with the same tokenizer as training."""
    tokenizer = _tokenizer(base, job)

    def eligible(prompt: str, answer: str) -> bool:
        try:
            _example(tokenizer, prompt, answer)
        except ValueError:
            return False
        return True

    return eligible


def train(
    base: Path,
    dest: Path,
    job: str,
    pairs: list[tuple[str, str]],
    cancelled: Callable[[], bool],
) -> None:
    """Train a fresh adapter in a private staging directory, never in the base."""
    def checkpoint():
        if cancelled():
            raise InterruptedError("Training was preempted")

    checkpoint()
    if not 1 <= len(pairs) <= 512 or not dest.is_dir() or any(dest.iterdir()):
        raise ValueError("Expected 1..512 pairs and an empty staging directory")
    tokenizer = _tokenizer(base, job)
    examples = []
    for prompt, answer in pairs:
        checkpoint()
        examples.append(_example(tokenizer, prompt, answer))

    import torch
    from peft import LoraConfig, get_peft_model

    checkpoint()
    frozen = _model(base)
    checkpoint()
    torch.manual_seed(123)
    model = get_peft_model(frozen, LoraConfig(
        task_type="CAUSAL_LM", r=8, lora_alpha=16, lora_dropout=0.0,
        target_modules=["q_proj", "v_proj"], bias="none",
    ))
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    model.train()
    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=2e-4)
    order = Random(123)
    for _ in range(2):
        order.shuffle(examples)
        for sequence, target in examples:
            checkpoint()
            optimizer.zero_grad(set_to_none=True)
            # Avoid allocating a full vocabulary projection for all prompt tokens.
            logits = model(
                input_ids=torch.tensor([sequence], device=model.device),
                logits_to_keep=len(target), use_cache=False,
            ).logits[0]
            loss = torch.nn.functional.cross_entropy(
                logits.float(), torch.tensor(target, device=model.device)
            )
            if not torch.isfinite(loss):
                raise ArithmeticError("Non-finite adapter loss")
            checkpoint()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
            optimizer.step()
            del loss, logits
    checkpoint()
    model.save_pretrained(str(dest), safe_serialization=True, save_embedding_layers=False)
    checkpoint()


def load(base: Path, dest: Path | None, job: str) -> Callable[[str], str | None]:
    """Use the same greedy decoder for the frozen base and each saved adapter."""
    tokenizer = _tokenizer(base, job)
    import torch
    from transformers import GenerationConfig

    model = _model(base)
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
