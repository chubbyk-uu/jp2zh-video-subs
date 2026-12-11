"""Reuse WhisperSeg and Qwen in separate phases of one staged queue."""

import gc
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from atomic_io import atomic_write_text
from pipeline_runtime import CancellationToken, PipelineCancelled

if TYPE_CHECKING:
    from argparse import Namespace
    from transcribe_ja_srt_qwen import ChunkJob


class AsrSessionError(RuntimeError):
    """The shared recognition stage cannot safely continue."""


@dataclass
class PreparedAudio:
    config: "Namespace"
    jobs: "list[ChunkJob]"
    mode: str
    identity: dict
    resume: bool


class StagedAsr:
    def __init__(self, cancel_token: CancellationToken) -> None:
        self.cancel_token = cancel_token
        self.vad = None
        self.vad_key = None
        self.model = None
        self.model_key = None
        self.text_model = None
        self.text_model_key = None
        self.text = {}
        self.prepared: dict[int, PreparedAudio] = {}

    @staticmethod
    def _serialize_jobs(jobs) -> list[dict]:
        rows = [asdict(job) for job in jobs]
        for row in rows:
            if row["keep_hi"] == float("inf"):
                row["keep_hi"] = None
        return rows

    @staticmethod
    def _model_fingerprint(path_value) -> tuple | None:
        if not path_value:
            return None
        path = Path(str(path_value)).expanduser()
        if not path.exists():
            return None
        resolved = path.resolve()
        if resolved.is_file():
            stat = resolved.stat()
            return ("file", str(resolved), stat.st_size, stat.st_mtime_ns)
        entries = tuple(
            (child.relative_to(resolved).as_posix(), child.stat().st_size, child.stat().st_mtime_ns)
            for child in sorted(item for item in resolved.rglob("*") if item.is_file())
        )
        return ("dir", str(resolved), entries)

    @staticmethod
    def checkpoint(path: Path, identity: dict):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(payload, dict) and payload.get("identity") == identity:
            data = payload.get("data")
            serialized = json.dumps(data, ensure_ascii=False, sort_keys=True)
            if hashlib.sha256(serialized.encode("utf-8")).hexdigest() == payload.get("sha256"):
                return data
        return None

    @staticmethod
    def save_checkpoint(path: Path, identity: dict, data) -> None:
        serialized = json.dumps(data, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        atomic_write_text(path, json.dumps({"identity": identity, "data": data, "sha256": digest},
                                           ensure_ascii=False))

    def prepare(self, index: int, argv: list[str], report: Callable[[str], None], *, identity: dict, resume: bool) -> None:
        import transcribe_ja_srt_qwen as asr

        self.cancel_token.raise_if_cancelled()
        config = asr.build_parser().parse_args(argv)
        asr.normalize_runtime_args(config)
        path = config.output.with_suffix(".frames.json")
        saved = self.checkpoint(path, identity) if resume else None
        if isinstance(saved, list) and len(saved) == 2 and saved[1] in ("fixed", "whisperseg"):
            try:
                jobs = []
                for item in saved[0]:
                    item = dict(item)
                    for key in ("speech", "regroup_regions"):
                        item[key] = [asr.Interval(**region) for region in item[key]]
                    if item["keep_hi"] is None:
                        item["keep_hi"] = float("inf")
                    jobs.append(asr.ChunkJob(**item))
            except (TypeError, ValueError, KeyError):
                pass
            else:
                self.prepared[index] = PreparedAudio(config, jobs, saved[1], identity, resume)
                report(f"Resume: reusing {len(jobs)} recognition clips")
                return
        audio, sample_rate = asr.load_full_audio(config.audio)
        duration = len(audio) / sample_rate
        if config.vad_chunks:
            try:
                vad_key = self._model_fingerprint(config.whisperseg_model)
                if self.vad is None:
                    self.vad = asr.load_whisperseg(config)
                    self.vad.check_cancelled = self.cancel_token.raise_if_cancelled
                    if hasattr(self.vad, "ensure_loaded"):
                        self.vad.ensure_loaded()
                    self.vad_key = vad_key
                elif self.vad_key != vad_key:
                    self.release_vad()
                    raise AsrSessionError("WhisperSeg model files changed during the queue")
                if "cuda" in str(config.device) and getattr(self.vad, "actual_device", None) == "CPU":
                    self.release_vad()
                    raise AsrSessionError("WhisperSeg could not initialize CUDA for the staged queue")
                jobs = asr.build_whisperseg_jobs(audio, sample_rate, duration, config, vad=self.vad)
                if "cuda" in str(config.device) and getattr(self.vad, "actual_device", None) == "CPU":
                    self.release_vad()
                    raise AsrSessionError("WhisperSeg could not initialize CUDA for the staged queue")
            except (ValueError, OSError, PipelineCancelled, AsrSessionError):
                raise
            except Exception as exc:
                raise AsrSessionError(f"Shared WhisperSeg failed: {exc}") from exc
            mode = "whisperseg"
        else:
            jobs, mode = asr.build_fixed_jobs(duration, config), "fixed"
        self.cancel_token.raise_if_cancelled()
        rows = self._serialize_jobs(jobs)
        self.save_checkpoint(path, identity, [rows, mode])
        self.prepared[index] = PreparedAudio(config, jobs, mode, identity, resume)
        report(f"Prepared {len(jobs)} recognition clips")

    def generate_anime(self, index: int, report: Callable[[str], None]) -> None:
        import transcribe_ja_srt_qwen as asr

        self.cancel_token.raise_if_cancelled()
        prepared = self.prepared[index]
        config, jobs = prepared.config, prepared.jobs
        path = config.output.with_suffix(".anime-text.json")
        identity = {**prepared.identity, "frames": self._serialize_jobs(jobs)}
        saved = self.checkpoint(path, identity) if prepared.resume else None
        if (isinstance(saved, list) and len(saved) == 4 and isinstance(saved[0], list)
                and len(saved[0]) == len(jobs) and all(isinstance(word, str) for word in saved[0])):
            self.text[index] = saved
            report(f"Resume: reusing Anime text for {len(jobs)} clips")
            return
        try:
            audio, sample_rate = asr.load_full_audio(config.audio)
            if jobs:
                text_key = self._model_fingerprint(config.text_model)
                if self.text_model is None:
                    self.text_model = asr.load_anime_text_model(config)
                    self.text_model_key = text_key
                    report(f"Loaded shared Anime text model: {config.text_model}")
                elif self.text_model_key != text_key:
                    self.release_text_model()
                    raise AsrSessionError("Anime text model files changed during the queue")
            self.text[index] = (
                asr.generate_anime_text(config, audio, sample_rate, jobs, self.text_model,
                                        self.cancel_token.raise_if_cancelled)
                if jobs else ([], 0, 0.0, None)
            )
            self.cancel_token.raise_if_cancelled()
            self.save_checkpoint(path, identity, self.text[index])
        except (OSError, PipelineCancelled, AsrSessionError):
            raise
        except Exception as exc:
            raise AsrSessionError(f"Shared Anime text generation failed: {exc}") from exc

    def release_text_model(self) -> None:
        if self.text_model is not None:
            self.text_model = None
            self.text_model_key = None
            self._clear_cuda()

    def recognise(self, index: int, report: Callable[[str], None]) -> None:
        import transcribe_ja_srt_qwen as asr

        self.cancel_token.raise_if_cancelled()
        prepared = self.prepared.pop(index)
        config = prepared.config

        def qwen_for_file(args):
            key = (
                self._model_fingerprint(args.model),
                self._model_fingerprint(args.forced_aligner)
                if getattr(args, "timestamp_mode", "aligner_fallback") != "vad_only"
                else None,
            )
            if self.model is None:
                self.model = asr.load_qwen_model(args)
                self.model_key = key
                report(f"Loaded shared Qwen ASR model: {args.model}")
            elif self.model_key != key:
                self.model = None
                self.model_key = None
                self._clear_cuda()
                raise AsrSessionError("Qwen ASR model files changed during the queue")
            return self.model

        def anime_aligner_for_file(args):
            key = self._model_fingerprint(args.forced_aligner)
            if self.model is None:
                self.model = asr.load_anime_aligner(args)
                self.model_key = key
                report(f"Loaded shared Anime aligner: {args.forced_aligner}")
            elif self.model_key != key:
                self.model = None
                self.model_key = None
                self._clear_cuda()
                raise AsrSessionError("Anime aligner model files changed during the queue")
            return self.model

        try:
            asr.transcribe_file(
                config, prepared_jobs=(prepared.jobs, prepared.mode), model_for_file=qwen_for_file,
                prepared_text=self.text.pop(index, None), aligner_for_file=anime_aligner_for_file,
                check_cancelled=self.cancel_token.raise_if_cancelled,
            )
        except (OSError, PipelineCancelled, AsrSessionError):
            raise
        except SystemExit as exc:
            raise AsrSessionError(str(exc)) from exc
        except Exception as exc:
            raise AsrSessionError(f"Shared recognition failed: {exc}") from exc

    def release_vad(self) -> None:
        if self.vad is not None:
            self.vad.cleanup()
            self.vad = None
            self.vad_key = None

    @staticmethod
    def _clear_cuda() -> None:
        import torch

        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def close(self) -> None:
        self.release_vad()
        self.release_text_model()
        if self.model is not None:
            self.model = None
            self.model_key = None
            self._clear_cuda()
        self.prepared.clear()
        self.text.clear()
