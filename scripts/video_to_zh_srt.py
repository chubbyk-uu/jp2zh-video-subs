from __future__ import annotations

import argparse
import codecs
import errno
import hashlib
import importlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import wave
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Iterator

from atomic_io import atomic_copy_file, atomic_write_text, retry_busy
from cli_config import (
    add_prefixed_dataclass_arguments,
    apply_config_file,
    config_from_prefixed,
    config_to_cli_args,
    format_config_toml,
)
from pipeline_configs import (
    AnimeAsrConfig,
    BilingualAssConfig,
    GalTranslTranslateConfig,
    QualityReportConfig,
    QwenAsrConfig,
    SakuraTranslateConfig,
    SugoiTranslateConfig,
    raise_for_config_issues,
    validate_asr_config,
    validate_bilingual_config,
    validate_translation_config,
)
from pipeline_runtime import (
    CancellationToken,
    EventWriter,
    GpuMemoryError,
    PIPELINE_STAGES,
    VIDEO_EXTENSIONS,
    PipelineCancelled,
    UnsupportedGpuError,
    is_gpu_memory_error,
)
from portable_runtime import project_root, scripts_dir
from path_locks import path_locks
from queue_process_guard import queue_process_guard
from srt_utils import count_overlong_srt_lines, wrap_srt_display_file
from staged_asr import AsrSessionError, StagedAsr
from staged_queue import run_staged_queue
from staged_translation import StagedTranslation, TranslationSessionError
from target_languages import (
    DEFAULT_OPENCC_CONFIG,
    OPENCC_CONFIGS,
    TargetLanguage,
    output_language_suffix,
    resolve_translation_settings,
    translator_supports_target,
)
from translation_common import load_glossary_file, translation_review_path
from vram_profiles import (
    MIB, VRAM_PROFILES, asr_free_mib, profile_fits_capacity,
    profile_supports_models, translation_free_mib,
)


PROJECT_ROOT = project_root(Path(__file__))
SCRIPTS_DIR = scripts_dir(Path(__file__))
QWEN_TRANSCRIBE_SCRIPT = SCRIPTS_DIR / "transcribe_ja_srt_qwen.py"
SAKURA_TRANSLATE_SCRIPT = SCRIPTS_DIR / "translate_srt_sakura.py"
GALTRANSL_TRANSLATE_SCRIPT = SCRIPTS_DIR / "translate_srt_galtransl.py"
SUGOI_TRANSLATE_SCRIPT = SCRIPTS_DIR / "translate_srt_sugoi.py"
QUALITY_REPORT_SCRIPT = SCRIPTS_DIR / "quality_report.py"
BILINGUAL_SCRIPT = SCRIPTS_DIR / "make_bilingual_ass.py"
OPENCC_SCRIPT = SCRIPTS_DIR / "convert_srt_opencc.py"
QWEN_ASR_MODEL = PROJECT_ROOT / "models" / "Qwen3-ASR-1.7B"
QWEN_ALIGNER_MODEL = PROJECT_ROOT / "models" / "Qwen3-ForcedAligner-0.6B"
# anime backend reuses the Qwen sub-script (shared VAD/cue-shaping/finalize) with a
# different text source, so --asr anime runs QWEN_TRANSCRIBE_SCRIPT with text_backend=anime.
ANIME_ASR_MODEL = PROJECT_ROOT / "models" / "anime-whisper"
SAKURA_MODEL = PROJECT_ROOT / "models" / "Sakura-14B-Qwen2.5-v1.0-GGUF" / "sakura-14b-qwen2.5-v1.0-iq4xs.gguf"
GALTRANSL_MODEL = PROJECT_ROOT / "models" / "Sakura-GalTransl-7B-v3.7-GGUF" / "Sakura-Galtransl-7B-v3.7.gguf"
SUGOI_MODEL = PROJECT_ROOT / "models" / "Sugoi-14B-Ultra-GGUF" / "Sugoi-14B-Ultra-Q4_K_M.gguf"
ANIME_PREFIX_SKIP = {"language", "min_cue_seconds", "text_backend"}
CLEANUP_POLICIES = ("keep_all", "delete_audio", "final_only")
MANIFEST_SCHEMA = 2
ASR_PROCESSING_SCHEMA = {"anime": "asr-scene-timestamps-7", "qwen": "asr-scene-timestamps-8"}
FFMPEG_AUDIO_SETTINGS = {
    "channels": 1,
    "sample_rate": 16000,
    "format": "wav",
}


class JobLog:
    """Tees pipeline output into the job's work dir so it survives terminal loss
    and /tmp cleanup; appended across runs, one file per video."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = path.open("a", encoding="utf-8")
        self._lock = threading.Lock()

    def print(self, message: str) -> None:
        with self._lock:
            print(message, flush=True)
            self.file.write(message + "\n")
            self.file.flush()

    def write_raw(self, text: str) -> None:
        with self._lock:
            sys.stdout.write(text)
            sys.stdout.flush()
            self.file.write(text)
            self.file.flush()

    def close(self) -> None:
        self.file.close()

    def __enter__(self) -> JobLog:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def _terminate_process(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """Stop a direct child, escalating only when graceful termination stalls."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _failure_fields(exc: BaseException) -> dict[str, str]:
    fields = {"error": str(exc)}
    if isinstance(exc, OSError):
        fields["error_code"] = f"winerror={exc.winerror}" if getattr(exc, "winerror", None) else f"errno={exc.errno}"
    elif isinstance(exc, subprocess.CalledProcessError):
        fields["error_code"] = f"exit={exc.returncode}"
    if isinstance(exc, Exception) and is_gpu_memory_error(exc):
        fields["error_key"] = "gpu_memory"
    return fields


def _log_failure(job: VideoJob, phase: str, exc: BaseException) -> None:
    # Event files are temporary. Retain the complete exception chain even when
    # the shared session has already closed its log or the GUI has exited.
    try:
        with (job.job_dir / "pipeline.log").open("a", encoding="utf-8", errors="replace") as handle:
            handle.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} FAILED {phase} ===\n")
            traceback.print_exception(exc, file=handle)
    except OSError:
        pass  # A full work disk must not mask the original exception.


def check_profile_memory(
    args: argparse.Namespace, stage: str, cancel_token: CancellationToken, log: JobLog | None = None,
) -> None:
    profile = getattr(args, "vram_profile", None)
    if profile is None:
        return
    # The ASR device override only moves the Torch models. WhisperSeg and
    # translation still use the default GPU. Serial ASR can use both devices.
    devices = [0]
    if stage not in ("translate", "whisperseg"):
        config = asr_config_for_command(args)
        match = re.fullmatch(r"cuda:(\d+)", str(config.device))
        if match and (selected := int(match[1])):
            devices = [0, selected] if stage == "asr" and config.vad_chunks else [selected]
    required = (
        translation_free_mib(profile, args.translator) if stage == "translate"
        else asr_free_mib(profile, args.asr, reload_model=stage in ("anime_text", "anime_aligner"))
    )
    for device_index in devices:
        _check_gpu_memory(profile, stage, device_index, required, cancel_token, log)


