from __future__ import annotations

import argparse
import codecs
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
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Iterator

from atomic_io import atomic_copy_file, atomic_write_text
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
    PIPELINE_STAGES,
    VIDEO_EXTENSIONS,
    PipelineCancelled,
)
from portable_runtime import project_root, scripts_dir
from path_locks import path_locks
from srt_utils import count_overlong_srt_lines, wrap_srt_display_file
from target_languages import (
    DEFAULT_OPENCC_CONFIG,
    OPENCC_CONFIGS,
    TargetLanguage,
    output_language_suffix,
    resolve_translation_settings,
    translator_supports_target,
)
from translation_common import load_glossary_file, translation_review_path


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

    def print(self, message: str) -> None:
        print(message, flush=True)
        self.file.write(message + "\n")
        self.file.flush()

    def write_raw(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()
        self.file.write(text)
        self.file.flush()

    def close(self) -> None:
        self.file.close()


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
    with subprocess.Popen(
        command,
        stdout=stdout,
        stderr=stderr,
        env=env,
        creationflags=creationflags,
    ) as proc:
        reader: threading.Thread | None = None
        if log is not None:
            assert proc.stdout is not None

            def stream_output() -> None:
                assert proc.stdout is not None
                pending = ""
                decoder = codecs.getincrementaldecoder("utf-8")("replace")
                while True:
                    chunk = proc.stdout.read1(8192)
                    text = decoder.decode(chunk, final=not chunk)
                    log.write_raw(text)
                    if output_line is not None:
                        pending += text.replace("\r", "\n")
                        lines = pending.split("\n")
                        pending = lines.pop()
                        for line in lines:
                            if line.strip():
                                output_line(line.strip())
                    if not chunk:
                        break
                if output_line is not None and pending.strip():
                    output_line(pending.strip())

            reader = threading.Thread(target=stream_output, daemon=True)
            reader.start()

        cancelled = False
        while proc.poll() is None:
            if cancel_token.is_cancelled():
                cancelled = True
                _terminate_process(proc)
                break
            time.sleep(0.1)

        if reader is not None:
            reader.join()
        if cancelled:
            raise PipelineCancelled("Pipeline cancellation requested")
        if proc.returncode:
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
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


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
    except OSError:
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
        return stored == translation_provenance(args, ja_srt, output_srt)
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


def asr_provenance(
    args: argparse.Namespace,
    audio: Path,
    ja_srt: Path | None = None,
    meta_output: Path | None = None,
) -> dict[str, object]:
    cfg = asr_config_for_command(args)
    payload: dict[str, object] = {
        "schema": MANIFEST_SCHEMA,
        "stage": "asr",
        "processing_schema": "asr-scene-timestamps-5",
        "backend": args.asr,
        "settings": asdict(cfg),
        "input": hashed_output_identity(audio),
        "models": {
            "text": model_identity(Path(cfg.text_model) if args.asr == "anime" else QWEN_ASR_MODEL),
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
        },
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
) -> None:
    atomic_write_json(path, asr_provenance(args, audio, ja_srt, meta_output))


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
    except OSError:
        return False


def effective_cleanup_policy(args: argparse.Namespace) -> str:
    """Resolve the new policy flag while preserving the old --delete-audio switch."""
    policy = getattr(args, "cleanup_policy", None)
    delete_audio = bool(getattr(args, "delete_audio", False))
    if policy is not None and delete_audio and policy != "delete_audio":
        raise SystemExit("--delete-audio conflicts with --cleanup-policy unless it is 'delete_audio'")
    return policy or ("delete_audio" if delete_audio else "keep_all")


def cleanup_intermediate_files(policy: str, audio: Path, ja_srt: Path, simplified: Path | None = None) -> list[Path]:
    """Delete only known pipeline intermediates and return the paths actually removed."""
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
        ))

    removed: list[Path] = []
    for path in candidates:
        if path.exists():
            path.unlink()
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


