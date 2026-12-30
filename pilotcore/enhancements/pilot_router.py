import json
import os
import threading
import time
from typing import Any, Optional

PILOTROUTER_REPO = os.getenv("PILOTROUTER_REPO", "shak3008/PilotRouter-1.5B")
PILOTROUTER_BASE = os.getenv("PILOTROUTER_BASE_MODEL", "Qwen/Qwen2.5-1.5B-Instruct")

SYSTEM_PROMPT = (
    "You are PilotRouter, a fast retrieval query planner for PilotMaster. "
    "Given a user query (and optional previous turn), output ONLY valid JSON with keys: "
    '"route" ("hybrid"|"vector"|"bm25"), "rewritten_query" (string), '
    '"metadata_filters" (object), and "sub_queries" (list of strings).'
)

_ROUTER_LOCK = threading.Lock()
_LOADED_ROUTER: tuple[Any, Any] | None = None


def _get_pilot_router():
    global _LOADED_ROUTER
    if _LOADED_ROUTER is None:
        with _ROUTER_LOCK:
            if _LOADED_ROUTER is None:
                import torch
                from peft import PeftModel
                from transformers import AutoModelForCausalLM, AutoTokenizer

                tokenizer = AutoTokenizer.from_pretrained(PILOTROUTER_REPO)
                if tokenizer.pad_token is None:
                    tokenizer.pad_token = tokenizer.eos_token
                dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float32
                base = AutoModelForCausalLM.from_pretrained(
                    PILOTROUTER_BASE,
                    torch_dtype=dtype,
                    device_map="auto" if torch.cuda.is_available() else None,
                )
                model = PeftModel.from_pretrained(base, PILOTROUTER_REPO)
                model.eval()
                _LOADED_ROUTER = (tokenizer, model)
    return _LOADED_ROUTER


def plan_query_with_pilotrouter(
    query: str,
    chat_history: Optional[list[dict]] = None,
) -> tuple[dict[str, Any], float]:
    """Run single-pass local query planning via shak3008/PilotRouter-1.5B."""
    import torch

    t0 = time.perf_counter()
    tokenizer, model = _get_pilot_router()

    user_content = query
    if chat_history:
        prior = [m.get("content", "") for m in chat_history if m.get("role") == "user" and m.get("content")]
        if prior:
            user_content = f"Previous: {prior[-1][:200]}\nCurrent: {query}"

    prompt = tokenizer.apply_chat_template(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        tokenize=False,
        add_generation_prompt=True,
    )
    inputs = tokenizer(prompt, return_tensors="pt").to(model.device)
    with torch.no_grad():
        out = model.generate(**inputs, max_new_tokens=160, do_sample=False)
    gen = tokenizer.decode(out[0][inputs["input_ids"].shape[1] :], skip_special_tokens=True).strip()
    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    return json.loads(gen), latency_ms
