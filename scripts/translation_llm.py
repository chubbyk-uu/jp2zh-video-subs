"""Context budgeting for the llama.cpp subtitle translators."""

from llama_cpp import LLAMA_DEFAULT_SEED, Llama


class TranslationContextOverflow(Exception):
    """The rendered prompt leaves insufficient space for the translation."""


class TranslationLlama(Llama):
    def __init__(self, model_path: str, *, seed: int = LLAMA_DEFAULT_SEED, **kwargs):
        super().__init__(model_path=model_path, seed=seed, **kwargs)
        # llama-cpp-python 0.3.33 replaces zero with its default in __init__.
        if seed == 0:
            self.set_seed(0)

    def reset_for_file(self, seed: int) -> None:
        """Start a fresh subtitle stream while keeping its model weights loaded."""
        self.reset()
        self._ctx.kv_cache_clear()
        self.set_cache(None)
        self.set_seed(seed)

    def create_completion(self, prompt, *, max_tokens=16, **kwargs):
        if kwargs.get("suffix") is None:
            if isinstance(prompt, str):
                # Match llama-cpp-python's text completion path, which adds
                # model-specific BOS/CLS and EOS/SEP outside tokenize().
                token_count = len(self.tokenize(prompt.encode("utf-8"), add_bos=False, special=True)) if prompt else 0
                token_count += int(self._model.add_bos_token() and (
                    self._model.token_cls() != -1 or self.token_bos() != -1
                ))
                token_count += int(self._model.add_eos_token() or self._model.token_sep() != -1)
            else:
                token_count = len(prompt)
            remaining = self.n_ctx() - token_count
            if remaining <= 0 or (max_tokens is not None and max_tokens > remaining):
                raise TranslationContextOverflow
        try:
            return super().create_completion(prompt, max_tokens=max_tokens, **kwargs)
        except ValueError as exc:
            if str(exc).startswith("Requested tokens (") and " exceed context window of " in str(exc):
                raise TranslationContextOverflow from exc
            raise



def translate_chat(llm, build_messages, history, *, max_tokens, trim_history=True, **generation):
    """Try the newest available history that leaves the requested output budget."""
    while True:
        try:
            result = llm.create_chat_completion(
                messages=build_messages(history), max_tokens=max_tokens, **generation,
            )
            return result["choices"][0]["message"]["content"]
        except TranslationContextOverflow:
            if not history or not trim_history:
                raise
            history = history[1:]
