import queue, threading
from concurrent.futures import ThreadPoolExecutor
from functools import cache

EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384
EMBED_CACHE = "model_cache"
LLM_MODEL = "mlx-community/Qwen3-4B-Instruct-2507-4bit"
MAX_TOKENS = 400
LLM_IDLE_UNLOAD = 600

# MLX streams belong to the thread that created them, so every LLM call runs on this one thread.
_llm_thread = ThreadPoolExecutor(max_workers=1)
_llm = None
_unload_timer = None


_embedder_lock = threading.Lock()


@cache
def _load_embedder():
    from fastembed import TextEmbedding
    return TextEmbedding(EMBED_MODEL, cache_dir=EMBED_CACHE)


def _embedder():
    with _embedder_lock:
        return _load_embedder()


def embed(texts: list[str]) -> list[list[float]]:
    return [v.tolist() for v in _embedder().embed(texts)]


def _unload():
    global _llm
    import mlx.core as mx
    _llm = None
    mx.clear_cache()


def _generate(messages, on_token, stop=None):
    global _llm, _unload_timer
    from mlx_lm import load, stream_generate
    from mlx_lm.sample_utils import make_sampler
    if _unload_timer:
        _unload_timer.cancel()
    if _llm is None:
        _llm = load(LLM_MODEL)
    model, tokenizer = _llm
    prompt = tokenizer.apply_chat_template(messages, add_generation_prompt=True)
    for response in stream_generate(model, tokenizer, prompt, max_tokens=MAX_TOKENS, sampler=make_sampler(temp=0.0)):
        if stop and stop.is_set():
            break
        on_token(response.text)
    _unload_timer = threading.Timer(LLM_IDLE_UNLOAD, _llm_thread.submit, [_unload])
    _unload_timer.daemon = True
    _unload_timer.start()


def chat(messages) -> str:
    parts = []
    _llm_thread.submit(_generate, messages, parts.append).result()
    return "".join(parts).strip()


def chat_stream(messages, stop: threading.Event):
    """Yield answer tokens; generation ends early once the caller sets stop."""
    tokens = queue.Queue()
    done = _llm_thread.submit(_generate, messages, tokens.put, stop)
    done.add_done_callback(lambda _: tokens.put(None))
    while (token := tokens.get()) is not None:
        yield token
    done.result()


if __name__ == "__main__":
    print(f"embedding dim: {len(embed(['warm up'])[0])}")
    print(chat([{"role": "user", "content": "Reply with the word ready."}]))