def _check_gpu_memory(
    profile: int, stage: str, device_index: int, required: int, cancel_token: CancellationToken,
    log: JobLog | None,
) -> None:
    cancel_token.raise_if_cancelled()
    probe = SCRIPTS_DIR / "jp2zh_gui" / "device_probe.py"
    with subprocess.Popen(
        [sys.executable, str(probe), "--memory-only", "--device-index", str(device_index)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        deadline = time.monotonic() + 30
        try:
            while True:
                cancel_token.raise_if_cancelled()
                try:
                    output, stderr = process.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise GpuMemoryError("CUDA memory check timed out") from None
        finally:
            if process.poll() is None:
                _terminate_process(process)
    cancel_token.raise_if_cancelled()
    data = None
    if process.returncode == 0:
        for line in reversed(output.splitlines()):
            try:
                candidate = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(candidate, dict) and "torch_cuda" in candidate:
                data = candidate
                break
    if data and data.get("unsupported_sm"):
        raise UnsupportedGpuError(
            f"GPU sm_{data['unsupported_sm']} is incompatible with this build "
            f"(minimum sm_{data['minimum_sm']})"
        )
    if not data or not data["torch_cuda"]:
        if log is not None:
            reason = data.get("details") if data else stderr.decode("utf-8", errors="replace").strip()
            log.print(f"CUDA probe failed (exit {process.returncode}): {reason}")
        raise GpuMemoryError("Could not verify available CUDA memory")
    total = data.get("gpu_total_bytes")
    free = data.get("gpu_free_bytes")
    if type(total) is not int or type(free) is not int or not 0 <= free <= total:
        raise GpuMemoryError("Could not verify available CUDA memory")
    if log is not None:
        log.print(f"{stage}: profile={profile} GiB, free={free // MIB}/{total // MIB} MiB, "
                  f"required={required} MiB, device=cuda:{device_index}")
    if not profile_fits_capacity(profile, total):
        raise GpuMemoryError(f"{profile} GiB profile selected, GPU capacity is {total // MIB} MiB")
    if free < required * MIB:
        raise GpuMemoryError(f"{stage} on cuda:{device_index}: {free // MIB} MiB free, {required} MiB required")


def run(
    command: list[str],
    log: JobLog | None = None,
    cancel_token: CancellationToken | None = None,
    output_line: Callable[[str], None] | None = None,
) -> None:
    """Run a stage command while keeping output live and cancellation responsive."""
    cancel_token = cancel_token or CancellationToken()
    cancel_token.raise_if_cancelled()
    if log is None:
        print("+ " + " ".join(command), flush=True)
    else:
        log.print("+ " + " ".join(command))

    # Child Python processes block-buffer stdout once it is a pipe; force unbuffered
    # output so the terminal/job log remains live.  A reader thread is used instead of
    # blocking in read1(), letting the controlling thread observe an external cancel file.
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    stdout = subprocess.PIPE if log is not None else None
    stderr = subprocess.STDOUT if log is not None else None
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    if os.name == "nt" and Path(command[0]) == Path(sys.executable):
        # Embedded Python can ignore PYTHONUTF8 from the environment.
        command = [command[0], "-X", "utf8", *command[1:]]
    with subprocess.Popen(
        command,
        stdout=stdout,
        stderr=stderr,
        env=env,
        creationflags=creationflags,
    ) as proc:
        reader: threading.Thread | None = None
        reader_error: Exception | None = None
        gpu_memory_error: str | None = None
        if log is not None:
            assert proc.stdout is not None

            def stream_output() -> None:
                nonlocal gpu_memory_error
                assert proc.stdout is not None
                pending = ""
                decoder = codecs.getincrementaldecoder("utf-8")("replace")
                while True:
                    chunk = proc.stdout.read1(8192)
                    text = decoder.decode(chunk, final=not chunk)
                    log.write_raw(text)
                    pending += text.replace("\r", "\n")
                    lines = pending.split("\n")
                    pending = lines.pop()
                    for line in lines:
                        line = line.strip()
                        if line and is_gpu_memory_error(line):
                            gpu_memory_error = line
                        if line and output_line is not None:
                            output_line(line)
                    if not chunk:
                        break
                if pending.strip():
                    if is_gpu_memory_error(pending):
                        gpu_memory_error = pending.strip()
                    if output_line is not None:
                        output_line(pending.strip())

            def read_output() -> None:
                nonlocal reader_error
                try:
                    stream_output()
                except Exception as exc:
                    reader_error = exc

            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()

        cancelled = False
        while proc.poll() is None:
            if cancel_token.is_cancelled():
                cancelled = True
                _terminate_process(proc)
                break
            if reader_error is not None:
                _terminate_process(proc)
                break
            time.sleep(0.1)

        if reader is not None:
            reader.join()
        if cancelled:
            raise PipelineCancelled("Pipeline cancellation requested")
        if reader_error is not None:
            raise reader_error
        if proc.returncode:
            if gpu_memory_error:
                raise GpuMemoryError(gpu_memory_error)
            raise subprocess.CalledProcessError(proc.returncode, command)


def require_file(path: Path, label: str) -> None:
    if not path.exists():
        raise SystemExit(f"Missing {label}: {path}")


def require_python_module(module: str, label: str) -> None:
    """Fail before long-running stages when a target-specific dependency is absent."""
    try:
        importlib.import_module(module)
    except (ImportError, OSError) as exc:
        raise SystemExit(f"Missing {label} Python package ({module}): {exc}") from exc


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_stat_identity(path: Path) -> dict[str, object]:
    """Cheap identity for large source/model files; subtitle/audio outputs also carry hashes."""
    resolved = path.resolve()
    stat = resolved.stat()
    return {
        "path": str(resolved),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


def model_identity(path: Path) -> dict[str, object]:
    """Identify a model without hashing multi-gigabyte weights on every run."""
    resolved = path.resolve()
    if resolved.is_file():
        return {"kind": "file", **file_stat_identity(resolved)}
    entries: list[tuple[str, int, int]] = []
    for child in sorted(item for item in resolved.rglob("*") if item.is_file()):
        stat = child.stat()
        entries.append((child.relative_to(resolved).as_posix(), stat.st_size, stat.st_mtime_ns))
    digest = hashlib.sha256(
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"kind": "directory", "path": str(resolved), "files": len(entries), "metadata_sha256": digest}


def atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def read_json_object(path: Path) -> dict[str, object] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def read_translation_review(output: Path) -> dict | None:
    review = read_json_object(translation_review_path(output))
    if review is None:
        return None
    count, cues = review.get("review_count"), review.get("cues")
    if type(count) is not int or not isinstance(cues, list) or count != len(cues):
        return None
    return review if all(isinstance(cue, dict) for cue in cues) else None


def require_translation_review(output: Path) -> dict:
    review = read_translation_review(output)
    if review is None:
        raise ValueError(f"Missing or invalid translation review: {translation_review_path(output)}")
    return review


def hashed_output_identity(path: Path) -> dict[str, object]:
    identity = file_stat_identity(path)
    identity["sha256"] = sha256_file(path)
    return identity


def output_identity_matches(path: Path, stored: object) -> bool:
    if not isinstance(stored, dict) or not path.is_file():
        return False
    try:
        stat = path.stat()
        if stored.get("size") != stat.st_size or stored.get("mtime_ns") != stat.st_mtime_ns:
            return False
        expected_hash = stored.get("sha256")
        return isinstance(expected_hash, str) and sha256_file(path) == expected_hash
    except OSError:
        return False


def srt_cue_count(path: Path) -> int:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return -1
    return sum(1 for line in text.splitlines() if "-->" in line)


def translation_is_complete(zh_srt: Path, ja_srt: Path) -> bool:
    """A finished translation has exactly one cue per source cue. The translator
    writes incrementally, so a crash leaves a shorter (but valid-looking) SRT —
    bare existence is not enough to resume past it."""
    count = srt_cue_count(zh_srt)
    return count > 0 and count == srt_cue_count(ja_srt)


@contextmanager
def snapshot_glossary_file(source: Path, job_dir: Path) -> Iterator[tuple[Path, dict[str, object]]]:
    """Yield a private copy and the source identity of the exact bytes used by translation."""
    resolved = source.expanduser().resolve()
    with resolved.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        data = handle.read()
    identity = {
        "path": str(resolved),
        "size": len(data),
        "mtime_ns": stat.st_mtime_ns,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    with tempfile.TemporaryDirectory(prefix=".glossary-", dir=job_dir) as directory:
        snapshot = Path(directory) / f"terms{resolved.suffix or '.txt'}"
        snapshot.write_bytes(data)
        yield snapshot, identity


def translation_provenance(
    args: argparse.Namespace,
    ja_srt: Path | None = None,
    output_srt: Path | None = None,
    *,
    glossary_identity: dict[str, object] | None = None,
) -> dict[str, object]:
    """Settings that make a translated SRT unsafe to reuse across configurations."""
    translator = getattr(args, "translator", "galtransl")
    target = getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value)
    settings = resolve_translation_settings(
        translator,
        target,
        context_size=getattr(args, "context_size", None),
        batch_size=getattr(args, "translate_batch_size", None),
        wrap_chars=getattr(args, "display_wrap_max_chars", None),
    )
    payload: dict[str, object] = {
        "schema": MANIFEST_SCHEMA,
        "stage": "translation",
        "translator": translator,
        "translator_prompt_schema": {
            "galtransl": "galtransl-v3-project-8",
            "sakura": "sakura-v1-project-8",
            "sugoi": "sugoi-numbered-batch-6",
        }.get(translator, "unknown"),
        "target_language": target,
        "context_size": settings.context_size,
        "translate_batch_size": settings.batch_size,
        "seed": getattr(args, "translate_seed", None),
        "flash_attn": bool(getattr(args, "translate_flash_attn", False)),
        "opencc_config": (
            getattr(args, "opencc_config", DEFAULT_OPENCC_CONFIG)
            if target == TargetLanguage.TRADITIONAL_CHINESE.value
            else None
        ),
        "no_glossary": bool(getattr(args, "no_glossary", False)) if translator != "sugoi" else None,
        "glossary": (
            glossary_identity
            if glossary_identity is not None
            else (
                hashed_output_identity(Path(args.glossary).expanduser())
                if translator != "sugoi" and getattr(args, "glossary", None) is not None
                else None
            )
        ),
        "display_wrap_max_chars": settings.wrap_chars,
        "lead_out_seconds": getattr(args, "lead_out_seconds", 0.5),
        "min_display_seconds": getattr(args, "min_display_seconds", 1.5),
    }
    if payload["seed"] == 0:
        # Earlier versions substituted llama.cpp's default for an explicit zero.
        payload["explicit_zero_seed"] = True
    profile = VRAM_PROFILES.get(getattr(args, "vram_profile", None))
    if profile is not None:
        if profile.translation_gpu_layers is not None:
            payload["translation_gpu_layers"] = profile.translation_gpu_layers
        if profile.translation_ubatch is not None:
            payload["translation_ubatch"] = profile.translation_ubatch
    if ja_srt is not None:
        payload["input"] = hashed_output_identity(ja_srt)
    if output_srt is not None:
        payload["output"] = hashed_output_identity(output_srt)
    _, translate_model = translate_backend(args)
    if translate_model.exists():
        payload["model"] = model_identity(translate_model)
    return payload


def translation_provenance_matches(
    path: Path,
    args: argparse.Namespace,
    ja_srt: Path | None = None,
    output_srt: Path | None = None,
) -> bool:
    stored = read_json_object(path)
    if stored is None:
        return False
    stored.pop("terms_report", None)
    try:
        return stored == translation_provenance(
            args, ja_srt, output_srt, glossary_identity=getattr(args, "queue_glossary_identity", None),
        )
    except OSError:
        return False


def write_translation_provenance(
    path: Path,
    args: argparse.Namespace,
    ja_srt: Path | None = None,
    output_srt: Path | None = None,
    *,
    glossary_identity: dict[str, object] | None = None,
    terms_report: Path | None = None,
) -> None:
    payload = translation_provenance(args, ja_srt, output_srt, glossary_identity=glossary_identity)
    if terms_report is not None:
        payload["terms_report"] = hashed_output_identity(terms_report)
    atomic_write_json(path, payload)


def audio_manifest_path(audio: Path) -> Path:
    return audio.with_suffix(audio.suffix + ".manifest.json")


def asr_manifest_path(ja_srt: Path) -> Path:
    return ja_srt.with_suffix(ja_srt.suffix + ".manifest.json")


def audio_provenance(video: Path, audio: Path | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": MANIFEST_SCHEMA,
        "stage": "audio",
        "input": file_stat_identity(video),
        "settings": FFMPEG_AUDIO_SETTINGS,
    }
    if audio is not None:
        payload["output"] = hashed_output_identity(audio)
    return payload


def write_audio_provenance(path: Path, video: Path, audio: Path) -> None:
    atomic_write_json(path, audio_provenance(video, audio))


def audio_provenance_matches(path: Path, video: Path, audio: Path) -> bool:
    stored = read_json_object(path)
    if stored is None:
        return False
    try:
        expected = audio_provenance(video)
    except OSError:
        return False
    return (
        stored.get("schema") == expected["schema"]
        and stored.get("stage") == expected["stage"]
        and stored.get("input") == expected["input"]
        and stored.get("settings") == expected["settings"]
        and output_identity_matches(audio, stored.get("output"))
    )


def asr_models_identity(args: argparse.Namespace) -> dict[str, object]:
    cfg = asr_config_for_command(args)
    return {
        "text": model_identity(Path(cfg.text_model).expanduser() if args.asr == "anime" else QWEN_ASR_MODEL),
        "whisperseg": (
            model_identity(Path(cfg.whisperseg_model).expanduser())
            if cfg.vad_chunks and cfg.vad_backend == "whisperseg"
            else None
        ),
        "forced_aligner": (
            model_identity(QWEN_ALIGNER_MODEL)
            if cfg.timestamp_mode != "vad_only"
            else None
        ),
    }


def uses_verified_outputs(args: argparse.Namespace) -> bool:
    # Explicitly supplied WAVs may have no link to the video. Do not issue a
    # video completion receipt for them. --resume takes precedence over reuse.
    return getattr(args, "queue_manifest", None) is not None or (
        getattr(args, "japanese_only", False)
        and (getattr(args, "resume", False) or not getattr(args, "reuse_existing_audio", False))
    )


def asr_provenance(
    args: argparse.Namespace,
    audio: Path,
    ja_srt: Path | None = None,
    meta_output: Path | None = None,
    *,
    models: dict[str, object] | None = None,
) -> dict[str, object]:
    cfg = asr_config_for_command(args)
    # Re-extracting a deleted WAV changes mtime, even for identical PCM. Bind
    # recognition to the verified source and extraction settings plus WAV bytes.
    audio_input = hashed_output_identity(audio)
    origin = read_json_object(audio_manifest_path(audio))
    if uses_verified_outputs(args) and (
        origin is None or origin.get("output") != audio_input
    ):
        raise RuntimeError(f"Audio changed after extraction: {audio}")
    audio_input.pop("mtime_ns")
    if origin:
        audio_input["source"] = origin.get("input")
        audio_input["extraction"] = origin.get("settings")
    payload: dict[str, object] = {
        "schema": MANIFEST_SCHEMA,
        "stage": "asr",
        "processing_schema": ASR_PROCESSING_SCHEMA[args.asr],
        "backend": args.asr,
        "settings": asdict(cfg),
        "input": audio_input,
        "models": dict(models) if models is not None else asr_models_identity(args),
    }
    if ja_srt is not None:
        payload["output"] = hashed_output_identity(ja_srt)
    if meta_output is not None:
        payload["metadata"] = hashed_output_identity(meta_output)
    return payload


def write_asr_provenance(
    path: Path,
    args: argparse.Namespace,
    audio: Path,
    ja_srt: Path,
    meta_output: Path,
    models: dict[str, object] | None = None,
) -> None:
    atomic_write_json(path, asr_provenance(args, audio, ja_srt, meta_output, models=models))


def asr_provenance_matches(
    path: Path,
    args: argparse.Namespace,
    audio: Path,
    ja_srt: Path,
    meta_output: Path,
) -> bool:
    stored = read_json_object(path)
    if stored is None:
        return False
    try:
        return stored == asr_provenance(args, audio, ja_srt, meta_output)
    except (OSError, RuntimeError):
        return False


def effective_cleanup_policy(args: argparse.Namespace) -> str:
    """Resolve the new policy flag while preserving the old --delete-audio switch."""
    policy = getattr(args, "cleanup_policy", None)
    delete_audio = bool(getattr(args, "delete_audio", False))
    if policy is not None and delete_audio and policy != "delete_audio":
        raise SystemExit("--delete-audio conflicts with --cleanup-policy unless it is 'delete_audio'")
    return policy or ("delete_audio" if delete_audio else "keep_all")


def cleanup_candidates(policy: str, audio: Path, ja_srt: Path, simplified: Path | None = None) -> list[Path]:
    if policy not in CLEANUP_POLICIES:
        raise ValueError(f"Unknown cleanup policy: {policy}")
    candidates: list[Path] = []
    if policy in ("delete_audio", "final_only"):
        candidates.extend((audio, audio_manifest_path(audio)))
    if policy == "final_only":
        if simplified is not None:
            candidates.extend((simplified, translation_review_path(simplified)))
        candidates.extend((
            ja_srt,
            ja_srt.with_suffix(ja_srt.suffix + ".meta.json"),
            asr_manifest_path(ja_srt),
            ja_srt.with_suffix(".frames.json"),
            ja_srt.with_suffix(".anime-text.json"),
        ))

    return candidates


def cleanup_intermediate_files(
    policy: str, audio: Path, ja_srt: Path, simplified: Path | None = None,
    cancel_token: CancellationToken | None = None,
) -> list[Path]:
    """Delete only known pipeline intermediates and return the paths actually removed."""
    removed: list[Path] = []
    for path in cleanup_candidates(policy, audio, ja_srt, simplified):
        if cancel_token:
            cancel_token.raise_if_cancelled()
        if path.exists():
            retry_busy(path.unlink, target=path)
            removed.append(path)
    return removed


@dataclass
class VideoJob:
    index: int
    video: Path
    output: Path
    job_dir: Path
    audio: Path


def _path_key(path: Path, *, case_insensitive: bool | None = None) -> str:
    value = str(path.resolve())
    if case_insensitive is None:
        case_insensitive = os.name == "nt"
    return value.casefold() if case_insensitive else value


def job_output_language(args: argparse.Namespace) -> str:
    return "ja" if getattr(args, "japanese_only", False) else getattr(
        args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value,
    )


def subtitle_output_paths(output: Path, args: argparse.Namespace) -> dict[str, Path]:
    if getattr(args, "japanese_only", False):
        return {"ja_srt": output}
    paths = {"srt": output}
    if getattr(args, "bilingual", False):
        paths["ass"] = output.with_suffix(".ass")
    if getattr(args, "output_japanese", False):
        target = getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value)
        stem = output.stem.removesuffix(output_language_suffix(target)) or output.stem
        paths["ja_srt"] = output.with_name(f"{stem}.ja.srt")
    return paths


def subtitle_copy_paths(
    video: Path, subtitles: dict[str, Path], args: argparse.Namespace,
) -> dict[str, tuple[Path, Path]]:
    if getattr(args, "no_copy_to_video_dir", False):
        return {}
    sources = {}
    if "srt" in subtitles:
        sources["copy"] = subtitles.get("ass", subtitles["srt"])
    if "ja_srt" in subtitles:
        sources["copy_ja"] = subtitles["ja_srt"]
    return {key: (path, video.parent / path.name) for key, path in sources.items()}


def job_artifact_paths(
    job: VideoJob,
    args: argparse.Namespace,
) -> dict[str, Path]:
    """All paths a job may read, create, replace, or copy to."""
    stem = job.video.stem
    ja_srt = job.job_dir / f"{stem}.ja.srt"
    target = job_output_language(args)
    translated_output = (
        job.job_dir / f"{stem}.zh-s.srt"
        if target == TargetLanguage.TRADITIONAL_CHINESE.value
        else job.output
    )
    paths = {
        "input video": job.video,
        "work directory": job.job_dir,
        "output SRT": job.output,
        "output SRT partial": job.output.with_name(job.output.name + ".part"),
        "audio": job.audio,
        "audio partial": job.audio.with_name(job.audio.name + ".part"),
        "audio manifest": audio_manifest_path(job.audio),
        "Japanese SRT": ja_srt,
        "Japanese SRT partial": ja_srt.with_name(ja_srt.name + ".part"),
        "ASR metadata": ja_srt.with_suffix(ja_srt.suffix + ".meta.json"),
        "ASR metadata partial": ja_srt.with_suffix(ja_srt.suffix + ".meta.json.part"),
        "ASR manifest": asr_manifest_path(ja_srt),
        "ASR framing checkpoint": ja_srt.with_suffix(".frames.json"),
        "quality stage checkpoint": job.job_dir / f"{stem}.{target}.quality-stage.json",
        "final output checkpoint": job.job_dir / f"{stem}.{target}.finished.json",
        "cleanup checkpoint": cleanup_checkpoint(job, target),
        "Anime text checkpoint": ja_srt.with_suffix(".anime-text.json"),
        "pipeline log": job.job_dir / "pipeline.log",
        "quality report": quality_report_path(job.job_dir, stem, target),
    }
    if target != "ja":
        paths.update({
            "ASS stage checkpoint": job.job_dir / f"{stem}.{target}.ass-stage.json",
            "translation manifest": job.job_dir / f"{stem}.{target}.translation.json",
            "raw translation": job.job_dir / f"{stem}.{target}.raw.srt",
            "raw translation review": job.job_dir / f"{stem}.{target}.raw.review.json",
            "raw translation terms": job.job_dir / f"{stem}.{target}.raw.terms.txt",
            "raw translation checkpoint": job.job_dir / f"{stem}.{target}.raw.json",
            "translation review": translation_review_path(job.output),
        })
        if getattr(args, "translator", "galtransl") in {"galtransl", "sakura"}:
            paths["terminology report"] = translated_output.with_suffix(".terms.txt")
        if translated_output != job.output:
            paths["intermediate translation review"] = translation_review_path(translated_output)
    for label in ("audio manifest", "ASR manifest", "translation manifest"):
        if label not in paths:
            continue
        path = paths[label]
        paths[f"{label} partial"] = path.with_name(path.name + ".part")
    if translated_output != job.output:
        paths["Simplified Chinese intermediate"] = translated_output
        paths["Simplified Chinese intermediate partial"] = translated_output.with_name(
            translated_output.name + ".part"
        )
    subtitles = subtitle_output_paths(job.output, args)
    if "ass" in subtitles:
        paths["bilingual ASS"] = subtitles["ass"]
    if "ja_srt" in subtitles and target != "ja":
        paths["output Japanese SRT"] = subtitles["ja_srt"]
    for key, (source, destination) in subtitle_copy_paths(job.video, subtitles, args).items():
        if destination != source:
            label = "Japanese SRT copied next to video" if key == "copy_ja" else "subtitle copied next to video"
            paths[label] = destination
    return paths


def validate_job_paths(
    jobs: Iterable[VideoJob],
    args: argparse.Namespace,
    *,
    explicit_output: bool = False,
    case_insensitive: bool | None = None,
) -> None:
    """Reject path mappings that could overwrite an input or another stage's artifact."""
    claimed: dict[str, tuple[Path, str, Path]] = {}
    for job in jobs:
        if explicit_output and job.output.suffix.lower() != ".srt":
            raise SystemExit(f"--output must use the .srt extension: {job.output}")
        local: dict[str, tuple[str, Path]] = {}
        for label, path in job_artifact_paths(job, args).items():
            key = _path_key(path, case_insensitive=case_insensitive)
            previous = local.get(key)
            if previous is not None:
                previous_label, previous_path = previous
                raise SystemExit(
                    f"Unsafe path collision for {job.video}: "
                    f"{previous_label} and {label} both map to {previous_path}"
                )
            local[key] = (label, path)

            other = claimed.get(key)
            if other is not None and other[0] != job.video:
                other_video, other_label, other_path = other
                raise SystemExit(
                    f"Unsafe path collision: {other_video} ({other_label}) and "
                    f"{job.video} ({label}) both map to {other_path}"
                )
            claimed[key] = (job.video, label, path)

    # Batch control files must never alias an input or a stage artifact. In
    # particular, EventWriter opens its file in truncating mode before extraction.
    controls: dict[str, Path] = {}
    for label, attribute in (
        ("event log", "event_log"),
        ("cancellation file", "cancel_file"),
        ("glossary file", "glossary"),
        ("queue manifest", "queue_manifest"),
    ):
        if attribute == "glossary" and getattr(args, "japanese_only", False):
            continue
        path = getattr(args, attribute, None)
        if path is not None:
            controls[label] = Path(path).expanduser()
    if getattr(args, "quality_report", False) and not getattr(args, "skip_quality_report", False):
        controls["metrics log"] = args.work_dir / "metrics.jsonl"
    control_keys: dict[str, str] = {}
    for label, path in controls.items():
        key = _path_key(path, case_insensitive=case_insensitive)
        if key in claimed:
            video, artifact_label, artifact_path = claimed[key]
            raise SystemExit(
                f"Unsafe path collision: {label} and {video} ({artifact_label}) both map to {artifact_path}"
            )
        if key in control_keys:
            raise SystemExit(f"Unsafe path collision: {label} and {control_keys[key]} both map to {path}")
        control_keys[key] = label


def extract_audio(
    video: Path,
    audio: Path,
    reuse_existing: bool = False,
    log: JobLog | None = None,
    cancel_token: CancellationToken | None = None,
    expected_source: dict[str, object] | None = None,
) -> bool:
    """Extract audio and return True, or return False when an existing WAV was reused."""
    audio.parent.mkdir(parents=True, exist_ok=True)
    if reuse_existing and audio.exists() and audio.stat().st_size > 0:
        message = f"Reusing existing audio: {audio}"
        if log is not None:
            log.print(message)
        else:
            print(message, flush=True)
        return False
    # Extract to a temp name and rename atomically: an interrupted ffmpeg must not
    # leave a truncated WAV at the final path, where a later --resume /
    # --reuse-existing-audio run would reuse it and silently transcribe short.
    partial = audio.with_name(audio.name + ".part")
    try:
        run(
            ["ffmpeg", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(partial)],
            log,
            cancel_token,
        )
        if expected_source is not None:
            with wave.open(str(partial), "rb") as wav:
                frames = wav.getnframes()
                if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (16000, 1, 2) or frames < 1:
                    raise ValueError(f"Invalid extracted PCM audio: {video}")
                wav.setpos(frames - 1)
                if len(wav.readframes(1)) != 2:
                    raise ValueError(f"Truncated extracted PCM audio: {video}")
            if file_stat_identity(video) != expected_source:
                raise RuntimeError(f"Source video changed during extraction: {video}")
        partial.replace(audio)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return True


def run_pipeline(
    jobs: Iterable[VideoJob],
    extract: Callable[[VideoJob], None],
    process: Callable[[VideoJob], None],
    continue_on_error: bool,
    cancel_token: CancellationToken | None = None,
) -> list[tuple[VideoJob, Exception]]:
    """Extract audio one video ahead in a background thread while the GPU stages run.

    Audio extraction is CPU/IO bound and the GPU stages are GPU bound, so a single
    serial extractor running one step ahead hides extraction behind the recognition
    and translation of the previous video. The bounded queue (maxsize=1) provides
    backpressure: the extractor runs at most one unprocessed video ahead (it blocks
    on put once the slot is full). It does not delete WAVs; whether they accumulate
    on disk depends on the caller's --delete-audio handling."""
    cancel_token = cancel_token or CancellationToken()
    work_queue: queue.Queue = queue.Queue(maxsize=1)
    done = object()
    stop_producer = threading.Event()

    def queue_put(item: object) -> bool:
        while not stop_producer.is_set() and not cancel_token.is_cancelled():
            try:
                work_queue.put(item, timeout=0.1)
                return True
            except queue.Full:
                pass
        return False

    def producer() -> None:
        try:
            for job in jobs:
                if stop_producer.is_set() or cancel_token.is_cancelled():
                    break
                try:
                    extract(job)
                    if not queue_put((job, None)):
                        break
                except BaseException as exc:
                    if not queue_put((job, exc)):
                        break
                    if not isinstance(exc, Exception):
                        break
        finally:
            queue_put(done)

    thread = threading.Thread(target=producer, daemon=True)
    thread.start()

    failures: list[tuple[VideoJob, Exception]] = []
    try:
        while True:
            cancel_token.raise_if_cancelled()
            try:
                item = work_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is done:
                break
            job, exc = item
            if exc is not None:
                if isinstance(exc, PipelineCancelled):
                    raise exc
                if not isinstance(exc, Exception):
                    raise exc
                if not continue_on_error:
                    raise exc
                failures.append((job, exc))
                continue
            try:
                process(job)
            except PipelineCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                if not continue_on_error or isinstance(exc, UnsupportedGpuError) or is_gpu_memory_error(exc):
                    raise
                failures.append((job, exc))
    except BaseException:
        # Fail-fast must also stop an ffmpeg extraction already running one job
        # ahead. Keep the original exception as the caller-visible failure while
        # the shared token makes run()/extract_audio terminate and remove .wav.part.
        stop_producer.set()
        cancel_token.request()
        raise
    finally:
        stop_producer.set()
        thread.join(timeout=10.0)
    return failures


def is_video_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS


def discover_videos(input_path: Path, recursive: bool) -> list[Path]:
    if input_path.is_file():
        if not is_video_file(input_path):
            raise SystemExit(f"Input file is not a supported video: {input_path}")
        return [input_path]
    if not input_path.is_dir():
        raise SystemExit(f"Missing input video or directory: {input_path}")

    iterator = input_path.rglob("*") if recursive else input_path.iterdir()
    return sorted((path.resolve() for path in iterator if is_video_file(path)), key=lambda item: str(item).lower())


def output_path_for(
    video: Path,
    input_path: Path,
    output_dir: Path,
    recursive: bool,
    target_language: str | TargetLanguage = TargetLanguage.SIMPLIFIED_CHINESE,
) -> Path:
    suffix = ".ja.srt" if target_language == "ja" else f"{output_language_suffix(target_language)}.srt"
    if input_path.is_dir():
        if recursive:
            relative = video.relative_to(input_path).with_suffix(suffix)
            return (output_dir / relative).resolve()
        try:
            relative_parent = video.parent.relative_to(input_path)
        except ValueError:
            relative_parent = Path()
        if relative_parent == Path():
            return (output_dir / f"{video.stem}{suffix}").resolve()
        safe_parent = "__".join(relative_parent.parts)
        return (output_dir / f"{safe_parent}__{video.stem}{suffix}").resolve()
    return (output_dir / f"{video.stem}{suffix}").resolve()


def work_dir_for(video: Path, input_path: Path, work_dir: Path, recursive: bool) -> Path:
    if input_path.is_dir() and recursive:
        relative = video.relative_to(input_path).with_suffix("")
        return (work_dir / relative).resolve()
    return (work_dir / video.stem).resolve()


def _asr_language(args: argparse.Namespace) -> str:
    language = getattr(args, "language", "ja")
    return "Japanese" if language == "ja" else language


def _anime_compat_overrides(args: argparse.Namespace) -> dict:
    """Map old anime-tuning --qwen-* aliases only when the new --anime-* value is unset."""
    overrides: dict = {}
    if getattr(args, "anime_timestamp_mode", None) is None and getattr(args, "qwen_timestamp_mode", None) is not None:
        overrides["timestamp_mode"] = args.qwen_timestamp_mode
    if getattr(args, "anime_scene_backend", None) is None and getattr(args, "qwen_scene_backend", None) is not None:
        overrides["scene_backend"] = args.qwen_scene_backend
    return overrides


def asr_config_for_command(args: argparse.Namespace) -> QwenAsrConfig | AnimeAsrConfig:
    profile = VRAM_PROFILES.get(getattr(args, "vram_profile", None))
    profile_overrides = {"batch_size": profile.asr_batch_size} if profile is not None else {}
    if args.asr == "anime":
        overrides = {
            "language": _asr_language(args),
            "min_cue_seconds": getattr(args, "min_cue_seconds", 0.3),
            "text_backend": "anime",
            **_anime_compat_overrides(args),
            **profile_overrides,
        }
        if profile is not None:
            overrides["text_batch_size"] = 0
            if profile.anime_dtype is not None:
                overrides["dtype"] = profile.anime_dtype
        return config_from_prefixed(
            args,
            AnimeAsrConfig,
            prefix="anime_",
            overrides=overrides,
            none_means_default=True,
        )
    return config_from_prefixed(
        args,
        QwenAsrConfig,
        prefix="qwen_",
        overrides={
            "language": _asr_language(args),
            "min_cue_seconds": getattr(args, "min_cue_seconds", 0.3),
            "text_backend": "qwen",
            **profile_overrides,
        },
        none_means_default=True,
    )


def build_qwen_command(
    args: argparse.Namespace,
    audio: Path,
    ja_srt: Path,
    meta_output: Path | None = None,
) -> list[str]:
    """Assemble the Qwen transcription sub-command.

    The qwen and anime backends share the same sub-script but use separate top-level
    config surfaces, so backend defaults cannot leak across lines.
    """
    cfg = asr_config_for_command(args)
    command = [
        sys.executable,
        str(QWEN_TRANSCRIBE_SCRIPT),
        str(audio),
        str(ja_srt),
        "--model",
        str(QWEN_ASR_MODEL),
        "--forced-aligner",
        str(QWEN_ALIGNER_MODEL),
        *config_to_cli_args(cfg),
    ]
    if meta_output is not None:
        command.extend(["--meta-output", str(meta_output)])
    return command


def validate_runtime_args(args: argparse.Namespace) -> None:
    """Validate cross-field combinations that argparse choices cannot express."""
    if args.asr not in {"anime", "qwen"}:
        raise SystemExit("--asr must be one of: anime, qwen")
    asr_cfg = asr_config_for_command(args)
    raise_for_config_issues(
        validate_asr_config(asr_cfg),
        prefix=f"{args.asr}-",
        option_overrides={"min_cue_seconds": "--min-cue-seconds"},
    )
    profile = getattr(args, "vram_profile", None)
    japanese_only = getattr(args, "japanese_only", False)
    translator = None if japanese_only else getattr(args, "translator", "galtransl")
    if profile is not None and not profile_supports_models(profile, args.asr, translator):
        raise SystemExit("Qwen ASR requires the 12 GiB profile or above." if japanese_only
                         else "VRAM profiles below 12 GiB require Anime Whisper and GalTransl 7B.")
    if args.asr == "qwen":
        cfg = asr_cfg
        if (
            cfg.timestamp_mode == "vad_only"
            and cfg.vad_backend == "whisperseg"
            and cfg.whisperseg_context_mode != "none"
        ):
            raise SystemExit(
                "Qwen vad_only cannot be combined with WhisperSeg context merge. "
                "Use --qwen-whisperseg-context-mode none, or use "
                "--qwen-timestamp-mode aligner_fallback for long-context Qwen recognition."
            )
    if japanese_only:
        return

    target = job_output_language(args)
    if translator not in {"sakura", "galtransl", "sugoi"}:
        raise SystemExit("--translator must be one of: galtransl, sakura, sugoi")
    if not translator_supports_target(translator, target):
        raise SystemExit(f"Translator '{translator}' does not support target language '{target}'.")
    if translator == "sugoi" and getattr(args, "context_size", None) is not None:
        raise SystemExit("--context-size is not supported by the Sugoi translator.")
    if translator == "sugoi" and getattr(args, "glossary", None) is not None:
        raise SystemExit("--glossary is not supported by the Sugoi translator.")
    opencc_config = getattr(args, "opencc_config", DEFAULT_OPENCC_CONFIG)
    if opencc_config not in OPENCC_CONFIGS:
        raise SystemExit(f"--opencc-config must be one of: {', '.join(OPENCC_CONFIGS)}")
    settings = resolve_translation_settings(
        translator,
        target,
        context_size=getattr(args, "context_size", None),
        batch_size=getattr(args, "translate_batch_size", None),
        wrap_chars=getattr(args, "display_wrap_max_chars", None),
    )
    common = {
        "lead_out_seconds": getattr(args, "lead_out_seconds", 0.5),
        "min_display_seconds": getattr(args, "min_display_seconds", 1.5),
    }
    if translator == "galtransl":
        translate_cfg = GalTranslTranslateConfig(
            context_size=settings.context_size,
            batch_size=settings.batch_size,
            **common,
        )
    elif translator == "sugoi":
        translate_cfg = SugoiTranslateConfig(batch_size=settings.batch_size, **common)
    else:
        translate_cfg = SakuraTranslateConfig(context_size=settings.context_size, **common)
    raise_for_config_issues(validate_translation_config(translate_cfg))

    if not getattr(args, "bilingual", True):
        return
    bilingual_cfg = config_from_prefixed(
        args,
        BilingualAssConfig,
        prefix="bilingual_",
        overrides={
            "colour_by_speaker": getattr(args, "colour_by_speaker", False),
            "gender_confidence": getattr(args, "gender_confidence", 0.6),
        },
    )
    raise_for_config_issues(
        validate_bilingual_config(bilingual_cfg),
        prefix="bilingual-",
        option_overrides={"gender_confidence": "--gender-confidence"},
    )


def translate_backend(args: argparse.Namespace) -> tuple[Path, Path]:
    translator = getattr(args, "translator", "galtransl")
    if translator == "sakura":
        return SAKURA_TRANSLATE_SCRIPT, SAKURA_MODEL
    if translator == "sugoi":
        return SUGOI_TRANSLATE_SCRIPT, SUGOI_MODEL
    return GALTRANSL_TRANSLATE_SCRIPT, GALTRANSL_MODEL


def build_translate_command(args: argparse.Namespace, input_srt: Path, output_srt: Path) -> list[str]:
    translate_script, translate_model = translate_backend(args)
    settings = resolve_translation_settings(
        args.translator,
        getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value),
        context_size=args.context_size,
        batch_size=args.translate_batch_size,
        wrap_chars=getattr(args, "display_wrap_max_chars", None),
    )

    common = {
        "context_size": settings.context_size,
        "lead_out_seconds": args.lead_out_seconds,
        "min_display_seconds": args.min_display_seconds,
    }
    if args.translator == "galtransl":
        cfg = GalTranslTranslateConfig(
            batch_size=settings.batch_size,
            **common,
        )
    elif args.translator == "sugoi":
        common.pop("context_size")
        cfg = SugoiTranslateConfig(
            batch_size=settings.batch_size,
            **common,
        )
    else:
        cfg = SakuraTranslateConfig(**common)

    command = [
        sys.executable,
        str(translate_script),
        str(input_srt),
        "--output",
        str(output_srt),
        "--model-path",
        str(translate_model),
        *config_to_cli_args(cfg),
    ]
    if getattr(args, "translate_seed", None) is not None:
        command.extend(("--seed", str(args.translate_seed)))
    if getattr(args, "translate_flash_attn", False):
        command.append("--flash-attn")
    profile = VRAM_PROFILES.get(getattr(args, "vram_profile", None))
    if profile is not None:
        if profile.translation_gpu_layers is not None:
            command.extend(("--n-gpu-layers", str(profile.translation_gpu_layers)))
        if profile.translation_ubatch is not None:
            command.extend(("--n-ubatch", str(profile.translation_ubatch)))
    if args.translator in ("galtransl", "sakura"):
        if getattr(args, "glossary", None) is not None:
            command.extend(("--glossary", str(Path(args.glossary).expanduser())))
        if getattr(args, "no_glossary", False):
            command.append("--no-glossary")
    return command


def build_bilingual_command(args: argparse.Namespace, zh_srt: Path, ja_srt: Path, output_ass: Path, audio: Path) -> list[str]:
    cfg = config_from_prefixed(
        args,
        BilingualAssConfig,
        prefix="bilingual_",
        overrides={
            "colour_by_speaker": args.colour_by_speaker,
            "gender_confidence": args.gender_confidence,
        },
    )
    command = [
        sys.executable,
        str(BILINGUAL_SCRIPT),
        "--target-srt",
        str(zh_srt),
        "--ja-srt",
        str(ja_srt),
        "--output",
        str(output_ass),
        *config_to_cli_args(cfg),
    ]
    if args.colour_by_speaker:
        command.extend(["--audio", str(audio)])
    return command


def build_quality_command(
    args: argparse.Namespace,
    ja_srt: Path,
    zh_srt: Path | None,
    audio: Path,
    output: Path,
    metrics_jsonl: Path,
    metrics_label: str,
    qwen_metadata: Path | None,
) -> list[str]:
    cfg = QualityReportConfig()
    if getattr(args, "asr", None) in ("anime", "qwen"):
        asr_cfg = asr_config_for_command(args)
        for name in (
            "whisperseg_model", "whisperseg_max_speech", "whisperseg_hard_max_speech",
            "whisperseg_soft_split_lookback", "whisperseg_max_group",
            "whisperseg_chunk_threshold", "whisperseg_threshold", "whisperseg_min_frame_seconds",
        ):
            setattr(cfg, name, getattr(asr_cfg, name))
    if getattr(args, "quality_vad_backend", None):
        cfg.vad_backend = args.quality_vad_backend
    command = [
        sys.executable,
        str(QUALITY_REPORT_SCRIPT),
        "--ja-srt",
        str(ja_srt),
        "--audio",
        str(audio),
        "--output",
        str(output),
        # Shared history file across videos and runs, for comparing tuning changes.
        "--metrics-jsonl",
        str(metrics_jsonl),
        "--metrics-label",
        metrics_label,
        *config_to_cli_args(cfg),
    ]
    if zh_srt is not None:
        command.extend(("--target-srt", str(zh_srt), "--target-language", job_output_language(args)))
    if qwen_metadata is not None:
        command.extend(["--qwen-metadata", str(qwen_metadata)])
    return command


def _stage_fields(video: Path, job_index: int, job_total: int, stage: str) -> dict:
    stage_index = PIPELINE_STAGES.index(stage) + 1
    return {
        "stage": stage,
        "stage_index": stage_index,
        "stage_total": len(PIPELINE_STAGES),
        "video": video,
        "job_index": job_index,
        "job_total": job_total,
    }


QUALITY_STEPS = {
    "structure": 0.05, "vad": 0.10, "coverage": 0.55, "gaps": 0.65,
    "translation": 0.75, "write": 0.85, "metrics": 0.95,
}


@contextmanager
def output_operation(log: JobLog, events: EventWriter, job: dict, step: str,
                     cancel_token: CancellationToken, **fields) -> Iterator[None]:
    """Report a real operation without changing stage indices or signalling fake progress."""
    cancel_token.raise_if_cancelled()
    events.emit("job_progress", status_key=step, **job, **fields)
    started = time.monotonic()
    stopped = threading.Event()

    def note(message: str) -> None:
        log.print(f"[output] {step} {message} ({time.monotonic() - started:.2f}s)")

    def slow_log() -> None:
        interval = 30
        while not stopped.wait(interval):
            try:
                note("still running")
            except OSError:
                return
            interval = 90 if interval == 30 else 120

    note("started")
    watcher = threading.Thread(target=slow_log, daemon=True)
    watcher.start()
    try:
        yield
    except BaseException as exc:
        try:
            note(f"stopped: {type(exc).__name__}")
        except OSError:
            pass
        raise
    else:
        note("finished")
    finally:
        stopped.set()
        watcher.join()


def run_stage_command(
    stage: str,
    command: list[str],
    log: JobLog,
    events: EventWriter,
    cancel_token: CancellationToken,
    video: Path,
    job_index: int,
    job_total: int,
    post_commands: Iterable[list[str]] = (),
    progress_total: int | None = None,
    translation_session: StagedTranslation | None = None,
    emit_completed: bool = True,
) -> None:
    fields = _stage_fields(video, job_index, job_total, stage)
    initial_status = {
        "asr": "正在准备日语识别",
        "translate": "正在加载翻译模型",
        "ass": "正在生成双语 ASS",
        "quality": "正在生成质量报告",
    }.get(stage)
    initial_status_key = {
        "asr": "prepare_asr",
        "translate": "load_translation",
        "ass": "generate_ass",
        "quality": "generate_quality",
    }.get(stage)
    events.emit("stage_started", status=initial_status, status_key=initial_status_key, status_args={}, **fields)

    # The caller owns the subtitle input path. Passing its cue count explicitly
    # keeps progress independent from the translate command's argv ordering.
    translation_total = progress_total if stage == "translate" and progress_total is not None else -1
    translation_done = 0

    def report_output(line: str) -> None:
        nonlocal translation_done
        if stage == "quality":
            match = re.fullmatch(r"\[quality\] ([a-z]+)(?: (\d{1,9})/(\d{1,9}))?", line)
            if match and (step := match[1]) in QUALITY_STEPS:
                value = QUALITY_STEPS[step]
                counts = {}
                if step == "vad" and match[2] and 0 < int(match[2]) <= int(match[3]):
                    counts = {"current": int(match[2]), "total": int(match[3])}
                    value += 0.40 * counts["current"] / counts["total"]
                events.emit("stage_progress", status_key=f"quality_{step}", status_args=counts,
                            progress=value, **fields)
            return
        status: str | None = None
        status_key: str | None = None
        status_args: dict[str, int] = {}
        progress: float | None = None
        match = re.search(r"\[anime-gen\]\s+(\d+)/(\d+)", line)
        if match:
            current, total = map(int, match.groups())
            status = f"正在进行 Anime 识别（{current}/{total}）"
            status_key, status_args = "anime_recognising", {"current": current, "total": total}
            progress = 0.15 + 0.55 * current / max(1, total)
        match = re.search(r"\[anime-align\]\s+(\d+)/(\d+)", line)
        if match:
            current, total = map(int, match.groups())
            status = f"正在进行强制对齐（{current}/{total}）"
            status_key, status_args = "forced_alignment", {"current": current, "total": total}
            progress = 0.72 + 0.23 * current / max(1, total)
        match = re.search(r"\[(?:main|retry)\]\s+(\d+)/(\d+)", line)
        if match:
            current, total = map(int, match.groups())
            status = f"正在进行 Qwen 识别（{current}/{total}）"
            status_key, status_args = "qwen_recognising", {"current": current, "total": total}
            progress = 0.18 + 0.72 * current / max(1, total)
        if line.startswith("semantic scenes:"):
            status, progress = "正在分析语义场景", 0.04
            status_key = "semantic_scenes"
        elif line.startswith("WhisperSeg ready:"):
            status, progress = "正在分析语音片段", 0.08
            status_key = "speech_segments"
        elif line.startswith("anime ASR:"):
            status, progress = "正在加载 Anime 模型", 0.12
            status_key = "anime_loading"
        elif line.startswith("Qwen ASR:"):
            status, progress = "正在运行 Qwen 日语识别", 0.15
            status_key = "qwen_running"
        elif line.startswith("anime done:"):
            status, progress = "正在整理日语字幕", 0.97
            status_key = "asr_finalising"
        elif stage == "translate" and translation_total > 0:
            translated = re.match(r"(\d+):\s", line)
            if translated:
                translation_done = min(translation_total, translation_done + 1)
                status = f"正在翻译字幕（{translation_done}/{translation_total}）"
                status_key = "translating"
                status_args = {"current": translation_done, "total": translation_total}
                progress = translation_done / translation_total
        if status is not None:
            events.emit(
                "stage_progress",
                status=status,
                status_key=status_key,
                status_args=status_args,
                progress=progress,
                **fields,
            )

    try:
        if translation_session is None:
            # Keep display-only switches out of artifact/metrics identities.
            run([*command, "--progress"] if stage == "quality" else command, log, cancel_token, report_output)
        else:
            def report_translation(line: str) -> None:
                log.print(line)
                report_output(line)

            translation_session.translate(command[2:], cancel_token, report_translation)
        for post_command in post_commands:
            run(post_command, log, cancel_token)
    except PipelineCancelled:
        events.emit("stage_cancelled", **fields)
        raise
    except Exception as exc:
        events.emit("stage_failed", **_failure_fields(exc), **fields)
        raise
    if emit_completed:
        events.emit("stage_completed", **fields)


def process_video(
    args: argparse.Namespace,
    video: Path,
    output: Path,
    job_dir: Path,
    audio: Path,
    *,
    events: EventWriter | None = None,
    cancel_token: CancellationToken | None = None,
    job_index: int = 1,
    job_total: int = 1,
    asr_prepared: bool = False,
) -> Path | None:
    events = events or EventWriter()
    cancel_token = cancel_token or CancellationToken()
    job_dir.mkdir(parents=True, exist_ok=True)
    log = JobLog(job_dir / "pipeline.log")
    try:
        log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} start {video.name} ===")
        terms_report = process_video_stages(
            args,
            video,
            output,
            job_dir,
            audio,
            log,
            events=events,
            cancel_token=cancel_token,
            job_index=job_index,
            job_total=job_total,
            asr_prepared=asr_prepared,
        )
        log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} done {video.name} ===")
        return terms_report
    except PipelineCancelled:
        log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} CANCELLED {video.name} ===")
        raise
    except BaseException as exc:
        log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} FAILED {video.name}: {exc!r} ===")
        raise
    finally:
        log.close()


