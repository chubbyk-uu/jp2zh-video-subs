"""Qt-independent GUI configuration, task state, and model discovery."""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable
from uuid import uuid4

from model_catalog import (
    ModelInstallState,
    model_install_state,
    model_specs,
    required_model_keys,
    required_model_paths,
)
from pipeline_configs import (
    AnimeAsrConfig,
    BilingualAssConfig,
    GalTranslTranslateConfig,
    QwenAsrConfig,
    validate_asr_config,
    validate_bilingual_config,
    validate_translation_config,
)
from pipeline_runtime import PIPELINE_STAGES, VIDEO_EXTENSIONS
from portable_runtime import project_root, scripts_dir
from target_languages import (
    DEFAULT_BATCH_SIZE_BY_TRANSLATOR,
    DEFAULT_CONTEXT_SIZE,
    DEFAULT_OPENCC_CONFIG,
    DEFAULT_WRAP_CHARS_BY_TARGET,
    OPENCC_CONFIGS,
    TargetLanguage,
    translator_supports_target,
)
from vram_profiles import VRAM_PROFILES, profile_supports_models


PROJECT_ROOT = project_root(Path(__file__))
PIPELINE_SCRIPT = scripts_dir(Path(__file__)) / "video_to_zh_srt.py"


class AsrPreset(StrEnum):
    ANIME = "anime"
    QWEN = "qwen"


class TranslatorPreset(StrEnum):
    GALTRANSL = "galtransl"
    SAKURA = "sakura"
    SUGOI = "sugoi"


class CleanupPolicy(StrEnum):
    KEEP_ALL = "keep_all"
    DELETE_AUDIO = "delete_audio"
    FINAL_ONLY = "final_only"


