"""Reusable translation model session for one staged queue."""

from __future__ import annotations

import importlib
from collections.abc import Callable

from pipeline_runtime import CancellationToken, PipelineCancelled


class TranslationSessionError(RuntimeError):
    """The shared translation model cannot safely serve the queue."""


class StagedTranslation:
    def __init__(self, backend: str) -> None:
        self.backend = backend
        self.module = None
        self.model = None
        self.model_key = None

    def __enter__(self) -> StagedTranslation:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        if self.model is not None:
            model, self.model = self.model, None
            self.model_key = None
            model.close()

    def _model_for_file(self, args, report: Callable[[str], None]):
        try:
            path = args.model_path.resolve()
            weight = path.stat()
            key = (
                path, weight.st_size, weight.st_mtime_ns,
                args.n_gpu_layers, args.flash_attn, getattr(args, "n_ubatch", None),
            )
            loaded = self.model is None
            if loaded:
                self.model = self.module.load_model(args)
                self.model_key = key
            elif self.model_key != key:
                raise TranslationSessionError("Translation model configuration changed during the queue")
            self.model.reset_for_file(args.seed)
        except Exception as exc:
            self.close()
            raise TranslationSessionError(f"Could not prepare the shared translation model: {exc}") from exc
        if loaded:
            report(f"Loaded shared translation model: {args.model_path}")
        return self.model

    def translate(self, argv: list[str], cancel_token: CancellationToken, report: Callable[[str], None]) -> None:
        cancel_token.raise_if_cancelled()
        if self.module is None:
            try:
                self.module = importlib.import_module(f"translate_srt_{self.backend}")
            except (ImportError, OSError, RuntimeError) as exc:
                raise TranslationSessionError(f"Could not import the translation backend: {exc}") from exc
        args = self.module.build_parser().parse_args(argv)
        if not args.model_path.exists():
            raise TranslationSessionError(f"Missing translation model: {args.model_path}")
        try:
            self.module.translate_file(
                args, lambda config: self._model_for_file(config, report),
                cancel_token.raise_if_cancelled, report,
            )
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        except TranslationSessionError:
            raise
        except (OSError, ValueError, PipelineCancelled):
            raise
        except Exception as exc:
            self.close()
            raise TranslationSessionError(f"Shared translator failed: {exc}") from exc