def process_asr_stage(
    args: argparse.Namespace,
    video: Path,
    audio: Path,
    ja_srt: Path,
    log: JobLog,
    events: EventWriter,
    cancel_token: CancellationToken,
    job_index: int,
    job_total: int,
) -> None:
    cancel_token.raise_if_cancelled()
    ja_meta = ja_srt.with_suffix(ja_srt.suffix + ".meta.json")
    asr_manifest = asr_manifest_path(ja_srt)
    transcribe_command = build_qwen_command(args, audio, ja_srt, ja_meta)
    verify_inputs = uses_verified_outputs(args)
    if (
        args.resume
        and asr_provenance_matches(asr_manifest, args, audio, ja_srt, ja_meta)
    ):
        log.print(f"Resume: skipping transcription, reusing {ja_srt}")
        events.emit("stage_skipped", reason="resume", **_stage_fields(video, job_index, job_total, "asr"))
    else:
        try:
            check_profile_memory(args, "asr", cancel_token, log)
        except (GpuMemoryError, UnsupportedGpuError) as exc:
            events.emit("stage_failed", **_failure_fields(exc), **_stage_fields(video, job_index, job_total, "asr"))
            raise
        asr_manifest.unlink(missing_ok=True)
        fields = _stage_fields(video, job_index, job_total, "asr")
        try:
            if verify_inputs:
                verify_staged_source(video, audio)
            models = asr_models_identity(args)
        except (OSError, RuntimeError) as exc:
            events.emit("stage_failed", **_failure_fields(exc), **fields)
            raise
        run_stage_command(
            "asr",
            transcribe_command,
            log,
            events,
            cancel_token,
            video,
            job_index,
            job_total,
            emit_completed=False,
        )
        try:
            if verify_inputs:
                verify_staged_source(video, audio)
                if models != asr_models_identity(args):
                    raise RuntimeError("ASR model changed during transcription")
            write_asr_provenance(asr_manifest, args, audio, ja_srt, ja_meta, models)
        except Exception as exc:
            events.emit("stage_failed", **_failure_fields(exc), **fields)
            raise
        events.emit("stage_completed", **fields)


