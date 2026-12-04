"""Stage config dataclasses — the single source of truth for sub-script tuning knobs.

Deliberately lightweight: only stdlib + cli_config, no torch/llama/qwen imports, so the
orchestrator and tests can import these without pulling the GPU/model stack. Each sub-script
builds its parser from its config here; the orchestrator serializes the same config back to
flags. Defaults below are the sub-script's canonical defaults — keep them here only.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cli_config import arg_field
from portable_runtime import project_root
from target_languages import DEFAULT_BATCH_SIZE_BY_TRANSLATOR, DEFAULT_CONTEXT_SIZE


MODEL_ROOT = project_root(Path(__file__)) / "models"
DEFAULT_ANIME_MODEL = str(MODEL_ROOT / "anime-whisper")
DEFAULT_WHISPERSEG_MODEL = str(MODEL_ROOT / "whisperseg" / "model.onnx")


@dataclass
class BaseAsrConfig:
    """Shared Qwen/anime ASR knobs.

    IO/positional args (audio, output, --model, --forced-aligner, --meta-output,
    --raw-output, --from-raw) are not here: they are not pipeline tuning knobs and the
    sub-script/orchestrator handle them explicitly. Keep cue shaping, VAD clip construction,
    filtering, and runtime knobs here so qwen/anime do not drift.
    """

    language: str = arg_field("Japanese", help="ASR language label")
    batch_size: int = arg_field(24, help="Inference batch size")
    device: str = arg_field("cuda:0", help="Torch device")
    dtype: str = arg_field("bfloat16", choices=("bfloat16", "float16", "float32"), help="Model dtype")
    max_new_tokens: int = arg_field(256, help="Max new tokens per clip")
    chunk_seconds: float = arg_field(30.0, help="ASR window length")
    chunk_overlap_seconds: float = arg_field(3.0, help="ASR window overlap")
    context: str = arg_field("", help="Extra ASR hotwords/context appended to the built-in list")
    no_default_context: bool = arg_field(False, action="store_true", help="Drop the built-in ASR context")

    # VAD clip construction (used when vad_chunks is on).
    vad_chunks: bool = arg_field(True, action="boolean_optional", help="Cut clips on silence (VAD)")
    vad_threshold: float = arg_field(0.1, help="VAD speech probability threshold")
    vad_window_seconds: float = arg_field(8.0, help="VAD sliding window length")
    vad_window_overlap_seconds: float = arg_field(4.0, help="VAD sliding window overlap")
    vad_min_silence_ms: int = arg_field(500, help="VAD min silence to split")
    vad_speech_pad_ms: int = arg_field(200, help="VAD speech padding")
    vad_max_cluster_gap: float = arg_field(2.0, help="Merge speech clusters within this gap")
    vad_pad_seconds: float = arg_field(0.2, help="Pad added around each cluster")
    vad_min_clip_seconds: float = arg_field(0.3, help="Drop clips shorter than this")
    vad_pre_context_seconds: float = arg_field(0.0, help="Audio pre-context fed to ASR")
    vad_post_context_seconds: float = arg_field(0.5, help="Audio post-context fed to ASR")
    vad_max_leading_silence: float = arg_field(0.5, help="Cap on total leading expansion")
    vad_context_merge_gap: float = arg_field(0.0, help="Second-level cluster merge gap (0 off)")
    vad_target_context_seconds: float = arg_field(24.0, help="Target length of a context group")

    # Sentence/cue shaping.
    phrase_max_chars: int = arg_field(26, help="Max content chars per cue")
    phrase_max_duration: float = arg_field(8.0, help="Max cue duration")
    phrase_max_internal_gap: float = arg_field(2.0, help="Split a cue on internal gaps over this")
    phrase_max_char_seconds: float = arg_field(0.5, help="Per-char duration cap for the aligner")
    min_duration: float = arg_field(0.8, help="Floor a cue to this duration")
    # Shared knob across ASR backends: the orchestrator overrides this with its own
    # unprefixed --min-cue-seconds (default 0.3).
    min_cue_seconds: float = arg_field(0.2, help="Drop cues shorter than this after shaping")

    # Filler/interjection handling.
    isolated_interjection_silence: float = arg_field(3.0, help="Silence on both sides to drop a lone filler (0 off)")
    isolated_interjection_run: int = arg_field(3, help="Drop a chain of this many consecutive fillers (0 off)")
    isolated_interjection_run_gap: float = arg_field(5.0, help="Max gap within a filler chain")
    interjection_reply_anchor_lag: float = arg_field(3.0, help="Keep はい anchored within this lag (0 off)")
    collapse_filler_repetition: bool = arg_field(True, action="boolean_optional", help="Collapse repeated filler runs inside a cue")
    collapse_repeats: bool = arg_field(True, action="boolean_optional", help="Collapse runaway consecutive repetition in a cue (行く×7 -> 行く行く)")
    collapse_repeats_threshold: int = arg_field(4, help="Collapse a repeated unit only when it repeats at least this many times")
    collapse_repeats_keep: int = arg_field(2, help="How many copies of the unit to keep when collapsing runaway repetition")

    # Opt-in Whisper-style hallucination/near-duplicate filtering.
    near_dup_max_gap: float = arg_field(0.25, help="Near-duplicate max gap")
    near_dup_similarity: float = arg_field(0.90, help="Near-duplicate similarity threshold")
    near_dup_squeeze_seconds: float = arg_field(0.5, help="Near-duplicate squeeze window")
    main_min_chars: int = arg_field(1, help="Min chars to keep a cue")
    main_max_compression_ratio: float = arg_field(25.0, help="Max compression ratio")
    main_duplicate_window_seconds: float = arg_field(8.0, help="Duplicate detection window")
    hallucination_min_repeats: int = arg_field(3, help="Min repeats to flag a hallucination")
    hallucination_repeat_no_speech_prob: float = arg_field(0.75, help="no_speech_prob gate for repeats")
    hallucination_repeat_avg_logprob: float = arg_field(-1.0, help="avg_logprob gate for repeats")
    hallucination_high_risk_max_repeats: int = arg_field(2, help="Absolute repeat cap for high-risk phrases")
    filter_hallucinations: bool = arg_field(False, action="store_true", help="Apply Whisper-style hallucination filters")


@dataclass
class QwenAsrConfig(BaseAsrConfig):
    """Qwen3-ASR backend defaults forwarded to transcribe_ja_srt_qwen.py."""

    max_new_tokens: int = arg_field(4096, help="Hard cap for Qwen generated tokens per clip")
    # Stage 6.8 — qwen cue segmentation derived from WhisperJAV REGROUP_JAV
    # (aligner branch): split at sentence punctuation + gaps >= internal_gap, then
    # merge adjacent cues whose pause is under internal_gap while combined stays
    # within phrase_max_chars/duration. Keep WJ's mg=1.5 default for parity.
    phrase_max_chars: int = arg_field(80, help="Max content chars per cue (WJ REGROUP_JAV sl=80)")
    phrase_max_internal_gap: float = arg_field(1.5, help="Split/merge cue boundary gap (WJ sg/mg=1.5)")
    text_backend: str = arg_field("qwen", choices=("qwen", "anime"), help="ASR text source")
    text_model: str = arg_field(DEFAULT_ANIME_MODEL, help="anime-whisper model path (ignored by qwen)")
    timestamp_mode: str = arg_field(
        "aligner_fallback", choices=("aligner_fallback", "aligner_only", "vad_only"),
        help="qwen timing mode; aligner_fallback enables WJ-style VAD fallback recovery",
    )
    collapse_recovery: bool = arg_field(
        True, action="boolean_optional", help="Recover collapsed forced alignment when fallback timing is enabled",
    )
    no_repeat_ngram_size: int = arg_field(0, help="anime-whisper n-gram repeat guard (ignored by qwen)")
    repetition_penalty: float = arg_field(1.1, help="Qwen HF generation repetition penalty (1.0 disables)")
    max_tokens_per_second: float = arg_field(20.0, help="Dynamic Qwen token budget per audio second (0 disables)")
    min_tokens_floor: int = arg_field(256, help="Minimum dynamic Qwen token budget per batch")

    # qwen default (Stage 6.7) = WhisperSeg 6.0/1.0 atomic frames within semantic scenes
    # processed from scene_asr_pad_seconds (0.35s) scene windows — NO context merge.
    # Semantic scene is ON (Stage 6.6): on the primary clip it cut qwen's cross-reference
    # misrecognition ~10% -> 5.5% and fixed tail hallucinations like 頼む->タロウ, because
    # WhisperSeg frames never cross an acoustic-scene boundary.
    # Context merge is OFF (Stage 6.7): the short scene-processed frames already recognize
    # on par with WJ-qwen. Merge remains selectable for experiments, but it must keep
    # frame-native cue regrouping. Semantic scene padding belongs only to WhisperSeg's
    # scene input window; Qwen always receives exact owned frame bounds.
    # Step-down stays off too.
    vad_backend: str = arg_field("whisperseg", choices=("whisperseg",), help="qwen speech segmentation backend")
    whisperseg_model: str = arg_field(DEFAULT_WHISPERSEG_MODEL, help="WhisperSeg ONNX path")
    whisperseg_max_speech: float = arg_field(5.0, help="WhisperSeg soft speech split target (s)")
    whisperseg_hard_max_speech: float = arg_field(8.0, help="WhisperSeg hard speech split cap (s; <= soft restores legacy cut)")
    whisperseg_soft_split_lookback: float = arg_field(1.0, help="WhisperSeg valley-search lookback before soft target (s)")
    whisperseg_max_group: float = arg_field(6.0, help="WhisperSeg max frame group duration (s)")
    whisperseg_chunk_threshold: float = arg_field(1.0, help="WhisperSeg frame grouping silence threshold (s)")
    whisperseg_threshold: float = arg_field(0.35, help="WhisperSeg onset probability threshold")
    whisperseg_min_frame_seconds: float = arg_field(0.1, help="Drop WhisperSeg frames shorter than this")
    whisperseg_context_mode: str = arg_field(
        "none", choices=("none", "merge"),
        help="qwen WhisperSeg context mode: none (default; short scene-processed frames) or merge adjacent frames into one exact-boundary recognition job",
    )
    whisperseg_context_merge_gap: float = arg_field(1.0, help="Max gap between WhisperSeg frames to merge for qwen context mode")
    whisperseg_context_target_seconds: float = arg_field(10.0, help="Soft target span for qwen merged WhisperSeg context: past this span, only pauses <= --whisperseg-context-after-target-gap keep merging, so groups end at a natural break instead of the hard cap")
    whisperseg_context_after_target_gap: float = arg_field(0.2, help="Tighter merge-gap tolerance once a merged group passes the soft target (s); keeps continuous speech merging while breaking at the next real pause to avoid mid-speech hard cuts")
    whisperseg_context_hard_max_seconds: float = arg_field(15.0, help="Hard max span for qwen merged WhisperSeg context")
    scene_backend: str = arg_field("semantic", choices=("none", "semantic"), help="qwen scene pre-segmentation")
    scene_min_seconds: float = arg_field(12.0, help="semantic scene min duration (s)")
    scene_max_seconds: float = arg_field(48.0, help="semantic scene max duration (s)")
    scene_asr_pad_seconds: float = arg_field(0.35, help="Pad semantic scene audio before ASR/VAD, matching WJ asr_processing windows")
    # Step-down retry (WJ qwen default ON). On sentinel-detected collapse of a job, re-frame
    # that clip with a tighter WhisperSeg max_group and re-run transcribe, replacing the
    # collapsed job's cues. WJ ships fallback == main max_group (6.0), which does not tighten
    # and is effectively inert on our deterministic bundled path; kept faithful to WJ, the
    # ablation will test tighter fallback values.
    stepdown: bool = arg_field(False, action="boolean_optional", help="qwen step-down retry on alignment collapse")
    stepdown_fallback_group: float = arg_field(6.0, help="WhisperSeg max_group used when re-framing a collapsed qwen clip (s)")
    scene_clustering_threshold: float = arg_field(18.0, help="semantic agglomerative distance threshold")


@dataclass
class AnimeAsrConfig(BaseAsrConfig):
    """anime-whisper backend defaults forwarded to the shared qwen/anime sub-script."""

    text_batch_size: int = arg_field(
        0,
        help="Anime text-generation batch size (0 = use --batch-size)",
    )
    # Forced alignment is the default; VAD-only retains its independent 50/80
    # frame-native splitter as a comparison/fallback timing mode.
    phrase_max_chars: int = arg_field(80, help="Anime forced-align cue safety cap (VAD-only uses its own 50/80 splitter)")
    text_backend: str = arg_field("anime", choices=("qwen", "anime"), help="ASR text source")
    text_model: str = arg_field(DEFAULT_ANIME_MODEL, help="anime-whisper model path")
    timestamp_mode: str = arg_field(
        "aligner_fallback", choices=("aligner_fallback", "aligner_only", "vad_only"),
        help="anime timing mode: forced aligner with VAD fallback (default), raw aligner diagnostic, or VAD-only comparison",
    )
    collapse_recovery: bool = arg_field(
        True, action="boolean_optional", help="Recover collapsed forced alignment in anime aligner modes",
    )
    no_repeat_ngram_size: int = arg_field(0, help="anime-whisper n-gram repeat guard (0 = model-card default)")

    vad_backend: str = arg_field("whisperseg", choices=("whisperseg",), help="anime speech segmentation backend")
    whisperseg_model: str = arg_field(DEFAULT_WHISPERSEG_MODEL, help="WhisperSeg ONNX path")
    whisperseg_max_speech: float = arg_field(5.0, help="WhisperSeg soft speech split target (s)")
    whisperseg_hard_max_speech: float = arg_field(8.0, help="WhisperSeg hard speech split cap (s; <= soft restores legacy cut)")
    whisperseg_soft_split_lookback: float = arg_field(1.0, help="WhisperSeg valley-search lookback before soft target (s)")
    whisperseg_max_group: float = arg_field(5.0, help="WhisperSeg max frame group duration (s)")
    whisperseg_chunk_threshold: float = arg_field(0.5, help="WhisperSeg frame grouping silence threshold (s)")
    whisperseg_threshold: float = arg_field(0.35, help="WhisperSeg onset probability threshold")
    whisperseg_min_frame_seconds: float = arg_field(0.1, help="Drop WhisperSeg frames shorter than this")

    scene_backend: str = arg_field("semantic", choices=("none", "semantic"), help="anime scene pre-segmentation")
    scene_min_seconds: float = arg_field(12.0, help="semantic scene min duration (s)")
    scene_max_seconds: float = arg_field(48.0, help="semantic scene max duration (s)")
    scene_asr_pad_seconds: float = arg_field(0.35, help="Pad semantic scene audio before ASR/VAD, matching WJ asr_processing windows")
    scene_clustering_threshold: float = arg_field(18.0, help="semantic agglomerative distance threshold")


@dataclass
class SakuraTranslateConfig:
    """Tunable knobs shared with translate_srt_sakura.py."""

    context_size: int = arg_field(DEFAULT_CONTEXT_SIZE, help="Prior source/translation turns supplied as context")
    lead_out_seconds: float = arg_field(0.0, help="Extend each displayed cue by this many seconds")
    min_display_seconds: float = arg_field(0.0, help="Minimum displayed cue duration")


@dataclass
class GalTranslTranslateConfig:
    """Tunable knobs shared with translate_srt_galtransl.py."""

    context_size: int = arg_field(DEFAULT_CONTEXT_SIZE, help="Prior translated Chinese lines supplied as context")
    batch_size: int = arg_field(DEFAULT_BATCH_SIZE_BY_TRANSLATOR["galtransl"], help="Max consecutive cues translated as one GalTransl turn")
    lead_out_seconds: float = arg_field(0.0, help="Extend each displayed cue by this many seconds")
    min_display_seconds: float = arg_field(0.0, help="Minimum displayed cue duration")


@dataclass
class SugoiTranslateConfig:
    """Tunable knobs for the Japanese-to-English Sugoi backend."""

    batch_size: int = arg_field(
        DEFAULT_BATCH_SIZE_BY_TRANSLATOR["sugoi"],
        help="Max consecutive numbered cues translated in one turn; 0 or 1 translates one cue at a time",
    )
    lead_out_seconds: float = arg_field(0.0, help="Extend each displayed cue by this many seconds")
    min_display_seconds: float = arg_field(0.0, help="Minimum displayed cue duration")


@dataclass
class BilingualAssConfig:
    """Style and speaker-colour knobs shared with make_bilingual_ass.py."""

    font: str = arg_field("Microsoft YaHei", help="Target-language ASS font name")
    ja_font: str = arg_field("Microsoft YaHei", help="Japanese ASS font name")
    zh_font_size: int = arg_field(36, help="Chinese line font size")
    ja_font_size: int = arg_field(24, help="Japanese line font size")
    zh_colour: str = arg_field("&H0000FFFF", help="Chinese line ASS colour &HAABBGGRR")
    ja_colour: str = arg_field("&H00B4B4B4", help="Japanese line ASS colour &HAABBGGRR")
    male_colour: str = arg_field("&H00FFBF00", help="Male-speaker Chinese line ASS colour")
    female_colour: str = arg_field("&H00B478FF", help="Female-speaker Chinese line ASS colour")
    play_res_x: int = arg_field(1280, help="ASS PlayResX")
    play_res_y: int = arg_field(720, help="ASS PlayResY")
    colour_by_speaker: bool = arg_field(False, action="boolean_optional", help="Colour cues by speaker classification")
    gender_confidence: float = arg_field(0.6, help="Minimum classifier confidence for speaker colour")


@dataclass
class QualityReportConfig:
    """Tuning knobs shared with quality_report.py.

    IO/per-run args (the SRT/audio paths, --output, --qwen-metadata,
    --metrics-jsonl, --metrics-label) stay manual. The audio-aware gap section can use
    ASR metadata speech regions or WhisperSeg so reports can match the ASR line that
    produced the subtitles.
    """

    vad_backend: str = arg_field(
        "auto",
        choices=("auto", "metadata", "whisperseg"),
        help="VAD source for audio-aware gap checks",
    )
    vad_threshold: float = arg_field(0.05, help="VAD speech probability threshold")
    vad_min_silence_ms: int = arg_field(500, help="VAD min silence to split")
    vad_speech_pad_ms: int = arg_field(400, help="VAD speech padding")
    whisperseg_model: str = arg_field(DEFAULT_WHISPERSEG_MODEL, help="WhisperSeg ONNX path")
    whisperseg_max_speech: float = arg_field(5.0, help="WhisperSeg soft speech split target (s)")
    whisperseg_hard_max_speech: float = arg_field(8.0, help="WhisperSeg hard speech split cap (s; <= soft restores legacy cut)")
    whisperseg_soft_split_lookback: float = arg_field(1.0, help="WhisperSeg valley-search lookback before soft target (s)")
    whisperseg_max_group: float = arg_field(5.0, help="WhisperSeg max frame group duration (s)")
    whisperseg_chunk_threshold: float = arg_field(0.5, help="WhisperSeg frame grouping silence threshold (s)")
    whisperseg_threshold: float = arg_field(0.35, help="WhisperSeg onset probability threshold")
    whisperseg_min_frame_seconds: float = arg_field(0.1, help="Drop WhisperSeg frames shorter than this")
    min_gap_seconds: float = arg_field(10.0, help="Min gap to flag as a suspicious uncovered span")
    min_speech_seconds: float = arg_field(2.0, help="Min VAD speech in a gap to flag it")
    subtitle_pad_seconds: float = arg_field(0.5, help="Padding added around cues for coverage")
    max_samples: int = arg_field(20, help="Max sample rows per report section")


@dataclass(frozen=True)
class ConfigValidationIssue:
    field: str
    requirement: str


def _numeric_issues(
    config: Any,
    *,
    positive: tuple[str, ...] = (),
    nonnegative: tuple[str, ...] = (),
    probabilities: tuple[str, ...] = (),
) -> list[ConfigValidationIssue]:
    issues: list[ConfigValidationIssue] = []
    for field_name in positive:
        value = getattr(config, field_name, None)
        if value is not None and (not math.isfinite(value) or value <= 0):
            issues.append(ConfigValidationIssue(field_name, "must be greater than 0"))
    for field_name in nonnegative:
        value = getattr(config, field_name, None)
        if value is not None and (not math.isfinite(value) or value < 0):
            issues.append(ConfigValidationIssue(field_name, "must be at least 0"))
    for field_name in probabilities:
        value = getattr(config, field_name, None)
        if value is not None and (not math.isfinite(value) or not 0 <= value <= 1):
            issues.append(ConfigValidationIssue(field_name, "must be between 0 and 1"))
    return issues


def validate_asr_config(config: Any) -> list[ConfigValidationIssue]:
    issues = _numeric_issues(
        config,
        positive=(
            "batch_size",
            "max_new_tokens",
            "chunk_seconds",
            "vad_window_seconds",
            "vad_target_context_seconds",
            "phrase_max_chars",
            "phrase_max_duration",
            "phrase_max_char_seconds",
            "collapse_repeats_threshold",
            "collapse_repeats_keep",
            "main_max_compression_ratio",
            "min_tokens_floor",
            "repetition_penalty",
            "whisperseg_max_speech",
            "whisperseg_hard_max_speech",
            "whisperseg_max_group",
            "whisperseg_min_frame_seconds",
            "whisperseg_context_target_seconds",
            "whisperseg_context_hard_max_seconds",
            "scene_min_seconds",
            "scene_max_seconds",
            "scene_clustering_threshold",
            "stepdown_fallback_group",
        ),
        nonnegative=(
            "text_batch_size",
            "chunk_overlap_seconds",
            "vad_window_overlap_seconds",
            "vad_min_silence_ms",
            "vad_speech_pad_ms",
            "vad_max_cluster_gap",
            "vad_pad_seconds",
            "vad_min_clip_seconds",
            "vad_pre_context_seconds",
            "vad_post_context_seconds",
            "vad_max_leading_silence",
            "vad_context_merge_gap",
            "min_duration",
            "min_cue_seconds",
            "isolated_interjection_silence",
            "isolated_interjection_run",
            "isolated_interjection_run_gap",
            "interjection_reply_anchor_lag",
            "no_repeat_ngram_size",
            "phrase_max_internal_gap",
            "near_dup_max_gap",
            "near_dup_squeeze_seconds",
            "main_min_chars",
            "main_duplicate_window_seconds",
            "hallucination_min_repeats",
            "hallucination_high_risk_max_repeats",
            "max_tokens_per_second",
            "whisperseg_soft_split_lookback",
            "whisperseg_chunk_threshold",
            "whisperseg_context_merge_gap",
            "whisperseg_context_after_target_gap",
            "scene_asr_pad_seconds",
        ),
        probabilities=(
            "vad_threshold",
            "near_dup_similarity",
            "hallucination_repeat_no_speech_prob",
            "whisperseg_threshold",
        ),
    )
    chunk_seconds = getattr(config, "chunk_seconds", None)
    chunk_overlap = getattr(config, "chunk_overlap_seconds", None)
    if (
        chunk_seconds is not None
        and chunk_overlap is not None
        and chunk_seconds > 0
        and chunk_overlap >= chunk_seconds
    ):
        issues.append(ConfigValidationIssue("chunk_overlap_seconds", "must be smaller than chunk_seconds"))
    window = getattr(config, "vad_window_seconds", None)
    window_overlap = getattr(config, "vad_window_overlap_seconds", None)
    if window is not None and window_overlap is not None and window > 0 and window_overlap >= window:
        issues.append(ConfigValidationIssue("vad_window_overlap_seconds", "must be smaller than vad_window_seconds"))
    context_gap = getattr(config, "vad_context_merge_gap", None)
    cluster_gap = getattr(config, "vad_max_cluster_gap", None)
    if context_gap is not None and cluster_gap is not None and 0 < context_gap < cluster_gap:
        issues.append(ConfigValidationIssue("vad_context_merge_gap", "must be 0 or at least vad_max_cluster_gap"))
    keep = getattr(config, "collapse_repeats_keep", None)
    threshold = getattr(config, "collapse_repeats_threshold", None)
    if keep is not None and threshold is not None and keep > threshold:
        issues.append(ConfigValidationIssue("collapse_repeats_keep", "must not exceed collapse_repeats_threshold"))
    context_target = getattr(config, "whisperseg_context_target_seconds", None)
    context_hard_max = getattr(config, "whisperseg_context_hard_max_seconds", None)
    if (
        context_target is not None
        and context_hard_max is not None
        and context_hard_max < context_target
    ):
        issues.append(
            ConfigValidationIssue(
                "whisperseg_context_hard_max_seconds",
                "must be at least whisperseg_context_target_seconds",
            )
        )
    scene_min = getattr(config, "scene_min_seconds", None)
    scene_max = getattr(config, "scene_max_seconds", None)
    if scene_min is not None and scene_max is not None and scene_max < scene_min:
        issues.append(ConfigValidationIssue("scene_max_seconds", "must be at least scene_min_seconds"))
    for field_name, choices in (
        ("dtype", {"bfloat16", "float16", "float32"}),
        ("text_backend", {"qwen", "anime"}),
        ("timestamp_mode", {"aligner_fallback", "aligner_only", "vad_only"}),
        ("vad_backend", {"whisperseg"}),
        ("whisperseg_context_mode", {"none", "merge"}),
        ("scene_backend", {"none", "semantic"}),
    ):
        value = getattr(config, field_name, None)
        if value is not None and value not in choices:
            issues.append(
                ConfigValidationIssue(
                    field_name,
                    f"must be one of: {', '.join(sorted(choices))}",
                )
            )
    return issues


def validate_translation_config(
    config: SakuraTranslateConfig | GalTranslTranslateConfig | SugoiTranslateConfig,
) -> list[ConfigValidationIssue]:
    return _numeric_issues(
        config,
        nonnegative=("context_size", "batch_size", "lead_out_seconds", "min_display_seconds"),
    )


def validate_bilingual_config(config: BilingualAssConfig) -> list[ConfigValidationIssue]:
    issues = _numeric_issues(
        config,
        positive=("zh_font_size", "ja_font_size", "play_res_x", "play_res_y"),
        probabilities=("gender_confidence",),
    )
    if not config.font.strip():
        issues.append(ConfigValidationIssue("font", "must not be empty"))
    if not config.ja_font.strip():
        issues.append(ConfigValidationIssue("ja_font", "must not be empty"))
    for field_name in ("zh_colour", "ja_colour", "male_colour", "female_colour"):
        if not re.fullmatch(r"&H[0-9A-Fa-f]{8}", getattr(config, field_name)):
            issues.append(ConfigValidationIssue(field_name, "must use ASS &HAABBGGRR format"))
    return issues


def validate_quality_config(config: QualityReportConfig) -> list[ConfigValidationIssue]:
    return _numeric_issues(
        config,
        positive=("whisperseg_max_speech", "whisperseg_hard_max_speech", "whisperseg_max_group"),
        nonnegative=(
            "vad_min_silence_ms",
            "vad_speech_pad_ms",
            "whisperseg_soft_split_lookback",
            "whisperseg_chunk_threshold",
            "whisperseg_min_frame_seconds",
            "min_gap_seconds",
            "min_speech_seconds",
            "subtitle_pad_seconds",
            "max_samples",
        ),
        probabilities=("vad_threshold", "whisperseg_threshold"),
    )


def raise_for_config_issues(
    issues: list[ConfigValidationIssue],
    *,
    prefix: str = "",
    option_overrides: dict[str, str] | None = None,
) -> None:
    if not issues:
        return
    issue = issues[0]
    option = (option_overrides or {}).get(
        issue.field,
        f"--{prefix}{issue.field.replace('_', '-')}",
    )
    raise SystemExit(f"{option} {issue.requirement}")