def job_artifact_paths(
    job: VideoJob,
    args: argparse.Namespace,
) -> dict[str, Path]:
    """All paths a job may read, create, replace, or copy to."""
    stem = job.video.stem
    ja_srt = job.job_dir / f"{stem}.ja.srt"
    target = getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value)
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
        "translation manifest": job.job_dir / f"{stem}.{target}.translation.json",
        "pipeline log": job.job_dir / "pipeline.log",
        "quality report": job.job_dir / f"{stem}.quality.txt",
    }
    if getattr(args, "translator", "galtransl") in {"galtransl", "sakura"}:
        paths["terminology report"] = translated_output.with_suffix(".terms.txt")
    paths["translation review"] = translation_review_path(job.output)
    if translated_output != job.output:
        paths["intermediate translation review"] = translation_review_path(translated_output)
    for label in ("audio manifest", "ASR manifest", "translation manifest"):
        path = paths[label]
        paths[f"{label} partial"] = path.with_name(path.name + ".part")
    if translated_output != job.output:
        paths["Simplified Chinese intermediate"] = translated_output
        paths["Simplified Chinese intermediate partial"] = translated_output.with_name(
            translated_output.name + ".part"
        )
    if getattr(args, "bilingual", False):
        paths["bilingual ASS"] = job.output.with_suffix(".ass")
    if not getattr(args, "no_copy_to_video_dir", False):
        source = job.output.with_suffix(".ass") if getattr(args, "bilingual", False) else job.output
        destination = job.video.parent / source.name
        if destination != source:
            paths["subtitle copied next to video"] = destination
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
    ):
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
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    partial.replace(audio)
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
                if not continue_on_error:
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
    suffix = f"{output_language_suffix(target_language)}.srt"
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
    if args.asr == "anime":
        overrides = {
            "language": _asr_language(args),
            "min_cue_seconds": getattr(args, "min_cue_seconds", 0.3),
            "text_backend": "anime",
            **_anime_compat_overrides(args),
        }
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
    target = getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value)
    translator = getattr(args, "translator", "galtransl")
    if translator not in {"sakura", "galtransl", "sugoi"}:
        raise SystemExit("--translator must be one of: galtransl, sakura, sugoi")
    if not translator_supports_target(translator, target):
        raise SystemExit(
            f"Translator '{translator}' does not support target language '{target}'."
        )
    if translator == "sugoi" and getattr(args, "context_size", None) is not None:
        raise SystemExit("--context-size is not supported by the Sugoi translator.")
    if translator == "sugoi" and getattr(args, "glossary", None) is not None:
        raise SystemExit("--glossary is not supported by the Sugoi translator.")
    opencc_config = getattr(args, "opencc_config", DEFAULT_OPENCC_CONFIG)
    if opencc_config not in OPENCC_CONFIGS:
        raise SystemExit(f"--opencc-config must be one of: {', '.join(OPENCC_CONFIGS)}")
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
    zh_srt: Path,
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
        "--target-srt",
        str(zh_srt),
        "--target-language",
        getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value),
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
        run(command, log, cancel_token, report_output)
        for post_command in post_commands:
            run(post_command, log, cancel_token)
    except PipelineCancelled:
        events.emit("stage_cancelled", **fields)
        raise
    except Exception as exc:
        events.emit("stage_failed", error=str(exc), **fields)
        raise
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
) -> Path | None:
    events = events or EventWriter()
    cancel_token = cancel_token or CancellationToken()
    cancel_token.raise_if_cancelled()
    log.print(f"\n==> Processing {video}")
    output.parent.mkdir(parents=True, exist_ok=True)
    ja_srt = job_dir / f"{video.stem}.ja.srt"
    ja_meta = ja_srt.with_suffix(ja_srt.suffix + ".meta.json")
    asr_manifest = asr_manifest_path(ja_srt)
    translate_input_srt = ja_srt
    target_language = getattr(args, "target_language", TargetLanguage.SIMPLIFIED_CHINESE.value)
    translation_manifest = job_dir / f"{video.stem}.{target_language}.translation.json"

    transcribe_command = build_qwen_command(args, audio, ja_srt, ja_meta)
    if (
        args.resume
        and asr_provenance_matches(asr_manifest, args, audio, ja_srt, ja_meta)
    ):
        log.print(f"Resume: skipping transcription, reusing {ja_srt}")
        events.emit("stage_skipped", reason="resume", **_stage_fields(video, job_index, job_total, "asr"))
    else:
        asr_manifest.unlink(missing_ok=True)
        run_stage_command(
            "asr",
            transcribe_command,
            log,
            events,
            cancel_token,
            video,
            job_index,
            job_total,
        )
        write_asr_provenance(asr_manifest, args, audio, ja_srt, ja_meta)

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
    if (
        args.resume
        and translation_is_complete(output, translate_input_srt)
        and not (read_json_object(translation_review_path(output)) or {}).get("review_count", 0)
        and translation_provenance_matches(
            translation_manifest, args, translate_input_srt, output
        )
    ):
        log.print(f"Resume: skipping translation, reusing {output}")
        events.emit("stage_skipped", reason="resume", **_stage_fields(video, job_index, job_total, "translate"))
        translation_ran = False
        if terms_path is not None:
            saved_report = (read_json_object(translation_manifest) or {}).get("terms_report")
            try:
                if saved_report and saved_report == hashed_output_identity(terms_path):
                    terms_report = terms_path
            except OSError:
                pass
    else:
        translation_manifest.unlink(missing_ok=True)
        with ExitStack() as stack:
            translate_args = args
            if getattr(args, "translator", "galtransl") != "sugoi" and getattr(args, "glossary", None) is not None:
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
            run_stage_command(
                "translate", translate_command, log, events, cancel_token, video, job_index, job_total,
                post_commands=translate_post_commands,
                progress_total=srt_cue_count(translate_input_srt),
            )
            if terms_path is not None and staged_report is not None and staged_report.is_file():
                atomic_copy_file(staged_report, terms_path)
                terms_report = terms_path
                log.print(f"Terminology report: {terms_report}")
        translation_ran = True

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
    review = read_json_object(translation_review_path(review_source)) or {}
    review_count = int(review.get("review_count", 0))
    if review_source != output and review:
        if review_count:
            from opencc import OpenCC
            converter = OpenCC(opencc_config)
            for cue in review.get("cues", []):
                if isinstance(cue.get("output"), str):
                    cue["output"] = converter.convert(cue["output"])
        atomic_write_json(translation_review_path(output), review)
    if review_count:
        translation_manifest.unlink(missing_ok=True)
        log.print(f"Translation needs review: {review_count} cues; {translation_review_path(output)}")
        events.emit("stage_warning", review_count=review_count, report=translation_review_path(output),
                    **_stage_fields(video, job_index, job_total, "translate"))
    elif translation_ran:
        write_translation_provenance(
            translation_manifest,
            args,
            translate_input_srt,
            output,
            glossary_identity=glossary_identity,
            terms_report=terms_report,
        )

    bilingual_output: Path | None = None
    if args.bilingual:
        bilingual_output = output.with_suffix(".ass")
        bilingual_command = build_bilingual_command(args, output, translate_input_srt, bilingual_output, audio)
        run_stage_command(
            "ass", bilingual_command, log, events, cancel_token, video, job_index, job_total
        )
    else:
        events.emit("stage_skipped", reason="disabled", **_stage_fields(video, job_index, job_total, "ass"))

    if args.quality_report and not args.skip_quality_report:
        report_path = job_dir / f"{video.stem}.quality.txt"
        qwen_metadata = ja_srt.with_suffix(ja_srt.suffix + ".meta.json")
        quality_command = build_quality_command(
            args,
            translate_input_srt,
            output,
            audio,
            report_path,
            args.work_dir / "metrics.jsonl",
            video.stem,
            qwen_metadata,
        )
        run_stage_command(
            "quality", quality_command, log, events, cancel_token, video, job_index, job_total
        )
        log.print(f"Quality report: {report_path}")
    else:
        events.emit("stage_skipped", reason="disabled", **_stage_fields(video, job_index, job_total, "quality"))

    # In bilingual mode only the ASS is placed next to the video; otherwise the SRT is.
    copied_to_video: Path | None = None
    if not args.no_copy_to_video_dir:
        source = bilingual_output if bilingual_output is not None else output
        destination = video.parent / source.name
        if destination != source:
            atomic_copy_file(source, destination)
        copied_to_video = destination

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
            removed = cleanup_intermediate_files(cleanup_policy, audio, ja_srt,
                                                 translated_output if translated_output != output else None)
        except Exception as exc:
            events.emit("stage_failed", policy=cleanup_policy, error=str(exc), **cleanup_fields)
            raise
        events.emit("stage_completed", policy=cleanup_policy, removed=removed, **cleanup_fields)

    log.print(f"Wrote {output}")
    if bilingual_output is not None:
        log.print(f"Bilingual ASS: {bilingual_output}")
    if copied_to_video is not None:
        label = "Bilingual ASS" if bilingual_output is not None else "Translated SRT"
        log.print(f"{label} next to video: {copied_to_video}")
    if ja_srt.exists():
        log.print(f"Intermediate Japanese SRT: {ja_srt}")
    else:
        log.print(f"Cleaned intermediate Japanese SRT: {ja_srt}")
    return terms_report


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
    parser.add_argument("input", type=Path, help="Input video path or directory")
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
        help="VAD source used only by the quality report (default: anime uses whisperseg, others auto)",
    )
    parser.add_argument(
        "--bilingual",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Write a bilingual ASS (translated text on top, Japanese below) next to the translated SRT (default on)",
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

    if args.bilingual_font is None:
        args.bilingual_font = (
            "Arial" if args.target_language == TargetLanguage.ENGLISH.value else bilingual_defaults.font
        )
    validate_runtime_args(args)

    if args.print_config:
        # input/output are per-run IO arguments, not reusable configuration; a config
        # file cannot set the input positional anyway, so emitting them would mislead.
        runtime_keys = {"config", "print_config", "input", "output", "event_log", "cancel_file"}
        values = {k: v for k, v in vars(args).items() if k not in runtime_keys}
        sys.stdout.write(format_config_toml(values))
        return

    if args.keep_audio:
        print("Warning: --keep-audio is deprecated and has no effect (audio is kept by default).", flush=True)
    if args.display_wrap_max_chars is not None and args.display_wrap_max_chars < 0:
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
    if args.translator == "sakura":
        require_file(SAKURA_MODEL, "Sakura model")
        require_file(SAKURA_TRANSLATE_SCRIPT, "Sakura translation script")
    elif args.translator == "galtransl":
        require_file(GALTRANSL_MODEL, "GalTransl model")
        require_file(GALTRANSL_TRANSLATE_SCRIPT, "GalTransl translation script")
    elif args.translator == "sugoi":
        require_file(SUGOI_MODEL, "Sugoi model")
        require_file(SUGOI_TRANSLATE_SCRIPT, "Sugoi translation script")
    if args.target_language == TargetLanguage.TRADITIONAL_CHINESE.value:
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
    require_file(QUALITY_REPORT_SCRIPT, "quality report script")
    if args.bilingual:
        require_file(BILINGUAL_SCRIPT, "bilingual ASS script")

    input_path = args.input.resolve()
    videos = discover_videos(input_path, args.recursive)
    if not videos:
        raise SystemExit(f"No supported videos found in: {input_path}")
    if input_path.is_dir() and args.output:
        raise SystemExit("Use --output-dir for directory input; --output is only for a single video.")

    # Smallest first: extraction time scales with file size, so the smallest video
    # minimizes the unavoidable wait before the GPU can start on the first one.
    videos.sort(key=lambda item: item.stat().st_size)

    jobs: list[VideoJob] = []
    for index, video in enumerate(videos, start=1):
        output = args.output.resolve() if args.output else output_path_for(
            video, input_path, args.output_dir, args.recursive, args.target_language
        )
        job_dir = work_dir_for(video, input_path, args.work_dir, args.recursive)
        jobs.append(VideoJob(index, video, output, job_dir, job_dir / f"{video.stem}.wav"))

    validate_job_paths(jobs, args, explicit_output=args.output is not None)

    total = len(jobs)
    cancel_token = CancellationToken(args.cancel_file)

    reservations = [path for job in jobs for label, path in job_artifact_paths(job, args).items()
                    if label != "input video"]
    reservations.extend(path for path in (args.event_log, args.cancel_file) if path is not None)
    # Hold reservations through extraction, child stages, copying and cleanup.
    # Writer locks use a separate namespace so stage subprocesses can write while
    # their parent owns the complete pipeline reservation.
    with path_locks(reservations), EventWriter(args.event_log) as events:
        events.emit(
            "batch_started",
            job_total=total,
            input=input_path,
            asr=args.asr,
            translator=args.translator,
            target_language=args.target_language,
        )

        def extract(job: VideoJob) -> None:
            job_fields = {"video": job.video, "job_index": job.index, "job_total": total}
            stage_fields = _stage_fields(job.video, job.index, total, "extract")
            events.emit("job_started", **job_fields)
            events.emit("stage_started", **stage_fields)
            log = JobLog(job.job_dir / "pipeline.log")
            try:
                manifest = audio_manifest_path(job.audio)
                resume_audio = (
                    args.resume
                    and audio_provenance_matches(manifest, job.video, job.audio)
                )
                if args.resume and not resume_audio:
                    manifest.unlink(missing_ok=True)
                extracted = extract_audio(
                    job.video,
                    job.audio,
                    reuse_existing=(
                        resume_audio
                        or (args.reuse_existing_audio and not args.resume)
                    ),
                    log=log,
                    cancel_token=cancel_token,
                )
                if extracted:
                    write_audio_provenance(manifest, job.video, job.audio)
            except PipelineCancelled:
                events.emit("stage_cancelled", **stage_fields)
                events.emit("job_cancelled", **job_fields)
                log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} CANCELLED extracting {job.video.name} ===")
                raise
            except BaseException as exc:
                events.emit("stage_failed", error=str(exc), **stage_fields)
                events.emit("job_failed", error=str(exc), **job_fields)
                log.print(f"=== {datetime.now():%Y-%m-%d %H:%M:%S} FAILED extracting {job.video.name}: {exc!r} ===")
                raise
            else:
                event = "stage_completed" if extracted else "stage_skipped"
                reason = None if extracted else "resume"
                events.emit(event, reason=reason, **stage_fields)
            finally:
                log.close()

        def process(job: VideoJob) -> None:
            job_fields = {"video": job.video, "job_index": job.index, "job_total": total}
            print(f"\n[{job.index}/{total}]", flush=True)
            try:
                terms_report = process_video(
                    args,
                    job.video,
                    job.output,
                    job.job_dir,
                    job.audio,
                    events=events,
                    cancel_token=cancel_token,
                    job_index=job.index,
                    job_total=total,
                )
            except PipelineCancelled:
                events.emit("job_cancelled", **job_fields)
                raise
            except Exception as exc:
                events.emit("job_failed", error=str(exc), **job_fields)
                raise
            else:
                outputs = {"srt": job.output}
                if args.bilingual:
                    outputs["ass"] = job.output.with_suffix(".ass")
                review = read_json_object(translation_review_path(job.output)) or {}
                review_count = int(review.get("review_count", 0))
                if review_count:
                    outputs["review"] = translation_review_path(job.output)
                if terms_report is not None:
                    outputs["terms"] = terms_report
                events.emit("job_completed", outputs=outputs, review_count=review_count, **job_fields)

        try:
            failures = run_pipeline(
                jobs,
                extract,
                process,
                args.continue_on_error,
                cancel_token=cancel_token,
            )
        except PipelineCancelled:
            events.emit("batch_cancelled", job_total=total)
            print("Pipeline cancelled.", flush=True)
            raise SystemExit(130)
        except BaseException as exc:
            events.emit("batch_failed", job_total=total, error=str(exc))
            raise

        failed = [(job.video, str(exc)) for job, exc in failures]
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