def process_video_stages(
    args: argparse.Namespace,
    video: Path,
    output: Path,
    job_dir: Path,
    audio: Path,
    log: JobLog,
    *,
    events: EventWriter | None = None,
    cancel_token: CancellationToken | None = None,
    job_index: int = 1,
    job_total: int = 1,
    asr_prepared: bool = False,
) -> Path | None:
    events = events or EventWriter()
    cancel_token = cancel_token or CancellationToken()
    cancel_token.raise_if_cancelled()
    log.print(f"\n==> Processing {video}")
    output.parent.mkdir(parents=True, exist_ok=True)
    ja_srt = job_dir / f"{video.stem}.ja.srt"

    if not asr_prepared:
        process_asr_stage(args, video, audio, ja_srt, log, events, cancel_token, job_index, job_total)

    terms_report = None
    if getattr(args, "japanese_only", False):
        events.emit("stage_skipped", reason="disabled", **_stage_fields(video, job_index, job_total, "translate"))
    else:
        terms_report = process_translation_stage(
            args, video, output, job_dir, ja_srt, log,
            events, cancel_token, job_index, job_total,
        )
    process_output_stages(args, video, output, job_dir, audio, ja_srt, log,
                          events, cancel_token, job_index, job_total, asr_prepared)
    return terms_report


def process_translation_stage(
    args: argparse.Namespace,
    video: Path,
    output: Path,
    job_dir: Path,
    translate_input_srt: Path,
    log: JobLog,
    events: EventWriter,
    cancel_token: CancellationToken,
    job_index: int,
    job_total: int,
    translation_session: StagedTranslation | None = None,
) -> Path | None:
    cancel_token.raise_if_cancelled()
    output.parent.mkdir(parents=True, exist_ok=True)
    target_language = getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value)
    translation_manifest = job_dir / f"{video.stem}.{target_language}.translation.json"
    # Traditional Chinese is deliberately derived from the Chinese translator's
    # Simplified output. Keep that intermediate in the job directory, then convert
    # cue text with generic OpenCC s2t before wrapping/ASS generation.
    translated_output = output
    translate_post_commands: list[list[str]] = []
    opencc_config = getattr(args, "opencc_config", DEFAULT_OPENCC_CONFIG)
    if target_language == TargetLanguage.TRADITIONAL_CHINESE.value:
        translated_output = job_dir / f"{video.stem}.zh-s.srt"
        translate_post_commands.append([
            sys.executable,
            str(OPENCC_SCRIPT),
            str(translated_output),
            "--output",
            str(output),
            "--config",
            opencc_config,
        ])
    glossary_identity: dict[str, object] | None = None
    translator = getattr(args, "translator", "galtransl")
    terms_path = translated_output.with_suffix(".terms.txt") if translator in ("galtransl", "sakura") else None
    terms_report = None
    staged = getattr(args, "queue_manifest", None) is not None
    raw_path = job_dir / f"{video.stem}.{target_language}.raw.srt"
    raw_review = translation_review_path(raw_path)
    raw_terms = raw_path.with_suffix(".terms.txt")
    raw_manifest = raw_path.with_suffix(".json")
    raw_identity = None
    raw_record = None
    if staged:
        raw_identity = translation_provenance(
            args, translate_input_srt, glossary_identity=getattr(args, "queue_glossary_identity", None),
        )
        raw_identity.pop("display_wrap_max_chars", None)
        raw_identity.pop("opencc_config", None)
        if args.resume:
            try:
                candidate = read_json_object(raw_manifest)
                if (candidate and candidate.get("key") == raw_identity
                        and candidate.get("clean") is True
                        and output_identity_matches(raw_path, candidate.get("srt"))
                        and output_identity_matches(raw_review, candidate.get("review"))
                        and (read_translation_review(raw_path) or {}).get("review_count") == 0
                        and (candidate.get("terms") is None
                             or output_identity_matches(raw_terms, candidate["terms"]))):
                    raw_record = candidate
            except (OSError, ValueError):
                pass

    def verify_translation_inputs() -> None:
        if raw_identity is not None:
            model = translate_backend(args)[1]
            if (model_identity(model) if model.exists() else None) != raw_identity.get("model"):
                raise TranslationSessionError("Translation model changed during translation")
            verify_stage_files({translate_input_srt: raw_identity["input"]})

    translate_fields = _stage_fields(video, job_index, job_total, "translate")
    deferred_translate_event: str | None = None
    if (
        args.resume
        and translation_is_complete(output, translate_input_srt)
        and (read_translation_review(output) or {}).get("review_count") == 0
        and translation_provenance_matches(
            translation_manifest, args, translate_input_srt, output
        )
    ):
        log.print(f"Resume: skipping translation, reusing {output}")
        events.emit("stage_skipped", reason="resume", **translate_fields)
        translation_ran = False
        if terms_path is not None:
            saved_report = (read_json_object(translation_manifest) or {}).get("terms_report")
            try:
                if saved_report and saved_report == hashed_output_identity(terms_path):
                    terms_report = terms_path
            except OSError:
                pass
    elif raw_record is not None:
        deferred_translate_event = "stage_skipped"
        try:
            cancel_token.raise_if_cancelled()
            translation_manifest.unlink(missing_ok=True)
            atomic_copy_file(raw_path, translated_output)
            atomic_copy_file(raw_review, translation_review_path(translated_output))
            if terms_path is not None and raw_record.get("terms") is not None:
                atomic_copy_file(raw_terms, terms_path)
                terms_report = terms_path
            for command in translate_post_commands:
                run(command, log, cancel_token)
        except PipelineCancelled:
            events.emit("stage_cancelled", **translate_fields)
            raise
        except Exception as exc:
            events.emit("stage_failed", **_failure_fields(exc), **translate_fields)
            raise
        glossary_identity = getattr(args, "queue_glossary_identity", None)
        translation_ran = True
        log.print(f"Resume: reusing verified raw translation {raw_path}")
    else:
        source_cue_count = srt_cue_count(translate_input_srt)
        if (getattr(args, "vram_profile", None) is not None and source_cue_count
                and (translation_session is None or translation_session.model is None)):
            try:
                check_profile_memory(args, "translate", cancel_token, log)
            except (GpuMemoryError, UnsupportedGpuError) as exc:
                events.emit("stage_failed", **_failure_fields(exc), **translate_fields)
                raise
        translation_manifest.unlink(missing_ok=True)
        deferred_translate_event = "stage_completed"
        with ExitStack() as stack:
            translate_args = args
            if getattr(args, "translator", "galtransl") != "sugoi" and getattr(args, "glossary", None) is not None:
                snapshot = getattr(args, "queue_glossary_snapshot", None)
                glossary_identity = getattr(args, "queue_glossary_identity", None)
                if snapshot is None:
                    snapshot, glossary_identity = stack.enter_context(
                        snapshot_glossary_file(Path(args.glossary), job_dir)
                    )
                translate_args = argparse.Namespace(**vars(args))
                translate_args.glossary = snapshot
            translate_command = build_translate_command(translate_args, translate_input_srt, translated_output)
            staged_report = None
            if terms_path is not None:
                report_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix=".terms-", dir=job_dir))
                staged_report = Path(report_dir) / "report.txt"
                translate_command.extend(("--terms-report", str(staged_report)))
            staged_output = None
            if getattr(args, "queue_manifest", None) is not None:
                # Keep the previous output until the new translation has finished.
                translated_output.parent.mkdir(parents=True, exist_ok=True)
                temporary = stack.enter_context(tempfile.TemporaryDirectory(
                    prefix=".translate-", dir=translated_output.parent,
                ))
                staged_output = Path(temporary) / translated_output.name
                translate_command[translate_command.index("--output") + 1] = str(staged_output)
            run_stage_command(
                "translate", translate_command, log, events, cancel_token, video, job_index, job_total,
                post_commands=translate_post_commands if staged_output is None else (),
                progress_total=source_cue_count,
                translation_session=translation_session,
                emit_completed=False,
            )
            try:
                if staged_output is not None:
                    verify_translation_inputs()
                    if not staged_output.is_file() or srt_cue_count(staged_output) != source_cue_count:
                        raise ValueError("Translation did not preserve the Japanese subtitle count")
                    cancel_token.raise_if_cancelled()
                    staged_review = translation_review_path(staged_output)
                    review_content = require_translation_review(staged_output)
                    if raw_identity is not None:
                        raw_manifest.unlink(missing_ok=True)
                        atomic_copy_file(staged_output, raw_path)
                        atomic_copy_file(staged_review, raw_review)
                        raw_terms_identity = None
                        if staged_report is not None and staged_report.is_file():
                            atomic_copy_file(staged_report, raw_terms)
                            raw_terms_identity = hashed_output_identity(raw_terms)
                        atomic_write_json(raw_manifest, {
                            "key": raw_identity, "srt": hashed_output_identity(raw_path),
                            "review": hashed_output_identity(raw_review), "terms": raw_terms_identity,
                            "clean": review_content.get("review_count") == 0,
                        })
                    staged_output.replace(translated_output)
                    staged_review.replace(translation_review_path(translated_output))
                    for command in translate_post_commands:
                        run(command, log, cancel_token)
                if terms_path is not None and staged_report is not None and staged_report.is_file():
                    atomic_copy_file(staged_report, terms_path)
                    terms_report = terms_path
                    log.print(f"Terminology report: {terms_report}")
            except PipelineCancelled:
                events.emit("stage_cancelled", **translate_fields)
                raise
            except Exception as exc:
                events.emit("stage_failed", **_failure_fields(exc), **translate_fields)
                raise
        translation_ran = True

    try:
        wrap_max_chars = resolve_translation_settings(
            getattr(args, "translator", "galtransl"),
            target_language,
            context_size=getattr(args, "context_size", None),
            batch_size=getattr(args, "translate_batch_size", None),
            wrap_chars=getattr(args, "display_wrap_max_chars", None),
        ).wrap_chars
        wrapped = (
            wrap_srt_display_file(output, wrap_max_chars, target_language)
            if translation_ran
            else 0
        )
        if wrapped:
            log.print(
                f"Display wrapping: {wrapped} cues split for display "
                f"(preferred_max_chars={wrap_max_chars})"
            )
        if target_language == TargetLanguage.ENGLISH.value:
            overlong = count_overlong_srt_lines(output, wrap_max_chars)
            if overlong:
                log.print(
                    f"Display warning: {overlong} English cues cannot fit within "
                    f"two lines of {wrap_max_chars} characters; kept as balanced two-line subtitles."
                )
        review_source = translated_output if translation_ran else output
        review = require_translation_review(review_source)
        review_count = review["review_count"]
        if review_source != output and review:
            if review_count:
                from opencc import OpenCC
                converter = OpenCC(opencc_config)
                for cue in review.get("cues", []):
                    if isinstance(cue.get("output"), str):
                        cue["output"] = converter.convert(cue["output"])
            atomic_write_json(translation_review_path(output), review)
        verify_translation_inputs()
        if review_count:
            translation_manifest.unlink(missing_ok=True)
            log.print(f"Translation needs review: {review_count} cues; {translation_review_path(output)}")
            events.emit("stage_warning", review_count=review_count, report=translation_review_path(output),
                        **translate_fields)
        elif translation_ran:
            write_translation_provenance(
                translation_manifest,
                args,
                translate_input_srt,
                output,
                glossary_identity=glossary_identity,
                terms_report=terms_report,
            )
    except PipelineCancelled:
        if deferred_translate_event is not None:
            events.emit("stage_cancelled", **translate_fields)
        raise
    except Exception as exc:
        if deferred_translate_event is not None:
            events.emit("stage_failed", **_failure_fields(exc), **translate_fields)
        raise

    if deferred_translate_event == "stage_skipped":
        events.emit("stage_skipped", reason="resume", **translate_fields)
    elif deferred_translate_event == "stage_completed":
        events.emit("stage_completed", **translate_fields)

    return terms_report