class TaskStatus(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


STAGE_PROGRESS_RANGES = {
    "extract": (0.00, 0.05),
    "asr": (0.05, 0.60),
    "translate": (0.60, 0.92),
    "ass": (0.92, 0.95),
    "quality": (0.95, 0.97),
    "cleanup": (0.99, 1.00),
}


OUTPUT_PROGRESS = {
    "prepare_ass": 92, "prepare_quality": 95,
    "export_ja": 97, "copy_ass": 97, "copy_ja": 97, "copy_srt": 97,
    "verify_outputs": 98, "cleanup": 99, "save_results": 99, "waiting_exit": 99,
}


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    params: dict[str, object] = field(default_factory=dict)


@dataclass
class GuiConfig:
    output_dir: Path = PROJECT_ROOT / "outputs"
    work_dir: Path = PROJECT_ROOT / "work"
    recursive: bool = False
    asr: AsrPreset = AsrPreset.ANIME
    translator: TranslatorPreset = TranslatorPreset.GALTRANSL
    target_language: TargetLanguage = TargetLanguage.SIMPLIFIED_CHINESE
    bilingual: bool = True
    output_japanese: bool = False
    japanese_only: bool = False
    quality_report: bool = False
    resume: bool = False
    staged_queue: bool = False
    extraction_workers: int = 1
    copy_to_video_dir: bool = True
    cleanup_policy: CleanupPolicy = CleanupPolicy.KEEP_ALL
    asr_batch_size: int = 24
    vram_profile: int | None = None
    context_size: int = DEFAULT_CONTEXT_SIZE
    translate_batch_size: int = DEFAULT_BATCH_SIZE_BY_TRANSLATOR["galtransl"]
    display_wrap_max_chars: int = DEFAULT_WRAP_CHARS_BY_TARGET[TargetLanguage.SIMPLIFIED_CHINESE]
    bilingual_font: str = "Microsoft YaHei"
    bilingual_ja_font: str = "Microsoft YaHei"
    bilingual_zh_font_size: int = 36
    bilingual_ja_font_size: int = 24
    bilingual_zh_colour: str = "&H0000FFFF"
    bilingual_ja_colour: str = "&H00B4B4B4"
    bilingual_male_colour: str = "&H00FFBF00"
    bilingual_female_colour: str = "&H00B478FF"
    colour_by_speaker: bool = False
    opencc_config: str = DEFAULT_OPENCC_CONFIG
    glossary_path: Path | None = None

    @property
    def active_translator(self) -> str | None:
        return None if self.japanese_only else self.translator.value

    @property
    def uses_speaker_colours(self) -> bool:
        return self.bilingual and not self.japanese_only and self.colour_by_speaker

    def resolved_glossary_path(self) -> Path | None:
        if self.japanese_only or self.glossary_path is None:
            return None
        return self.glossary_path.expanduser().resolve()

    def validate_queue_paths(self, tasks: Iterable[GuiTask]) -> None:
        """Check the entire queue before separate CLI invocations can overwrite each other."""
        from video_to_zh_srt import VideoJob, output_path_for, validate_job_paths, work_dir_for

        jobs = []
        for index, task in enumerate(tasks, 1):
            video = task.video.resolve()
            output = output_path_for(video, video, self.output_dir, self.recursive,
                                     "ja" if self.japanese_only else self.target_language)
            directory = work_dir_for(video, video, self.work_dir, self.recursive)
            jobs.append(VideoJob(index, video, output, directory, directory / f"{video.stem}.wav"))
        try:
            validate_job_paths(jobs, SimpleNamespace(
                bilingual=self.bilingual,
                output_japanese=self.output_japanese,
                japanese_only=self.japanese_only,
                no_copy_to_video_dir=not self.copy_to_video_dir,
                target_language=self.target_language,
                translator=self.translator.value,
                quality_report=self.quality_report,
                work_dir=self.work_dir,
                glossary=self.resolved_glossary_path() if self.translator != TranslatorPreset.SUGOI else None,
            ))
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc

    def validate(self) -> list[ValidationIssue]:
        errors: list[ValidationIssue] = []
        if not self.japanese_only and not translator_supports_target(self.translator.value, self.target_language):
            errors.append(ValidationIssue("translator_target_incompatible"))
        if self.vram_profile is not None:
            if self.vram_profile not in VRAM_PROFILES:
                errors.append(ValidationIssue("vram_profile_invalid"))
            elif not profile_supports_models(self.vram_profile, self.asr, self.active_translator):
                errors.append(ValidationIssue("vram_profile_models"))
        asr_cls = AnimeAsrConfig if self.asr == AsrPreset.ANIME else QwenAsrConfig
        asr_issues = validate_asr_config(asr_cls(batch_size=self.asr_batch_size))
        if any(issue.field == "batch_size" for issue in asr_issues):
            errors.append(ValidationIssue("asr_batch_positive"))
        if self.extraction_workers not in (1, 2):
            errors.append(ValidationIssue("extraction_workers_invalid"))
        if self.japanese_only:
            return errors
        # Validate both persisted numeric controls even when the selected backend
        # currently ignores one of them; switching models later must not revive an
        # invalid saved value.
        translate_cfg = GalTranslTranslateConfig(
            context_size=self.context_size,
            batch_size=self.translate_batch_size,
        )
        translate_issues = validate_translation_config(translate_cfg)
        if any(issue.field == "context_size" for issue in translate_issues):
            errors.append(ValidationIssue("context_nonnegative"))
        if any(issue.field == "batch_size" for issue in translate_issues):
            errors.append(ValidationIssue("translate_batch_nonnegative"))
        if self.display_wrap_max_chars < 0:
            errors.append(ValidationIssue("wrap_nonnegative"))
        if self.opencc_config not in OPENCC_CONFIGS:
            errors.append(ValidationIssue("opencc_config_invalid"))
        glossary = self.resolved_glossary_path()
        if (
            glossary is not None
            and self.translator != TranslatorPreset.SUGOI
            and not glossary.is_file()
        ):
            errors.append(ValidationIssue("glossary_missing"))
        if not self.bilingual:
            return errors
        bilingual_issues = validate_bilingual_config(
            BilingualAssConfig(
                font=self.bilingual_font,
                ja_font=self.bilingual_ja_font,
                zh_font_size=self.bilingual_zh_font_size,
                ja_font_size=self.bilingual_ja_font_size,
                zh_colour=self.bilingual_zh_colour,
                ja_colour=self.bilingual_ja_colour,
                male_colour=self.bilingual_male_colour,
                female_colour=self.bilingual_female_colour,
            )
        )
        if any(issue.field in {"zh_font_size", "ja_font_size"} for issue in bilingual_issues):
            errors.append(ValidationIssue("subtitle_size_positive"))
        if any(issue.field in {"font", "ja_font"} for issue in bilingual_issues):
            errors.append(ValidationIssue("subtitle_font_required"))
        colour_codes = {
            "zh_colour": "zh",
            "ja_colour": "ja",
            "male_colour": "male",
            "female_colour": "female",
        }
        for issue in bilingual_issues:
            if issue.field in colour_codes:
                errors.append(
                    ValidationIssue(
                        "ass_colour_format",
                        {"field": colour_codes[issue.field]},
                    )
                )
        return errors

    def build_command(
        self,
        input_path: Path,
        event_log: Path,
        cancel_file: Path,
        *,
        python_executable: Path | str = sys.executable,
        pipeline_script: Path = PIPELINE_SCRIPT,
    ) -> list[str]:
        errors = self.validate()
        if errors:
            raise ValueError("; ".join(issue.code for issue in errors))
        command = [
            str(python_executable),
            str(pipeline_script),
            str(input_path),
            "--output-dir", str(self.output_dir),
            "--work-dir", str(self.work_dir),
            "--event-log", str(event_log),
            "--cancel-file", str(cancel_file),
            "--asr", self.asr.value,
            "--translator", self.translator.value,
            "--target-language", self.target_language.value,
            "--cleanup-policy", self.cleanup_policy.value,
            "--translate-batch-size", str(self.translate_batch_size),
            "--display-wrap-max-chars", str(self.display_wrap_max_chars),
            "--bilingual-font", self.bilingual_font,
            "--bilingual-ja-font", self.bilingual_ja_font,
            "--bilingual-zh-font-size", str(self.bilingual_zh_font_size),
            "--bilingual-ja-font-size", str(self.bilingual_ja_font_size),
            "--bilingual-zh-colour", self.bilingual_zh_colour,
            "--bilingual-ja-colour", self.bilingual_ja_colour,
            "--bilingual-male-colour", self.bilingual_male_colour,
            "--bilingual-female-colour", self.bilingual_female_colour,
        ]
        if self.vram_profile is None:
            command.extend((f"--{self.asr.value}-batch-size", str(self.asr_batch_size)))
        else:
            command.extend(("--vram-profile", str(self.vram_profile)))
        if self.japanese_only:
            command.append("--japanese-only")
        elif self.translator != TranslatorPreset.SUGOI:
            command.extend(("--context-size", str(self.context_size)))
            glossary = self.resolved_glossary_path()
            if glossary is not None:
                command.extend(("--glossary", str(glossary)))
        if not self.japanese_only and self.target_language == TargetLanguage.TRADITIONAL_CHINESE:
            command.extend(("--opencc-config", self.opencc_config))
        if self.recursive:
            command.append("--recursive")
        if not self.bilingual:
            command.append("--no-bilingual")
        if self.output_japanese and not self.japanese_only:
            command.append("--output-japanese")
        if self.quality_report:
            command.append("--quality-report")
        if self.resume:
            command.append("--resume")
        if not self.copy_to_video_dir:
            command.append("--no-copy-to-video-dir")
        if self.uses_speaker_colours:
            command.append("--colour-by-speaker")
        return command


@dataclass
class GuiTask:
    video: Path
    task_id: str = field(default_factory=lambda: uuid4().hex)
    status: TaskStatus = TaskStatus.WAITING
    stage: str | None = None
    stage_index: int = 0
    stage_total: int = len(PIPELINE_STAGES)
    completed_stages: int = 0
    stage_progress: float = 0.0
    detail_key: str = ""
    detail_args: dict[str, object] = field(default_factory=dict)
    detail: str = ""
    error_key: str = ""
    error_args: dict[str, object] = field(default_factory=dict)
    error: str = ""
    outputs: dict[str, Path] = field(default_factory=dict)
    review_count: int = 0
    no_japanese_cues: bool = False
    gpu_interrupted: bool = False
    log_path: Path | None = None
    error_code: str = ""
    job_completed: bool = False
    operation_started: float | None = None
    last_advance: float | None = None
    operation_seconds: int = 0
    warning_level: int = 0
    diagnostics: dict = field(default_factory=dict)

    def track_operation(self, *, restart: bool, advanced: bool) -> None:
        """Measure only active output work, never time spent at a staged queue barrier."""
        now = time.monotonic()
        if restart or self.operation_started is None:
            self.operation_started = now
            self.operation_seconds = 0
        if restart or advanced or self.last_advance is None:
            self.last_advance = now
            self.warning_level = 0

    def stop_operation(self) -> None:
        if self.operation_started is not None:
            self.operation_seconds = int(time.monotonic() - self.operation_started)
        self.operation_started = self.last_advance = None
        self.warning_level = 0

    def update_elapsed(self) -> None:
        if self.operation_started is None or self.last_advance is None:
            return
        now = time.monotonic()
        self.operation_seconds = int(now - self.operation_started)
        idle = now - self.last_advance
        slow, prolonged = (90, 300) if self.detail_key == "quality_vad" else (30, 120)
        self.warning_level = int(idle >= slow) + int(idle >= prolonged)

    @property
    def source_available(self) -> bool:
        try:
            return self.video.is_file()
        except OSError:
            return False

    @property
    def progress_percent(self) -> int:
        if self.status == TaskStatus.COMPLETED:
            return 100
        if self.detail_key in OUTPUT_PROGRESS:
            return OUTPUT_PROGRESS[self.detail_key]
        if self.stage in STAGE_PROGRESS_RANGES:
            start, end = STAGE_PROGRESS_RANGES[self.stage]
            value = start + (end - start) * self.stage_progress
            return max(0, min(99, round(100 * value)))
        if self.status in (TaskStatus.FAILED, TaskStatus.CANCELLED):
            return max(0, min(99, round(100 * self.completed_stages / self.stage_total)))
        return 0

    def reset_for_retry(self) -> None:
        self.status = TaskStatus.WAITING
        self.stage = None
        self.stage_index = 0
        self.completed_stages = 0
        self.stage_progress = 0.0
        self.detail_key = ""
        self.detail_args.clear()
        self.detail = ""
        self.error_key = ""
        self.error_args.clear()
        self.error = ""
        self.outputs.clear()
        self.review_count = 0
        self.no_japanese_cues = False
        self.gpu_interrupted = False
        self.log_path = None
        self.error_code = ""
        self.job_completed = False
        self.stop_operation()
        self.operation_seconds = 0
        self.diagnostics.clear()


def queue_percent(tasks: list[GuiTask], running: bool = False) -> int:
    if not tasks:
        return 0
    average = round(sum(task.progress_percent for task in tasks) / len(tasks))
    if running or any(task.status != TaskStatus.COMPLETED for task in tasks):
        return min(99, average)
    return average


def discover_dropped_videos(paths: Iterable[Path], recursive: bool) -> list[Path]:
    """Expand dropped files/directories into a stable, de-duplicated video list."""
    videos: list[Path] = []
    seen: set[str] = set()
    for raw_path in paths:
        path = raw_path.expanduser().resolve()
        if path.is_file():
            candidates = [path] if path.suffix.lower() in VIDEO_EXTENSIONS else []
        elif path.is_dir():
            iterator = path.rglob("*") if recursive else path.iterdir()
            candidates = sorted(
                (item.resolve() for item in iterator if item.is_file() and item.suffix.lower() in VIDEO_EXTENSIONS),
                key=lambda item: str(item).lower(),
            )
        else:
            candidates = []
        for candidate in candidates:
            key = os.path.normcase(str(candidate))
            if key not in seen:
                seen.add(key)
                videos.append(candidate)
    return videos


def missing_model_files(config: GuiConfig, project_root: Path = PROJECT_ROOT) -> list[Path]:
    required = required_model_paths(
        project_root,
        config.asr.value,
        config.active_translator,
        colour_by_speaker=config.uses_speaker_colours,
    )
    return [
        path
        for path in required
        if not path.is_file() or path.stat().st_size <= 0
    ]


def unavailable_model_states(
    config: GuiConfig,
    project_root: Path = PROJECT_ROOT,
) -> dict[str, ModelInstallState]:
    keys = required_model_keys(
        config.asr.value,
        config.active_translator,
        colour_by_speaker=config.uses_speaker_colours,
    )
    return {
        spec.key: state
        for spec in model_specs(keys)
        if (state := model_install_state(spec, project_root))
        != ModelInstallState.INSTALLED
    }


def task_report_paths(task: GuiTask) -> tuple[Path | None, Path | None]:
    """Return existing (review_json_path, terms_txt_path) for a task, if any."""
    srt = task.outputs.get("srt")
    review = task.outputs.get("review")
    if review is None and srt is not None:
        review = srt.with_suffix(".review.json")
    terms = task.outputs.get("terms")
    return (
        review if review is not None and review.is_file() else None,
        terms if terms is not None and terms.is_file() else None,
    )


def serialize_pending_queue(tasks: Iterable[GuiTask]) -> list[dict[str, str | bool]]:
    """Serialize unfinished/retryable tasks for persistence across GUI restarts."""
    items: list[dict[str, str | bool]] = []
    for task in tasks:
        if task.status == TaskStatus.COMPLETED:
            continue
        status = TaskStatus.WAITING if task.status == TaskStatus.RUNNING else task.status
        item: dict[str, str | bool] = {
            "video": str(task.video),
            "status": status.value,
            "error": task.error if status == TaskStatus.FAILED else "",
        }
        if task.gpu_interrupted:
            item["gpu_interrupted"] = True
        items.append(item)
    return items


def deserialize_pending_queue(
    raw: object,
    *,
    rebase_from: Path | str | None = None,
    rebase_to: Path | str | None = None,
) -> list[GuiTask]:
    """Restore unfinished tasks, including sources that are temporarily unavailable."""
    if not isinstance(raw, list):
        return []
    from portable_runtime import rebase_portable_path

    restored: list[GuiTask] = []
    seen: set[str] = set()
    allowed_statuses = {
        TaskStatus.WAITING.value: TaskStatus.WAITING,
        TaskStatus.FAILED.value: TaskStatus.FAILED,
        TaskStatus.CANCELLED.value: TaskStatus.CANCELLED,
    }
    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_video = item.get("video")
        if not isinstance(raw_video, str) or not raw_video.strip():
            continue
        video = (
            rebase_portable_path(raw_video, rebase_from, rebase_to)
            if rebase_from and rebase_to
            else Path(raw_video)
        )
        video = Path(os.path.abspath(video.expanduser()))
        key = os.path.normcase(str(video))
        if key in seen:
            continue
        seen.add(key)
        status = allowed_statuses.get(str(item.get("status") or ""), TaskStatus.WAITING)
        error = str(item.get("error") or "") if status == TaskStatus.FAILED else ""
        restored.append(GuiTask(video=video, status=status, error=error,
                                gpu_interrupted=item.get("gpu_interrupted") is True))
    return restored
