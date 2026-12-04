"""Context budgeting for the llama.cpp subtitle translators."""

from llama_cpp import Llama


class TranslationContextOverflow(Exception):
    """The rendered prompt leaves insufficient space for the translation."""


class TranslationLlama(Llama):
    def create_completion(self, prompt, *, max_tokens=16, **kwargs):
        # The chat handler passes the final token IDs, including the template's
        # control tokens. Check that exact prompt before llama.cpp starts generation.
        if isinstance(prompt, list) and max_tokens and len(prompt) + max_tokens > self.n_ctx():
            raise TranslationContextOverflow
        return super().create_completion(prompt, max_tokens=max_tokens, **kwargs)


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