def quality_report_path(
    job_dir: Path,
    stem: str,
    target_language: str = TargetLanguage.SIMPLIFIED_CHINESE.value,
) -> Path:
    if target_language == TargetLanguage.SIMPLIFIED_CHINESE.value:
        return job_dir / f"{stem}.quality.txt"
    return job_dir / f"{stem}.{target_language}.quality.txt"


def finished_job_key(
    args: argparse.Namespace,
    job: VideoJob,
    *,
    asr_models: dict[str, object] | None = None,
) -> dict:
    runtime_only = {
        "config", "input", "output", "print_config", "continue_on_error",
        "queue_manifest", "queue_parent_pid", "event_log", "cancel_file",
        "extract_workers", "resume", "reuse_asr_models", "reuse_translation_model",
        "queue_glossary_snapshot", "queue_glossary_identity",
    }
    settings = {
        key: str(value) if isinstance(value, Path) else value
        for key, value in vars(args).items()
        if key not in runtime_only
    }
    japanese_only = getattr(args, "japanese_only", False)
    if japanese_only:
        settings = {
            key: value for key, value in settings.items()
            if not key.startswith(("translate", "bilingual")) and key not in {
                "translator", "target_language", "context_size", "display_wrap_max_chars", "lead_out_seconds",
                "min_display_seconds", "glossary", "no_glossary", "opencc_config",
                "colour_by_speaker", "gender_confidence", "output_japanese",
            }
        }
    else:
        settings.pop("japanese_only", None)
        if settings.get("translate_seed") == 0:
            settings["explicit_zero_seed"] = True
    if not settings.get("output_japanese"):
        settings.pop("output_japanese", None)
    profile = VRAM_PROFILES.get(settings.pop("vram_profile", None))
    if profile is not None:
        batch_key = f"{args.asr}_batch_size"
        # Anime's default is represented as None by the top-level parser.
        settings[batch_key] = None if args.asr == "anime" and profile.asr_batch_size == 24 else profile.asr_batch_size
        if settings.get("anime_text_batch_size") is not None:
            settings["anime_text_batch_size"] = None
        if args.asr == "anime" and profile.anime_dtype is not None:
            settings["anime_dtype"] = profile.anime_dtype
        if not japanese_only and profile.translation_gpu_layers is not None:
            settings["translation_gpu_layers"] = profile.translation_gpu_layers
        if not japanese_only and profile.translation_ubatch is not None:
            settings["translation_ubatch"] = profile.translation_ubatch
    source = file_stat_identity(job.video)
    asr_config = asr_config_for_command(args)

    def _identity_for(path: Path) -> dict[str, object] | None:
        return model_identity(path) if path.exists() else None

    models: list[dict[str, object] | None] = [] if japanese_only else [_identity_for(translate_backend(args)[1])]
    text_path = Path(asr_config.text_model).expanduser() if args.asr == "anime" else QWEN_ASR_MODEL
    models.append(
        asr_models["text"] if asr_models is not None and "text" in asr_models else _identity_for(text_path)
    )
    if asr_config.timestamp_mode != "vad_only":
        models.append(
            asr_models["forced_aligner"]
            if asr_models is not None and "forced_aligner" in asr_models
            else _identity_for(QWEN_ALIGNER_MODEL)
        )
    if asr_config.vad_chunks:
        ws_path = Path(asr_config.whisperseg_model).expanduser()
        models.append(
            asr_models["whisperseg"]
            if asr_models is not None and "whisperseg" in asr_models
            else _identity_for(ws_path)
        )
    if not japanese_only and args.bilingual and args.colour_by_speaker:
        models.append(_identity_for(PROJECT_ROOT / "models" / "voice-gender-classifier"))
    glossary_identity = getattr(args, "queue_glossary_identity", None)
    if not japanese_only and glossary_identity is None and getattr(args, "glossary", None) is not None and getattr(args, "translator", "galtransl") != "sugoi":
        glossary_identity = hashed_output_identity(Path(args.glossary).expanduser())
    key = {
        "schema": 1, "source": source, "settings": settings,
        "models": models,
        "glossary": glossary_identity,
    }
    key["asr_processing_schema"] = ASR_PROCESSING_SCHEMA[args.asr]
    return key


def finished_job_path(job: VideoJob, target_language: str = TargetLanguage.SIMPLIFIED_CHINESE.value) -> Path:
    return job.job_dir / f"{job.video.stem}.{target_language}.finished.json"


def cleanup_checkpoint(job: VideoJob, target: str) -> Path:
    return job.job_dir / f"{job.video.stem}.{target}.cleanup.json"


def raw_intermediates(job: VideoJob, target: str, policy: str) -> tuple[Path, ...]:
    if target == "ja" or policy != "final_only":
        return ()
    raw = job.job_dir / f"{job.video.stem}.{target}.raw.srt"
    return raw, translation_review_path(raw), raw.with_suffix(".terms.txt"), raw.with_suffix(".json")


def cleanup_snapshot(job: VideoJob, target: str, policy: str) -> dict:
    """Reconstruct paths locally. A saved record never supplies a path for deletion."""
    stem = job.video.stem
    simplified = job.job_dir / f"{stem}.zh-s.srt" if target == "zh-Hant" else None
    files = cleanup_candidates(policy, job.audio, job.job_dir / f"{stem}.ja.srt", simplified)
    files.extend(raw_intermediates(job, target, policy))
    snapshot = {}
    for path in files:
        try:
            stat = path.lstat()
        except FileNotFoundError:
            continue
        snapshot[path.name] = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
    return snapshot


def verify_stage_files(files: dict[Path, dict | None]) -> None:
    """Validate artifacts captured at the producing stage, before consuming them."""
    for path, expected in files.items():
        if (hashed_output_identity(path) if path.is_file() else None) != expected:
            raise RuntimeError(f"Stage output changed during the queue: {path}")


def verify_staged_source(video: Path, audio: Path) -> None:
    record = read_json_object(audio_manifest_path(audio))
    if record is None or file_stat_identity(video) != record.get("input"):
        raise RuntimeError(f"Source video changed after extraction: {video}")
    expected = record.get("output")
    if not isinstance(expected, dict) or any(
        expected.get(key) != value for key, value in file_stat_identity(audio).items()
    ):
        raise RuntimeError(f"Audio changed after extraction: {audio}")


def process_output_stages(
    args: argparse.Namespace,
    video: Path,
    output: Path,
    job_dir: Path,
    audio: Path,
    ja_srt: Path,
    log: JobLog,
    events: EventWriter,
    cancel_token: CancellationToken,
    job_index: int,
    job_total: int,
    asr_prepared: bool,
    stage_files: dict[Path, dict | None] | None = None,
    before_cleanup: Callable[[dict], None] | None = None,
) -> dict[str, dict]:
    job = {"video": video, "job_index": job_index, "job_total": job_total}

    def operation(step: str, **fields):
        return output_operation(log, events, job, step, cancel_token, **fields)

    cancel_token.raise_if_cancelled()
    if asr_prepared:
        verify_staged_source(video, audio)
        verify_stage_files(stage_files or {})
    output.parent.mkdir(parents=True, exist_ok=True)
    translate_input_srt = ja_srt
    target_language = job_output_language(args)
    translated_output = (
        job_dir / f"{video.stem}.zh-s.srt"
        if target_language == TargetLanguage.TRADITIONAL_CHINESE.value else output
    )
    target_srt = None if target_language == "ja" else output
    review_count = require_translation_review(output)["review_count"] if target_srt else 0
    subtitles = subtitle_output_paths(output, args)
    ready = {"srt": target_srt} if target_srt else {}
    artifacts: dict[Path, dict] = {}

    def build_artifact(
        stage: str,
        command: list[str],
        artifact: Path,
        manifest: Path,
        dependencies: list[Path],
        *,
        precomputed_inputs: list[dict[str, object]] | None = None,
    ) -> None:
        inputs = precomputed_inputs
        if asr_prepared and inputs is None:
            inputs = [hashed_output_identity(path) for path in dependencies if path.is_file()]
        key = {"command": command, "inputs": inputs}
        if asr_prepared and args.resume:
            try:
                previous = read_json_object(manifest)
                if previous and previous.get("key") == key and output_identity_matches(artifact, previous.get("artifact")):
                    artifacts[artifact] = previous["artifact"]
                    events.emit("stage_skipped", reason="resume", **_stage_fields(video, job_index, job_total, stage))
                    return
            except (OSError, ValueError):
                pass
        if asr_prepared:
            manifest.unlink(missing_ok=True)
        run_stage_command(stage, command, log, events, cancel_token, video, job_index, job_total, emit_completed=False)
        fields = _stage_fields(video, job_index, job_total, stage)
        try:
            cancel_token.raise_if_cancelled()
            artifacts[artifact] = hashed_output_identity(artifact)
            if asr_prepared:
                atomic_write_json(manifest, {"key": key, "artifact": artifacts[artifact]})
        except PipelineCancelled:
            events.emit("stage_cancelled", **fields)
            raise
        except Exception as exc:
            events.emit("stage_failed", **_failure_fields(exc), **fields)
            raise
        events.emit("stage_completed", **fields)

    bilingual_output = subtitles.get("ass")
    if bilingual_output is not None:
        bilingual_command = build_bilingual_command(args, output, translate_input_srt, bilingual_output, audio)
        dependencies = [output, ja_srt]
        if getattr(args, "colour_by_speaker", False):
            gender = PROJECT_ROOT / "models" / "voice-gender-classifier"
            dependencies.extend((audio, gender / "model.safetensors", gender / "config.json"))
        with operation("prepare_ass", outputs=ready):
            build_artifact(
                "ass",
                bilingual_command,
                bilingual_output,
                job_dir / f"{video.stem}.{target_language}.ass-stage.json",
                dependencies,
            )
        ready["ass"] = bilingual_output
    else:
        events.emit("stage_skipped", reason="disabled", **_stage_fields(video, job_index, job_total, "ass"))

    if args.quality_report and not args.skip_quality_report:
        report_path = quality_report_path(job_dir, video.stem, target_language)
        qwen_metadata = ja_srt.with_suffix(ja_srt.suffix + ".meta.json")
        quality_command = build_quality_command(
            args,
            translate_input_srt,
            target_srt,
            audio,
            report_path,
            args.work_dir / "metrics.jsonl",
            video.stem,
            qwen_metadata,
        )
        dependencies = [ja_srt, qwen_metadata, audio]
        if target_srt is not None:
            dependencies.insert(0, target_srt)
        with operation("prepare_quality", outputs=ready):
            quality_inputs: list[dict[str, object]] | None = None
            if asr_prepared:
                quality_inputs = [hashed_output_identity(path) for path in dependencies if path.is_file()]
                hashes = [str(item["sha256"]) for item in quality_inputs]
                metrics_key = hashlib.sha256(json.dumps([quality_command, hashes]).encode("utf-8")).hexdigest()
                quality_command.extend(("--metrics-key", metrics_key))
            build_artifact(
                "quality",
                quality_command,
                report_path,
                job_dir / f"{video.stem}.{target_language}.quality-stage.json",
                dependencies,
                precomputed_inputs=quality_inputs,
            )
        log.print(f"Quality report: {report_path}")
    else:
        events.emit("stage_skipped", reason="disabled", **_stage_fields(video, job_index, job_total, "quality"))

    exported_ja = subtitles.get("ja_srt")
    if exported_ja is not None:
        with operation("export_ja", outputs=ready):
            if asr_prepared:
                verify_staged_source(video, audio)
                verify_stage_files(stage_files or {})
            atomic_copy_file(ja_srt, exported_ja)
            ready["ja_srt"] = exported_ja
            log.print(f"Japanese SRT: {exported_ja}")

    copies = subtitle_copy_paths(video, subtitles, args)
    for key, (source, destination) in copies.items():
        if destination == source:
            continue
        step = "copy_ja" if key == "copy_ja" else ("copy_ass" if bilingual_output else "copy_srt")
        with operation(step, outputs=ready):
            if asr_prepared and exported_ja is None:
                verify_staged_source(video, audio)
                verify_stage_files(stage_files or {})
            same_contents = (asr_prepared and args.resume and destination.is_file()
                             and source.stat().st_size == destination.stat().st_size
                             and sha256_file(source) == sha256_file(destination))
            if not same_contents:
                atomic_copy_file(source, destination)
            log.print(f"Subtitle next to video: {destination}")

    with operation("verify_outputs", outputs=ready):
        if asr_prepared:
            verify_staged_source(video, audio)
            verify_stage_files(stage_files or {})
        verify_stage_files(artifacts)
        receipts = {name: hashed_output_identity(path) for name, path in subtitles.items()}
        if exported_ja is not None and receipts["ja_srt"]["sha256"] != sha256_file(ja_srt):
            raise RuntimeError(f"Japanese subtitle export does not match source: {exported_ja}")
        hashes = {path: receipts[name]["sha256"] for name, path in subtitles.items()}
        for key, (source, destination) in copies.items():
            cancel_token.raise_if_cancelled()
            copied = hashed_output_identity(destination)
            if copied["sha256"] != hashes[source]:
                raise RuntimeError(f"Subtitle copy does not match source: {destination}")
            receipts[key] = copied
        if args.quality_report and not args.skip_quality_report:
            receipts["quality"] = artifacts[report_path]
        cancel_token.raise_if_cancelled()
        if before_cleanup is not None and not review_count and effective_cleanup_policy(args) != "keep_all":
            before_cleanup(receipts)

    cleanup_policy = effective_cleanup_policy(args)
    if review_count and cleanup_policy != "keep_all":
        log.print("Keeping ASR/audio intermediates for translation review and retry.")
        cleanup_policy = "keep_all"
    cleanup_fields = _stage_fields(video, job_index, job_total, "cleanup")
    if cleanup_policy == "keep_all":
        events.emit("stage_skipped", reason="keep_all", **cleanup_fields)
    else:
        cancel_token.raise_if_cancelled()
        events.emit("stage_started", policy=cleanup_policy, **cleanup_fields)
        try:
            with operation("cleanup", outputs=ready):
                removed = cleanup_intermediate_files(
                    cleanup_policy, audio, ja_srt, translated_output if translated_output != output else None,
                    cancel_token,
                )
                if asr_prepared:
                    item = VideoJob(job_index, video, output, job_dir, audio)
                    for path in raw_intermediates(item, target_language, cleanup_policy):
                        cancel_token.raise_if_cancelled()
                        if path.is_file():
                            retry_busy(path.unlink, target=path)
                            removed.append(path)
                cancel_token.raise_if_cancelled()
        except PipelineCancelled:
            events.emit("stage_cancelled", **cleanup_fields)
            raise
        except Exception as exc:
            events.emit("stage_failed", policy=cleanup_policy, **_failure_fields(exc), **cleanup_fields)
            raise
        events.emit("stage_completed", policy=cleanup_policy, removed=removed, **cleanup_fields)

    log.print(f"Wrote {output}")
    if bilingual_output is not None:
        log.print(f"Bilingual ASS: {bilingual_output}")
    if ja_srt.exists():
        log.print(f"Intermediate Japanese SRT: {ja_srt}")
    else:
        log.print(f"Cleaned intermediate Japanese SRT: {ja_srt}")
    return receipts


class QueueEvents(EventWriter):
    def __init__(self, path: Path | None, run_id: str, task_ids: list[str]) -> None:
        super().__init__(path)
        self.run_id = run_id
        self.task_ids = task_ids

    def emit(self, event: str, **event_fields) -> None:
        index = event_fields.get("job_index")
        if index is not None:
            event_fields["task_id"] = self.task_ids[index - 1]
        super().emit(event, run_id=self.run_id, **event_fields)


def read_queue_manifest(path: Path) -> tuple[str, list[str], list[Path]]:
    data = read_json_object(path)
    if data is None or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise SystemExit(f"Invalid queue manifest: {path}")
    run_id, tasks = data.get("run_id"), data.get("tasks")
    if not isinstance(run_id, str) or not run_id or not isinstance(tasks, list) or not tasks:
        raise SystemExit(f"Invalid queue manifest: {path}")
    ids = []
    videos = []
    for task in tasks:
        if not isinstance(task, dict):
            raise SystemExit(f"Invalid task in queue manifest: {path}")
        task_id, video = task.get("task_id"), task.get("video")
        if not isinstance(task_id, str) or not task_id or not isinstance(video, str) or not video:
            raise SystemExit(f"Invalid task in queue manifest: {path}")
        candidate = Path(video)
        if "\0" in video or not candidate.is_absolute() or candidate.suffix.lower() not in VIDEO_EXTENSIONS:
            raise SystemExit(f"Invalid video path in queue manifest: {candidate}")
        ids.append(task_id)
        videos.append(candidate.resolve())
    if len(set(ids)) != len(ids) or len({_path_key(video) for video in videos}) != len(videos):
        raise SystemExit("Queue manifest contains duplicate tasks or source paths")
    return run_id, ids, videos


def _early_config_path(argv: list[str]) -> Path | None:
    """Find --config PATH / --config=PATH before argparse runs.

    Scanning argv directly (rather than a parse_known_args pre-pass) lets the file's
    defaults be applied before the single real parse, without tripping over the required
    `input` positional — which argparse still demands on the command line regardless of
    any default a config file might set."""
    for index, token in enumerate(argv):
        if token == "--config" and index + 1 < len(argv):
            return Path(argv[index + 1])
        if token.startswith("--config="):
            return Path(token.split("=", 1)[1])
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate translated subtitles from Japanese videos.")
    parser.add_argument(
        "--config",
        type=Path,
        help="Flat TOML file of defaults for any option below (keys are flag names). A "
        "value flag given on the command line overrides the file; plain on/off switches "
        "(e.g. --quality-report, --resume) can only be turned on, so once set true in the file "
        "the command line cannot turn them back off. See --print-config.",
    )
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="Print the effective configuration as TOML (after applying --config and CLI flags) and exit.",
    )
    parser.add_argument("input", type=Path, nargs="?", help="Input video path or directory")
    parser.add_argument("--queue-manifest", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--queue-parent-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--reuse-asr-models", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--reuse-translation-model", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--extract-workers", type=int, choices=(1, 2), default=1, help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path, help="Output translated SRT path for a single input video")
    parser.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "outputs", help="Output directory")
    parser.add_argument("--work-dir", type=Path, default=PROJECT_ROOT / "work")
    parser.add_argument(
        "--event-log",
        type=Path,
        help="Write GUI-facing pipeline events as flushed JSON Lines (runtime control; not saved in --print-config)",
    )
    parser.add_argument(
        "--cancel-file",
        type=Path,
        help="Cancel cooperatively when this caller-owned control file exists (runtime control; not saved in --print-config)",
    )
    parser.add_argument("--recursive", action="store_true", help="Process videos in subdirectories")
    parser.add_argument("--continue-on-error", action="store_true", help="Continue batch processing after a video fails")
    parser.add_argument("--keep-audio", action="store_true", help="Deprecated: audio is kept by default")
    parser.add_argument("--delete-audio", action="store_true", help="Delete extracted WAV audio after processing")
    parser.add_argument(
        "--cleanup-policy",
        choices=CLEANUP_POLICIES,
        default=None,
        help="Successful-job cleanup: keep_all, delete_audio, or final_only (keeps final subtitles, quality report, and pipeline.log)",
    )
    parser.add_argument("--reuse-existing-audio", action="store_true", help="Skip ffmpeg extraction when the WAV already exists (reuse it)")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip stages only when their manifest, upstream input, settings, model identity, and output hashes match. "
        "The ASS stage always reruns (cheap, no model); quality report reruns only when --quality-report is set.",
    )
    parser.add_argument("--quality-report", action="store_true", help="Write a quality report and append metrics (off by default)")
    parser.add_argument("--skip-quality-report", action="store_true", help="Deprecated compatibility flag; quality reports are off unless --quality-report is set")
    parser.add_argument(
        "--quality-vad-backend",
        choices=("auto", "metadata", "whisperseg"),
        help="VAD source used only by the quality report (default: auto, prefer ASR speech regions)",
    )
    parser.add_argument(
        "--bilingual",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Write a bilingual ASS (translated text on top, Japanese below) next to the translated SRT (default on)",
    )
    parser.add_argument(
        "--output-japanese", action="store_true",
        help="Also export the original Japanese subtitles as a .ja.srt file",
    )
    parser.add_argument(
        "--japanese-only", action="store_true",
        help="Export only Japanese SRT after transcription and alignment",
    )
    bilingual_defaults = BilingualAssConfig()
    parser.add_argument(
        "--bilingual-font",
        default=None,
        help="Target-language ASS font (default: Arial for English, Microsoft YaHei otherwise)",
    )
    parser.add_argument("--bilingual-ja-font", default=bilingual_defaults.ja_font)
    parser.add_argument("--bilingual-zh-font-size", type=int, default=bilingual_defaults.zh_font_size)
    parser.add_argument("--bilingual-ja-font-size", type=int, default=bilingual_defaults.ja_font_size)
    parser.add_argument("--bilingual-zh-colour", default=bilingual_defaults.zh_colour, help="ASS colour &HAABBGGRR for the Chinese line")
    parser.add_argument("--bilingual-ja-colour", default=bilingual_defaults.ja_colour, help="ASS colour &HAABBGGRR for the Japanese line")
    parser.add_argument("--bilingual-play-res-x", type=int, default=bilingual_defaults.play_res_x)
    parser.add_argument("--bilingual-play-res-y", type=int, default=bilingual_defaults.play_res_y)
    parser.add_argument(
        "--colour-by-speaker",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="In bilingual mode, recolour each cue's Chinese line by speaker gender (ECAPA, off by default)",
    )
    parser.add_argument("--bilingual-male-colour", default=bilingual_defaults.male_colour, help="ASS colour for male-speaker Chinese line")
    parser.add_argument("--bilingual-female-colour", default=bilingual_defaults.female_colour, help="ASS colour for female-speaker Chinese line")
    parser.add_argument("--gender-confidence", type=float, default=bilingual_defaults.gender_confidence, help="Min confidence to colour a cue by gender")
    parser.add_argument(
        "--context-size",
        type=int,
        default=None,
        help="Prior dialogue turns supplied to the translator as context (galtransl: a "
        "历史翻译 block of prior translations; sakura: source/translation chat pairs; "
        "default 6). 0 translates each line standalone. Sugoi does not support this option.",
    )
    parser.add_argument(
        "--translate-batch-size",
        type=int,
        default=None,
        help="Translate up to N consecutive cues as one turn (default: GalTransl 8, Sugoi 10). "
        "Sakura ignores this setting. Whole sentences split across cues can then "
        "resolve correctly (e.g. omitted subjects/person). "
        "Line-count mismatches are retried as smaller strict batches; any remaining "
        "unsafe slots fall back per-line. 0 or 1 disables batching.",
    )
    parser.add_argument("--lead-out-seconds", type=float, default=0.5)
    parser.add_argument("--min-display-seconds", type=float, default=1.5)
    parser.add_argument(
        "--display-wrap-max-chars", type=int, default=None,
        help="Wrap long final cues for display (default: 20 for Chinese, 60 for English; 0 disables)",
    )
    parser.add_argument("--translate-seed", type=int, help="Override the translator sampling seed")
    parser.add_argument("--translate-flash-attn", action="store_true", help="Enable llama.cpp flash attention")
    parser.add_argument(
        "--vram-profile", type=int, choices=tuple(VRAM_PROFILES),
        help="Set ASR batches and translation offload by GPU capacity in GiB (4 also sets FP16 alignment)",
    )
    parser.add_argument(
        "--glossary",
        type=Path,
        default=None,
        help="Optional custom glossary file (src->dst #note or JSON) merged over built-in terms for GalTransl/Sakura",
    )
    parser.add_argument(
        "--no-glossary",
        action="store_true",
        help="Disable built-in Chinese translation glossary (still loads --glossary if given)",
    )
    parser.add_argument(
        "--opencc-config",
        choices=OPENCC_CONFIGS,
        default=DEFAULT_OPENCC_CONFIG,
        help="OpenCC conversion profile for zh-Hant: s2t (default), s2tw, s2twp (Taiwan phrases), or s2hk",
    )
    parser.add_argument("--language", default="ja")
    parser.add_argument(
        "--target-language",
        choices=tuple(item.value for item in TargetLanguage),
        default=TargetLanguage.SIMPLIFIED_CHINESE.value,
        help="Subtitle output language: zh-Hans, zh-Hant, or experimental en (default zh-Hans)",
    )
    parser.add_argument(
        "--translator",
        choices=("sakura", "galtransl", "sugoi"),
        default="galtransl",
        help="Translation backend (default galtransl). 'galtransl' uses "
        "Sakura-GalTransl-7B-v3.7 (visual-novel dialogue, smaller/faster, more "
        "colloquial); 'sakura' uses Sakura-14B-Qwen2.5-v1.0 (light-novel style); "
        "'sugoi' provides experimental Japanese-to-English translation with Sugoi 14B Ultra.",
    )
    parser.add_argument(
        "--asr",
        choices=("qwen", "anime"),
        default="anime",
        help="Transcription backend (default anime). 'anime' uses litagin/anime-whisper "
        "text + WhisperSeg framing + semantic scenes + forced alignment with VAD fallback; 'qwen' uses "
        "Qwen3-ASR with WhisperSeg framing, aligner fallback recovery, and WJ-style "
        "generation knobs. anime shares the qwen sub-script implementation but uses "
        "its own --anime-* tuning surface. Downstream stages are shared.",
    )
    parser.add_argument("--qwen-batch-size", type=int, default=24)
    parser.add_argument("--qwen-device", default="cuda:0")
    parser.add_argument("--qwen-dtype", choices=("bfloat16", "float16", "float32"), default="bfloat16")
    parser.add_argument("--qwen-max-new-tokens", type=int, default=4096)
    parser.add_argument("--qwen-repetition-penalty", type=float, default=1.1)
    parser.add_argument("--qwen-max-tokens-per-second", type=float, default=20.0)
    parser.add_argument("--qwen-min-tokens-floor", type=int, default=256)
    parser.add_argument("--qwen-chunk-seconds", type=float, default=30.0)
    parser.add_argument("--qwen-chunk-overlap-seconds", type=float, default=3.0)
    parser.add_argument("--qwen-phrase-max-chars", type=int, default=None)
    parser.add_argument("--qwen-phrase-max-duration", type=float, default=8.0)
    parser.add_argument("--qwen-phrase-max-internal-gap", type=float, default=None)
    parser.add_argument("--qwen-phrase-max-char-seconds", type=float, default=0.5)
    parser.add_argument("--qwen-min-duration", type=float, default=0.8)
    parser.add_argument("--qwen-context", default="",
                        help="Extra Qwen ASR hotwords/context appended to the built-in list "
                             "(e.g. per-title character names) to fix homophone/name errors.")
    parser.add_argument("--qwen-no-default-context", action="store_true",
                        help="Disable Qwen's built-in ASR hotword/context prompt.")
    parser.add_argument("--qwen-vad-chunks", dest="qwen_vad_chunks",
                        action=argparse.BooleanOptionalAction, default=True,
                        help="Cut Qwen clips on silence (VAD) so each clip's first token "
                             "sits where speech starts, reducing leading-anchor drift "
                             "(Qwen comparison line; default on for --asr qwen, use "
                             "--no-qwen-vad-chunks for fixed tiling).")
    parser.add_argument("--qwen-vad-threshold", type=float, default=0.1)
    parser.add_argument("--qwen-vad-window-seconds", type=float, default=8.0)
    parser.add_argument("--qwen-vad-window-overlap-seconds", type=float, default=4.0)
    parser.add_argument("--qwen-vad-min-silence-ms", type=int, default=500)
    parser.add_argument("--qwen-vad-speech-pad-ms", type=int, default=200)
    parser.add_argument("--qwen-vad-max-cluster-gap", type=float, default=2.0)
    parser.add_argument("--qwen-vad-pad-seconds", type=float, default=0.2)
    parser.add_argument("--qwen-vad-min-clip-seconds", type=float, default=0.3)
    parser.add_argument("--qwen-vad-pre-context-seconds", type=float, default=0.0)
    parser.add_argument("--qwen-vad-post-context-seconds", type=float, default=0.5)
    parser.add_argument("--qwen-vad-max-leading-silence", type=float, default=0.5)
    parser.add_argument("--qwen-vad-context-merge-gap", type=float, default=0.0)
    parser.add_argument("--qwen-vad-target-context-seconds", type=float, default=24.0)
    parser.add_argument("--qwen-vad-backend", choices=("whisperseg",), default=None)
    parser.add_argument("--qwen-whisperseg-model", default=None)
    parser.add_argument("--qwen-whisperseg-max-speech", type=float, default=None)
    parser.add_argument("--qwen-whisperseg-hard-max-speech", type=float, default=None)
    parser.add_argument("--qwen-whisperseg-soft-split-lookback", type=float, default=None)
    parser.add_argument("--qwen-whisperseg-max-group", type=float, default=None)
    parser.add_argument("--qwen-whisperseg-chunk-threshold", type=float, default=None)
    parser.add_argument("--qwen-whisperseg-threshold", type=float, default=None)
    parser.add_argument("--qwen-whisperseg-min-frame-seconds", type=float, default=None)
    parser.add_argument(
        "--qwen-whisperseg-context-mode",
        choices=("none", "merge"),
        default=None,
        help="Qwen WhisperSeg context experiment: none, or merge adjacent frames into one exact-boundary recognition job.",
    )
    parser.add_argument("--qwen-whisperseg-context-merge-gap", type=float, default=None,
                        help="Max gap between frames to merge when --qwen-whisperseg-context-mode merge.")
    parser.add_argument("--qwen-whisperseg-context-target-seconds", type=float, default=None,
                        help="Soft target recognition span when --qwen-whisperseg-context-mode merge.")
    parser.add_argument("--qwen-whisperseg-context-after-target-gap", type=float, default=None,
                        help="Tighter merge-gap tolerance once a merged group passes the soft target, to break at a pause instead of a mid-speech hard cut.")
    parser.add_argument("--qwen-whisperseg-context-hard-max-seconds", type=float, default=None,
                        help="Hard max recognition span when --qwen-whisperseg-context-mode merge.")
    parser.add_argument("--qwen-isolated-interjection-silence", type=float, default=3.0)
    parser.add_argument("--qwen-isolated-interjection-run", type=int, default=3)
    parser.add_argument("--qwen-isolated-interjection-run-gap", type=float, default=5.0)
    parser.add_argument("--qwen-interjection-reply-anchor-lag", type=float, default=3.0)
    parser.add_argument(
        "--qwen-timestamp-mode",
        choices=("aligner_fallback", "aligner_only", "vad_only"),
        default=None,
        help="Qwen timing mode; also accepted as a deprecated anime alias when --asr anime and --anime-timestamp-mode is unset.",
    )
    parser.add_argument(
        "--qwen-scene-backend",
        choices=("none", "semantic"),
        default=None,
        help="Qwen scene pre-segmentation; also accepted as a deprecated anime alias when --asr anime and --anime-scene-backend is unset.",
    )
    parser.add_argument("--qwen-scene-min-seconds", type=float, default=None)
    parser.add_argument("--qwen-scene-max-seconds", type=float, default=None)
    parser.add_argument("--qwen-scene-clustering-threshold", type=float, default=None)
    parser.add_argument("--qwen-collapse-filler-repetition", dest="qwen_collapse_filler_repetition",
                        action=argparse.BooleanOptionalAction, default=True,
                        help="Collapse repeated filler runs inside one Qwen cue (default on).")
    parser.add_argument("--qwen-near-dup-max-gap", type=float, default=0.25)
    parser.add_argument("--qwen-near-dup-similarity", type=float, default=0.90)
    parser.add_argument("--qwen-near-dup-squeeze-seconds", type=float, default=0.5)
    parser.add_argument("--qwen-main-min-chars", type=int, default=1)
    parser.add_argument("--qwen-main-max-compression-ratio", type=float, default=25.0)
    parser.add_argument("--qwen-main-duplicate-window-seconds", type=float, default=8.0)
    parser.add_argument("--qwen-hallucination-min-repeats", type=int, default=3)
    parser.add_argument("--qwen-hallucination-repeat-no-speech-prob", type=float, default=0.75)
    parser.add_argument("--qwen-hallucination-repeat-avg-logprob", type=float, default=-1.0)
    parser.add_argument("--qwen-hallucination-high-risk-max-repeats", type=int, default=2)
    parser.add_argument(
        "--qwen-filter-hallucinations",
        action="store_true",
        help="Apply the Whisper-style hallucination/near-duplicate filters to Qwen output (off by default).",
    )
    additional_qwen_fields = {"collapse_recovery", "collapse_repeats", "collapse_repeats_keep",
                              "collapse_repeats_threshold", "scene_asr_pad_seconds", "stepdown",
                              "stepdown_fallback_group"}
    add_prefixed_dataclass_arguments(
        parser, QwenAsrConfig, "qwen_", default_none=True,
        skip={field.name for field in fields(QwenAsrConfig)} - additional_qwen_fields,
    )
    anime_group = parser.add_argument_group("Anime ASR")
    add_prefixed_dataclass_arguments(
        anime_group,
        AnimeAsrConfig,
        "anime_",
        skip=ANIME_PREFIX_SKIP,
        default_none=True,
    )
    parser.add_argument("--min-cue-seconds", type=float, default=0.3)
    parser.add_argument(
        "--no-copy-to-video-dir",
        action="store_true",
        help="Do not copy the final subtitle file (SRT, or ASS with --bilingual) next to the input video",
    )
    # Apply --config before parse_args so the file sets defaults for every option while
    # explicit command-line flags still win (precedence: code default < file < CLI).
    config_path = _early_config_path(sys.argv[1:])
    if config_path is not None:
        if not config_path.exists():
            raise SystemExit(f"Missing --config file: {config_path}")
        apply_config_file(parser, config_path)
    args = parser.parse_args()
    if (args.input is None) == (args.queue_manifest is None):
        parser.error("provide an input video/directory or a queue manifest")
    if args.queue_manifest is not None and args.output is not None:
        parser.error("--output is only for a single video")
    if args.queue_manifest is None and args.reuse_asr_models:
        parser.error("--reuse-asr-models requires a queue manifest")
    if args.queue_manifest is None and args.reuse_translation_model:
        parser.error("--reuse-translation-model requires a queue manifest")
    if args.queue_manifest is None and args.extract_workers != 1:
        parser.error("--extract-workers requires a queue manifest")
    if args.queue_manifest is not None and os.name == "nt" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if args.bilingual_font is None:
        args.bilingual_font = (
            "Arial" if args.target_language == TargetLanguage.ENGLISH.value else bilingual_defaults.font
        )
    validate_runtime_args(args)

    if args.print_config:
        # input/output are per-run IO arguments, not reusable configuration; a config
        # file cannot set the input positional anyway, so emitting them would mislead.
        runtime_keys = {"config", "print_config", "input", "output", "event_log", "cancel_file", "queue_manifest", "extract_workers", "reuse_asr_models", "reuse_translation_model", "queue_parent_pid"}
        values = {k: v for k, v in vars(args).items() if k not in runtime_keys}
        sys.stdout.write(format_config_toml(values))
        return

    if args.keep_audio:
        print("Warning: --keep-audio is deprecated and has no effect (audio is kept by default).", flush=True)
    if not args.japanese_only and args.display_wrap_max_chars is not None and args.display_wrap_max_chars < 0:
        raise SystemExit("--display-wrap-max-chars must be >= 0")
    effective_cleanup_policy(args)
    if shutil.which("ffmpeg") is None:
        raise SystemExit("Missing ffmpeg on PATH; install it (e.g. sudo apt install ffmpeg).")

    asr_cfg = asr_config_for_command(args)
    if asr_cfg.vad_chunks:
        require_file(Path(asr_cfg.whisperseg_model).expanduser(), "WhisperSeg ONNX model")
    if args.asr == "anime":
        anime_cfg = asr_cfg
        require_file(Path(anime_cfg.text_model).expanduser(), "anime-whisper model")
        if anime_cfg.timestamp_mode != "vad_only":
            require_file(QWEN_ALIGNER_MODEL, "Qwen3 forced aligner")
        require_file(QWEN_TRANSCRIBE_SCRIPT, "transcription script")
    elif args.asr == "qwen":
        require_file(QWEN_ASR_MODEL, "Qwen3-ASR model")
        if asr_cfg.timestamp_mode != "vad_only":
            require_file(QWEN_ALIGNER_MODEL, "Qwen3 forced aligner")
        require_file(QWEN_TRANSCRIBE_SCRIPT, "Qwen transcription script")
    target = job_output_language(args)
    if not args.japanese_only:
        translator_script, translator_model = translate_backend(args)
        require_file(translator_model, f"{args.translator} model")
        require_file(translator_script, f"{args.translator} translation script")
        if target == TargetLanguage.TRADITIONAL_CHINESE.value:
            require_file(OPENCC_SCRIPT, "OpenCC subtitle converter")
            require_python_module("opencc", "OpenCC")
        if args.glossary is not None:
            glossary_path = args.glossary.expanduser().resolve()
            require_file(glossary_path, "glossary file")
            try:
                load_glossary_file(glossary_path)
            except (OSError, ValueError) as exc:
                raise SystemExit(f"Invalid glossary file {glossary_path}: {exc}") from exc
            args.glossary = glossary_path
        if args.bilingual:
            require_file(BILINGUAL_SCRIPT, "bilingual ASS script")
    if args.quality_report and not args.skip_quality_report:
        require_file(QUALITY_REPORT_SCRIPT, "quality report script")

    staged = args.queue_manifest is not None
    verified_outputs = uses_verified_outputs(args)
    if staged:
        input_path = args.queue_manifest.resolve()
        run_id, task_ids, videos = read_queue_manifest(input_path)
    else:
        input_path = args.input.resolve()
        videos = discover_videos(input_path, args.recursive)
        if not videos:
            raise SystemExit(f"No supported videos found in: {input_path}")
        if input_path.is_dir() and args.output:
            raise SystemExit("Use --output-dir for directory input; --output is only for a single video.")
        videos.sort(key=lambda item: item.stat().st_size)

    jobs: list[VideoJob] = []
    for index, video in enumerate(videos, start=1):
        layout_root = video if staged else input_path
        output = args.output.resolve() if args.output else output_path_for(
            video, layout_root, args.output_dir, args.recursive, target
        )
        job_dir = work_dir_for(video, layout_root, args.work_dir, args.recursive)
        jobs.append(VideoJob(index, video, output, job_dir, job_dir / f"{video.stem}.wav"))

    validate_job_paths(jobs, args, explicit_output=args.output is not None)

    total = len(jobs)
    cancel_token = CancellationToken(args.cancel_file)

    reservations = [path for job in jobs for label, path in job_artifact_paths(job, args).items()
                    if label != "input video"]
    reservations.extend(path for path in (args.event_log, args.cancel_file, args.queue_manifest) if path is not None)
    # Hold reservations through extraction, child stages, copying and cleanup.
    # Writer locks use a separate namespace so stage subprocesses can write while
    # their parent owns the complete pipeline reservation.
    with queue_process_guard(args.queue_parent_pid if staged else None, cancel_token), path_locks(reservations), (
        QueueEvents(args.event_log, run_id, task_ids) if staged else EventWriter(args.event_log)
    ) as events, ExitStack() as queue_resources:
        events.emit(
            "batch_started",
            job_total=total,
            input=input_path,
            asr=args.asr,
            translator=None if args.japanese_only else args.translator,
            target_language=target,
        )

        translate_config = args
        if staged and not args.japanese_only and args.glossary is not None and args.translator != "sugoi":
            args.work_dir.mkdir(parents=True, exist_ok=True)
            snapshot, identity = queue_resources.enter_context(
                snapshot_glossary_file(args.glossary, args.work_dir)
            )
            translate_config = argparse.Namespace(**vars(args))
            translate_config.queue_glossary_snapshot = snapshot
            translate_config.queue_glossary_identity = identity

        disk_reservations = 0
        disk_lock = threading.Lock()

        @contextmanager
        def reserve_audio_space(job: VideoJob):
            nonlocal disk_reservations
            job.job_dir.mkdir(parents=True, exist_ok=True)
            expected = 0
            probe = shutil.which("ffprobe")
            if probe:
                try:
                    result = subprocess.run(
                        [probe, "-v", "error", "-show_entries", "format=duration",
                         "-of", "default=noprint_wrappers=1:nokey=1", str(job.video)],
                        capture_output=True, timeout=5, check=True,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                    seconds = float(result.stdout)
                    expected = max(0, int(seconds * 32000))
                except (subprocess.SubprocessError, OSError, ValueError, OverflowError):
                    pass
            with disk_lock:
                free = shutil.disk_usage(job.job_dir).free
                if free < disk_reservations + expected + 16 * 1024 * 1024:
                    raise OSError(errno.ENOSPC, f"Not enough work disk space for extracted audio: {job.job_dir}")
                disk_reservations += expected
            try:
                yield
            finally:
                with disk_lock:
                    disk_reservations -= expected

        def extract(job: VideoJob) -> None:
            job_fields = {"video": job.video, "job_index": job.index, "job_total": total}
            stage_fields = _stage_fields(job.video, job.index, total, "extract")
            events.emit("job_started", log_path=job.job_dir / "pipeline.log", **job_fields)
            events.emit("stage_started", **stage_fields)
            log = JobLog(job.job_dir / "pipeline.log")
            try:
                if verified_outputs:
                    stale = cleanup_checkpoint(job, target)
                    if stale.exists():
                        retry_busy(stale.unlink, target=stale)
                if staged:
                    log.print(f"Queue: {job.video.name}, ASR={args.asr}, batch={asr_cfg.batch_size}, "
                              f"text_batch={getattr(asr_cfg, 'text_batch_size', 0) or asr_cfg.batch_size}, "
                              f"translator={None if args.japanese_only else args.translator}, "
                              f"VRAM profile={args.vram_profile}")
                initial_source = file_stat_identity(job.video) if verified_outputs else None
                manifest = audio_manifest_path(job.audio)
                resume_audio = (
                    args.resume
                    and audio_provenance_matches(manifest, job.video, job.audio)
                )
                if (args.resume or verified_outputs) and not resume_audio:
                    manifest.unlink(missing_ok=True)
                with ExitStack() as extraction_resources:
                    if staged and not resume_audio:
                        extraction_resources.enter_context(reserve_audio_space(job))
                    extracted = extract_audio(
                        job.video,
                        job.audio,
                        reuse_existing=(
                            resume_audio
                            or (not staged and args.reuse_existing_audio and not args.resume)
                        ),
                        log=log,
                        cancel_token=cancel_token,
                        expected_source=initial_source,
                    )
                if extracted:
                    if initial_source is None:
                        write_audio_provenance(manifest, job.video, job.audio)
                    else:
                        atomic_write_json(manifest, {
                            "schema": MANIFEST_SCHEMA,
                            "stage": "audio",
                            "input": initial_source,
                            "settings": FFMPEG_AUDIO_SETTINGS,
                            "output": hashed_output_identity(job.audio),
                        })
            except PipelineCancelled:
                events.emit("stage_cancelled", **stage_fields)
                events.emit("job_cancelled", **job_fields)
                log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} CANCELLED extracting {job.video.name} ===")
                raise
            except BaseException as exc:
                events.emit("stage_failed", **_failure_fields(exc), **stage_fields)
                _log_failure(job, "extract", exc)
                events.emit("job_failed", **_failure_fields(exc), **job_fields)
                log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} FAILED extracting {job.video.name}: {exc!r} ===")
                raise
            else:
                event = "stage_completed" if extracted else "stage_skipped"
                reason = None if extracted else "resume"
                events.emit(event, reason=reason, **stage_fields)
            finally:
                log.close()

        asr_session = StagedAsr(cancel_token) if args.reuse_asr_models else None
        if asr_session is not None and args.asr == "qwen" and asr_cfg.stepdown:
            print("Qwen step-down enabled: using per-video recognition.", flush=True)
            asr_session = None
        stage_files: dict[int, dict[Path, dict | None]] = {}
        resumed_asr: set[int] = set()
        asr_models_by_job: dict[int, dict[str, object]] = {}
        shared_asr_models: dict[str, object] = {}

        def prepare_asr(job: VideoJob) -> None:
            ja_srt = job.job_dir / f"{job.video.stem}.ja.srt"
            meta = ja_srt.with_suffix(".srt.meta.json")
            manifest = asr_manifest_path(ja_srt)
            log = JobLog(job.job_dir / "pipeline.log")
            fields = {"video": job.video, "job_index": job.index, "job_total": total}
            try:
                if args.resume and asr_provenance_matches(manifest, args, job.audio, ja_srt, meta):
                    stage_files[job.index] = {ja_srt: hashed_output_identity(ja_srt)}
                    stored_asr = read_json_object(manifest) or {}
                    if isinstance(stored_asr.get("models"), dict):
                        asr_models_by_job[job.index] = stored_asr["models"]
                    resumed_asr.add(job.index)
                    return
                manifest.unlink(missing_ok=True)
                events.emit("stage_started", status_key="speech_segments",
                            **_stage_fields(job.video, job.index, total, "asr"))
                models = asr_models_identity(args)
                if asr_session.vad is None:
                    shared_asr_models["whisperseg"] = models["whisperseg"]
                elif "whisperseg" in shared_asr_models:
                    models["whisperseg"] = shared_asr_models["whisperseg"]
                asr_models_by_job[job.index] = models
                identity = {"checkpoint_schema": 1, "asr": asr_provenance(args, job.audio, models=models)}
                asr_session.prepare(
                    job.index, build_qwen_command(args, job.audio, ja_srt, meta)[2:],
                    log.print, identity=identity, resume=args.resume,
                    before_load=lambda phase: check_profile_memory(args, phase, cancel_token, log),
                )
            except PipelineCancelled:
                events.emit("stage_cancelled", **_stage_fields(job.video, job.index, total, "asr"))
                events.emit("job_cancelled", **fields)
                raise
            except Exception as exc:
                events.emit("stage_failed", **_failure_fields(exc), **_stage_fields(job.video, job.index, total, "asr"))
                _log_failure(job, "WhisperSeg", exc)
                events.emit("job_failed", **_failure_fields(exc), **fields)
                raise
            finally:
                log.close()

        def generate_asr_text(job: VideoJob) -> None:
            if job.index in resumed_asr:
                return
            fields = {"video": job.video, "job_index": job.index, "job_total": total}
            log = JobLog(job.job_dir / "pipeline.log")
            try:
                events.emit("stage_progress", progress=0.25, status_key="anime_loading",
                            **_stage_fields(job.video, job.index, total, "asr"))
                if asr_session.text_model is None:
                    shared_asr_models["text"] = asr_models_identity(args)["text"]
                if job.index in asr_models_by_job and "text" in shared_asr_models:
                    asr_models_by_job[job.index]["text"] = shared_asr_models["text"]
                    prepared = asr_session.prepared.get(job.index)
                    if prepared is not None and isinstance(prepared.identity.get("asr"), dict):
                        prepared.identity["asr"]["models"]["text"] = shared_asr_models["text"]
                asr_session.generate_anime(
                    job.index, log.print, before_load=lambda phase: check_profile_memory(args, phase, cancel_token, log),
                )
            except PipelineCancelled:
                events.emit("stage_cancelled", **_stage_fields(job.video, job.index, total, "asr"))
                events.emit("job_cancelled", **fields)
                raise
            except Exception as exc:
                events.emit("stage_failed", **_failure_fields(exc), **_stage_fields(job.video, job.index, total, "asr"))
                _log_failure(job, "Anime text generation", exc)
                events.emit("job_failed", **_failure_fields(exc), **fields)
                raise
            finally:
                log.close()

        def transcribe(job: VideoJob) -> None:
            log = JobLog(job.job_dir / "pipeline.log")
            try:
                ja_srt = job.job_dir / f"{job.video.stem}.ja.srt"
                if asr_session is None:
                    process_asr_stage(args, job.video, job.audio, ja_srt, log, events,
                                      cancel_token, job.index, total)
                    stored_asr = read_json_object(asr_manifest_path(ja_srt)) or {}
                    if isinstance(stored_asr.get("models"), dict):
                        asr_models_by_job[job.index] = stored_asr["models"]
                    elif args.japanese_only:
                        raise RuntimeError(f"Missing ASR model identity: {ja_srt}")
                else:
                    fields = _stage_fields(job.video, job.index, total, "asr")
                    if job.index in resumed_asr:
                        log.print(f"Resume: skipping transcription, reusing {ja_srt}")
                        verify_stage_files(stage_files[job.index])
                        events.emit("stage_skipped", reason="resume", **fields)
                        return
                    events.emit("stage_progress", progress=0.70,
                                status_key="asr_finalising" if args.asr == "anime" else "qwen_running",
                                **fields)
                    if asr_session.model is None:
                        current_models = asr_models_identity(args)
                        if args.asr != "anime":
                            shared_asr_models["text"] = current_models["text"]
                        shared_asr_models["forced_aligner"] = current_models["forced_aligner"]
                    used_models = asr_models_by_job.get(job.index)
                    if used_models is not None:
                        if args.asr != "anime" and "text" in shared_asr_models:
                            used_models["text"] = shared_asr_models["text"]
                        if "forced_aligner" in shared_asr_models:
                            used_models["forced_aligner"] = shared_asr_models["forced_aligner"]
                    asr_session.recognise(
                        job.index, log.print, before_load=lambda phase: check_profile_memory(args, phase, cancel_token, log),
                    )
                    meta = ja_srt.with_suffix(".srt.meta.json")
                    if used_models is None:
                        write_asr_provenance(asr_manifest_path(ja_srt), args, job.audio, ja_srt, meta)
                    else:
                        write_asr_provenance(asr_manifest_path(ja_srt), args, job.audio, ja_srt, meta, used_models)
                    events.emit("stage_completed", **fields)
                stage_files[job.index] = {ja_srt: hashed_output_identity(ja_srt)}
            except PipelineCancelled:
                if asr_session is not None:
                    events.emit("stage_cancelled", **_stage_fields(job.video, job.index, total, "asr"))
                events.emit("job_cancelled", video=job.video, job_index=job.index, job_total=total)
                raise
            except Exception as exc:
                if asr_session is not None:
                    events.emit("stage_failed", **_failure_fields(exc), **_stage_fields(job.video, job.index, total, "asr"))
                _log_failure(job, "ASR / alignment", exc)
                events.emit("job_failed", video=job.video, job_index=job.index,
                            job_total=total, **_failure_fields(exc))
                raise
            finally:
                log.close()

        translation_session = (
            StagedTranslation(args.translator) if args.reuse_translation_model and not args.japanese_only else None
        )
        terms_reports: dict[int, Path | None] = {}
        translation_models: dict[int, dict | None] = {}

        def current_translation_model() -> dict | None:
            path = translate_backend(translate_config)[1]
            return model_identity(path) if path.exists() else None

        def translate_staged(job: VideoJob, log: JobLog) -> None:
            verify_staged_source(job.video, job.audio)
            verify_stage_files(stage_files[job.index])
            translation_models[job.index] = current_translation_model()
            terms_reports[job.index] = process_translation_stage(
                translate_config, job.video, job.output, job.job_dir, job.job_dir / f"{job.video.stem}.ja.srt",
                log, events, cancel_token, job.index, total, translation_session,
            )
            files = stage_files[job.index]
            files[job.output] = hashed_output_identity(job.output)
            review = translation_review_path(job.output)
            files[review] = hashed_output_identity(review) if review.is_file() else None
            if terms := terms_reports[job.index]:
                files[terms] = hashed_output_identity(terms)

        def translate(job: VideoJob) -> None:
            log = JobLog(job.job_dir / "pipeline.log")
            try:
                translate_staged(job, log)
            except PipelineCancelled:
                events.emit("job_cancelled", video=job.video, job_index=job.index, job_total=total)
                raise
            except Exception as exc:
                _log_failure(job, "translation", exc)
                events.emit("job_failed", video=job.video, job_index=job.index,
                            job_total=total, **_failure_fields(exc))
                raise
            finally:
                log.close()

        def process(job: VideoJob) -> None:
            # Serial Japanese-only runs use the same validated ASR snapshot
            # as staged queues, before final_only removes the manifest.
            if verified_outputs and not staged:
                transcribe(job)
            job_fields = {"video": job.video, "job_index": job.index, "job_total": total}
            print(f"\n[{job.index}/{total}]", flush=True)
            try:
                if staged and not args.japanese_only and translation_session is None:
                    log = JobLog(job.job_dir / "pipeline.log")
                    try:
                        translate_staged(job, log)
                    finally:
                        log.close()
                recorded_key = (
                    finished_job_key(translate_config, job, asr_models=asr_models_by_job.get(job.index))
                    if verified_outputs else None
                )
                if not verified_outputs:
                    terms_report = process_video(
                        translate_config,
                        job.video,
                        job.output,
                        job.job_dir,
                        job.audio,
                        events=events,
                        cancel_token=cancel_token,
                        job_index=job.index,
                        job_total=total,
                    )
                else:
                    terms_report = terms_reports.get(job.index)
                    checkpoint = cleanup_checkpoint(job, target)

                    def record_pending(receipts: dict) -> None:
                        outputs = subtitle_output_paths(job.output, args)
                        if terms_report is not None:
                            outputs["terms"] = terms_report
                        if not args.japanese_only:
                            if recorded_key["models"][0] != current_translation_model():
                                raise TranslationSessionError("Translation model changed before cleanup")
                            receipts["review"] = stage_files[job.index][translation_review_path(job.output)]
                            if terms_report is not None:
                                receipts["terms"] = stage_files[job.index][terms_report]
                        atomic_write_json(checkpoint, {
                            "key": recorded_key, "receipts": receipts, "review_count": 0,
                            "outputs": {name: str(path) for name, path in outputs.items()},
                            "remaining": cleanup_snapshot(job, target, effective_cleanup_policy(args)),
                        })

                    log = JobLog(job.job_dir / "pipeline.log")
                    try:
                        if args.japanese_only:
                            events.emit("stage_skipped", reason="disabled",
                                        **_stage_fields(job.video, job.index, total, "translate"))
                        elif recorded_key["models"][0] != translation_models[job.index]:
                            raise TranslationSessionError("Translation model changed before final output")
                        verified_receipts = process_output_stages(
                            args, job.video, job.output, job.job_dir, job.audio,
                            job.job_dir / f"{job.video.stem}.ja.srt", log,
                            events, cancel_token, job.index, total, True, stage_files[job.index], record_pending,
                        )
                    finally:
                        log.close()
                outputs = subtitle_output_paths(job.output, args)
                review_count = 0 if args.japanese_only else require_translation_review(job.output)["review_count"]
                if review_count:
                    outputs["review"] = translation_review_path(job.output)
                if terms_report is not None:
                    outputs["terms"] = terms_report
                if recorded_key is not None:
                    with JobLog(job.job_dir / "pipeline.log") as log, output_operation(
                        log, events, job_fields, "save_results", cancel_token, outputs=outputs,
                    ):
                        if not args.japanese_only and recorded_key["models"][0] != current_translation_model():
                            raise TranslationSessionError("Translation model changed before recording results")
                        receipts = {name: hashed_output_identity(path) for name, path in outputs.items()}
                        if staged and not args.japanese_only:
                            receipts["review"] = hashed_output_identity(translation_review_path(job.output))
                        if staged and not args.japanese_only and receipts["srt"] != stage_files[job.index][job.output]:
                            raise RuntimeError(f"Translation changed before recording results: {job.output}")
                        quality_path = quality_report_path(job.job_dir, job.video.stem, target)
                        if args.quality_report and not args.skip_quality_report:
                            receipts["quality"] = hashed_output_identity(quality_path)
                        for name, (_, copied) in subtitle_copy_paths(job.video, outputs, args).items():
                            receipts[name] = hashed_output_identity(copied)
                        if any(receipts[name] != item for name, item in verified_receipts.items()):
                            raise RuntimeError("Verified output changed before recording results")
                        if recorded_key["source"] != file_stat_identity(job.video):
                            raise RuntimeError(f"Source video changed before recording results: {job.video}")
                        cancel_token.raise_if_cancelled()
                        atomic_write_json(finished_job_path(job, target), {
                            "key": recorded_key, "receipts": receipts,
                            "outputs": {name: str(path) for name, path in outputs.items()},
                            "review_count": review_count,
                        })
                        if checkpoint.exists():
                            retry_busy(checkpoint.unlink, target=checkpoint)
                cues = srt_cue_count(job.output) if args.japanese_only else None
                events.emit("job_completed", outputs=outputs, review_count=review_count,
                            no_japanese_cues=cues == 0 if cues is not None else None, **job_fields)
            except PipelineCancelled:
                events.emit("job_cancelled", **job_fields)
                raise
            except Exception as exc:
                _log_failure(job, "output", exc)
                events.emit("job_failed", **_failure_fields(exc), **job_fields)
                raise

        def can_continue(exc: Exception) -> bool:
            if not staged:
                return args.continue_on_error
            return (
                not isinstance(exc, (AsrSessionError, TranslationSessionError, UnsupportedGpuError))
                and not is_gpu_memory_error(exc)
                and (not isinstance(exc, OSError) or (exc.errno not in (errno.ENOSPC, errno.EROFS)
                     and getattr(exc, "winerror", None) not in (39, 112)))
            )

        recovery_failures = []
        pending_jobs = []
        for job in jobs:
            if cancel_token.is_cancelled():
                events.emit("batch_cancelled", job_total=total)
                raise SystemExit(130)
            matched = pending = False
            if verified_outputs and args.resume:
                try:
                    checkpoint = cleanup_checkpoint(job, target)
                    pending = checkpoint.is_file()
                    record = read_json_object(checkpoint if pending else finished_job_path(job, target))
                    if record and args.japanese_only:
                        # v0.1.5 included the inactive translator in Japanese-only keys.
                        record["key"]["settings"].pop("translator", None)
                    if record and record.get("key") == finished_job_key(translate_config, job):
                        receipts = record["receipts"]
                        outputs = record["outputs"]
                        count = record["review_count"]
                        subtitles = subtitle_output_paths(job.output, args)
                        expected = {name: str(path) for name, path in subtitles.items()}
                        if "terms" in outputs:
                            terms_base = (job.job_dir / f"{job.video.stem}.zh-s.srt"
                                          if args.target_language == "zh-Hant" else job.output)
                            expected["terms"] = str(terms_base.with_suffix(".terms.txt"))
                        required = dict(expected)
                        if not args.japanese_only:
                            required["review"] = str(translation_review_path(job.output))
                        if args.quality_report and not args.skip_quality_report:
                            required["quality"] = str(quality_report_path(job.job_dir, job.video.stem, target))
                        for name, (_, copied) in subtitle_copy_paths(job.video, subtitles, args).items():
                            required[name] = str(copied)
                        matched = (
                            type(count) is int and count == 0 and outputs == expected
                            and receipts.keys() == required.keys()
                            and all(
                                Path(receipts[name]["path"]) == Path(path)
                                and output_identity_matches(Path(path), receipts[name])
                                for name, path in required.items()
                            )
                        )
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    matched = False
            if matched and pending:
                recovery_fields = {"video": job.video, "job_index": job.index, "job_total": total}
                events.emit("job_started", log_path=job.job_dir / "pipeline.log", **recovery_fields)
                try:
                    with JobLog(job.job_dir / "pipeline.log") as log:
                        policy = effective_cleanup_policy(args)
                        saved = record.get("remaining")
                        with output_operation(log, events, recovery_fields, "cleanup", cancel_token, outputs=outputs):
                            current = cleanup_snapshot(job, target, policy)
                            if not isinstance(saved, dict) or any(saved.get(k) != v for k, v in current.items()):
                                raise RuntimeError("Intermediates changed since cleanup was interrupted. Check the work folder.")
                            for name in current:
                                cancel_token.raise_if_cancelled()
                                path = job.job_dir / name
                                retry_busy(path.unlink, target=path)
                        with output_operation(log, events, recovery_fields, "save_results", cancel_token, outputs=outputs):
                            verify_stage_files({Path(path): receipts[key] for key, path in required.items()})
                            if record["key"] != finished_job_key(translate_config, job):
                                raise RuntimeError("Inputs changed while completing interrupted cleanup")
                            cancel_token.raise_if_cancelled()
                            record.pop("remaining")
                            atomic_write_json(finished_job_path(job, target), record)
                            retry_busy(checkpoint.unlink, target=checkpoint)
                except PipelineCancelled:
                    events.emit("job_cancelled", **recovery_fields)
                    events.emit("batch_cancelled", job_total=total)
                    raise SystemExit(130) from None
                except Exception as exc:
                    _log_failure(job, "cleanup", exc)
                    events.emit("job_failed", **recovery_fields, **_failure_fields(exc))
                    if can_continue(exc):
                        recovery_failures.append((job, exc))
                        continue
                    events.emit("batch_failed", job_total=total, **_failure_fields(exc))
                    raise
            if matched:
                events.emit("job_completed", log_path=job.job_dir / "pipeline.log", outputs=outputs, review_count=record["review_count"],
                            no_japanese_cues=srt_cue_count(job.output) == 0 if args.japanese_only else None,
                            video=job.video, job_index=job.index, job_total=total)
            else:
                pending_jobs.append(job)

        try:
            if staged:
                failures = run_staged_queue(
                    pending_jobs, extract=extract, transcribe=transcribe, finish=process,
                    extraction_workers=args.extract_workers, cancel_token=cancel_token,
                    prepare_asr=prepare_asr if asr_session is not None else None,
                    release_vad=asr_session.release_vad if asr_session is not None else None,
                    generate_asr_text=generate_asr_text if asr_session is not None and args.asr == "anime" else None,
                    release_asr_text=asr_session.release_text_model if asr_session is not None else None,
                    release_asr=asr_session.close if asr_session is not None else None,
                    translate=translate if translation_session is not None else None,
                    release_translator=translation_session.close if translation_session is not None else None,
                    can_continue=can_continue,
                )
            else:
                failures = run_pipeline(
                    pending_jobs, extract, process, args.continue_on_error, cancel_token=cancel_token,
                )
        except PipelineCancelled:
            events.emit("batch_cancelled", job_total=total)
            print("Pipeline cancelled.", flush=True)
            raise SystemExit(130)
        except BaseException as exc:
            events.emit("batch_failed", job_total=total, **_failure_fields(exc))
            raise

        failed = [(job.video, str(exc)) for job, exc in [*recovery_failures, *failures]]
        for video, error in failed:
            print(f"Failed {video}: {error}", flush=True)

        if failed:
            events.emit("batch_failed", job_total=total, failed_count=len(failed))
            print("\nFailed videos:")
            for video, error in failed:
                print(f"- {video}: {error}")
            raise SystemExit(1)

        events.emit("batch_completed", job_total=total, completed_count=total)


if __name__ == "__main__":
    main()
