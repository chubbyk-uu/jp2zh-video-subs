from pathlib import Path

import pytest

from jp2zh_gui.models import (
    AsrPreset,
    CleanupPolicy,
    GuiConfig,
    GuiTask,
    TaskStatus,
    TranslatorPreset,
    TargetLanguage,
    discover_dropped_videos,
    missing_model_files,
    unavailable_model_states,
)
from model_catalog import ModelInstallState


def test_gui_config_builds_pipeline_command(tmp_path):
    config = GuiConfig(
        output_dir=tmp_path / "out",
        work_dir=tmp_path / "work",
        asr=AsrPreset.QWEN,
        translator=TranslatorPreset.SAKURA,
        target_language=TargetLanguage.TRADITIONAL_CHINESE,
        bilingual=False,
        quality_report=True,
        resume=True,
        copy_to_video_dir=False,
        cleanup_policy=CleanupPolicy.FINAL_ONLY,
        asr_batch_size=12,
        context_size=9,
        translate_batch_size=4,
        display_wrap_max_chars=18,
        colour_by_speaker=True,
    )

    command = config.build_command(
        tmp_path / "input.mp4",
        tmp_path / "events.jsonl",
        tmp_path / "cancel.requested",
        python_executable="python-test",
        pipeline_script=Path("pipeline.py"),
    )

    assert command[:3] == ["python-test", "pipeline.py", str(tmp_path / "input.mp4")]
    assert command[command.index("--asr") + 1] == "qwen"
    assert command[command.index("--translator") + 1] == "sakura"
    assert command[command.index("--target-language") + 1] == "zh-Hant"
    assert command[command.index("--bilingual-ja-font") + 1] == "Microsoft YaHei"
    assert command[command.index("--cleanup-policy") + 1] == "final_only"
    assert command[command.index("--qwen-batch-size") + 1] == "12"
    assert command[command.index("--context-size") + 1] == "9"
    assert command[command.index("--bilingual-zh-colour") + 1] == "&H0000FFFF"
    for flag in ("--no-bilingual", "--quality-report", "--resume", "--no-copy-to-video-dir"):
        assert flag in command
    assert "--colour-by-speaker" not in command


def test_gui_config_rejects_invalid_common_values():
    config = GuiConfig(context_size=-1, translate_batch_size=-2, display_wrap_max_chars=-3, bilingual_font="")
    assert {issue.code for issue in config.validate()} == {
        "context_nonnegative", "translate_batch_nonnegative", "wrap_nonnegative", "subtitle_font_required"
    }
    with pytest.raises(ValueError, match="context_nonnegative"):
        config.build_command(Path("a.mp4"), Path("events"), Path("cancel"))

    with pytest.raises(ValueError, match="ass_colour_format"):
        GuiConfig(bilingual_zh_colour="#ffff00").build_command(Path("a.mp4"), Path("events"), Path("cancel"))


def test_queue_validation_includes_completed_tasks_and_same_folder_extensions(tmp_path):
    config = GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work")
    tasks = [GuiTask(tmp_path / "episode.mp4", status=TaskStatus.COMPLETED),
             GuiTask(tmp_path / "episode.mkv")]
    with pytest.raises(ValueError, match="collision"):
        config.validate_queue_paths(tasks)


def test_gui_config_uses_selected_anime_batch_flag():
    command = GuiConfig(asr=AsrPreset.ANIME, asr_batch_size=16).build_command(
        Path("a.mp4"), Path("events"), Path("cancel")
    )
    assert command[command.index("--anime-batch-size") + 1] == "16"
    assert "--qwen-batch-size" not in command


def test_gui_vram_profile_uses_pipeline_profile_and_checks_models(tmp_path):
    config = GuiConfig(vram_profile=8)
    command = config.build_command(tmp_path / "input.mp4", tmp_path / "events", tmp_path / "cancel")
    assert command[command.index("--vram-profile") + 1] == "8"
    assert "--anime-batch-size" not in command
    for overrides in ({"asr": AsrPreset.QWEN}, {"translator": TranslatorPreset.SAKURA}):
        assert "vram_profile_models" in {error.code for error in GuiConfig(vram_profile=10, **overrides).validate()}
        assert not GuiConfig(vram_profile=12, **overrides).validate()


def test_sugoi_gui_command_omits_unsupported_context_and_normalizes_batch_zero():
    command = GuiConfig(
        translator=TranslatorPreset.SUGOI,
        target_language=TargetLanguage.ENGLISH,
        translate_batch_size=0,
    ).build_command(Path("a.mp4"), Path("events"), Path("cancel"))
    assert "--context-size" not in command
    assert command[command.index("--translate-batch-size") + 1] == "0"


def test_gui_config_rejects_incompatible_translator_target():
    issues = GuiConfig(
        translator=TranslatorPreset.SUGOI,
        target_language=TargetLanguage.SIMPLIFIED_CHINESE,
    ).validate()
    assert [issue.code for issue in issues] == ["translator_target_incompatible"]


def test_discover_dropped_videos_expands_directories_and_deduplicates(tmp_path):
    direct = tmp_path / "a.mp4"
    nested_dir = tmp_path / "nested"
    nested_dir.mkdir()
    nested = nested_dir / "b.mkv"
    ignored = nested_dir / "readme.txt"
    direct.touch()
    nested.touch()
    ignored.touch()

    assert discover_dropped_videos([direct, tmp_path, direct], recursive=False) == [direct.resolve()]
    assert discover_dropped_videos([tmp_path, direct], recursive=True) == [direct.resolve(), nested.resolve()]


def test_gui_task_retry_resets_terminal_state(tmp_path):
    task = GuiTask(tmp_path / "a.mp4", status=TaskStatus.FAILED, stage="translate", stage_index=3, error="bad")
    task.outputs["srt"] = tmp_path / "a.srt"

    task.reset_for_retry()

    assert task.status == TaskStatus.WAITING
    assert task.stage is None
    assert task.error == ""
    assert task.outputs == {}


def test_missing_model_files_uses_selected_presets(tmp_path):
    config = GuiConfig(asr=AsrPreset.ANIME, translator=TranslatorPreset.GALTRANSL)
    missing = missing_model_files(config, tmp_path)

    assert tmp_path / "models/anime-whisper/model.safetensors" in missing
    assert tmp_path / "models/Sakura-GalTransl-7B-v3.7-GGUF/Sakura-Galtransl-7B-v3.7.gguf" in missing
    assert not any("Qwen3-ASR-1.7B" in str(path) for path in missing)


def test_missing_model_files_rejects_empty_placeholders(tmp_path):
    config = GuiConfig(asr=AsrPreset.ANIME, translator=TranslatorPreset.GALTRANSL)
    placeholder = tmp_path / "models/anime-whisper/config.json"
    placeholder.parent.mkdir(parents=True)
    placeholder.touch()

    assert placeholder in missing_model_files(config, tmp_path)


def test_unavailable_models_are_counted_by_model_not_required_file(tmp_path):
    config = GuiConfig(asr=AsrPreset.ANIME, translator=TranslatorPreset.GALTRANSL)

    unavailable = unavailable_model_states(config, tmp_path)

    assert unavailable == {
        "anime-whisper": ModelInstallState.MISSING,
        "whisperseg": ModelInstallState.MISSING,
        "qwen-forced-aligner": ModelInstallState.MISSING,
        "galtransl-7b": ModelInstallState.MISSING,
    }
    assert len(missing_model_files(config, tmp_path)) > len(unavailable)


def test_gui_config_opencc_profile_and_glossary_commands_and_validation(tmp_path):
    glossary = tmp_path / "terms.txt"
    glossary.write_text("契約->约定\n", encoding="utf-8")

    command = GuiConfig(
        translator=TranslatorPreset.GALTRANSL,
        target_language=TargetLanguage.TRADITIONAL_CHINESE,
        opencc_config="s2twp",
        glossary_path=glossary,
    ).build_command(Path("a.mp4"), Path("events"), Path("cancel"))
    assert command[command.index("--opencc-config") + 1] == "s2twp"
    assert command[command.index("--glossary") + 1] == str(glossary)

    zh_hans_cmd = GuiConfig(
        target_language=TargetLanguage.SIMPLIFIED_CHINESE,
        opencc_config="s2twp",
    ).build_command(Path("a.mp4"), Path("events"), Path("cancel"))
    assert "--opencc-config" not in zh_hans_cmd
    assert "--glossary" not in zh_hans_cmd

    sugoi_cmd = GuiConfig(
        translator=TranslatorPreset.SUGOI,
        target_language=TargetLanguage.ENGLISH,
        glossary_path=glossary,
    ).build_command(Path("a.mp4"), Path("events"), Path("cancel"))
    assert "--glossary" not in sugoi_cmd

    bad_issues = GuiConfig(
        opencc_config="bad",
        glossary_path=tmp_path / "missing.txt",
    ).validate()
    assert {issue.code for issue in bad_issues} == {"opencc_config_invalid", "glossary_missing"}


def test_gui_config_resolves_relative_glossary_path_for_subprocess(tmp_path, monkeypatch):
    glossary = tmp_path / "terms.txt"
    glossary.write_text("契約->约定\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    config = GuiConfig(glossary_path=Path("terms.txt"))
    assert config.validate() == []
    command = config.build_command(Path("a.mp4"), Path("events"), Path("cancel"))
    assert command[command.index("--glossary") + 1] == str(glossary.resolve())


def test_task_report_paths_ignores_unassociated_terminology_report(tmp_path):
    from jp2zh_gui.models import task_report_paths

    srt = tmp_path / "sample.zh-s.srt"
    review = tmp_path / "sample.zh-s.review.json"
    terms = tmp_path / "sample.zh-s.terms.txt"
    srt.write_text("", encoding="utf-8")
    review.write_text('{"review_count": 1, "cues": []}', encoding="utf-8")
    terms.write_text("Terminology review report\n", encoding="utf-8")

    task = GuiTask(tmp_path / "sample.mp4", outputs={"srt": srt})
    assert task_report_paths(task) == (review, None)

    explicit_terms = tmp_path / "custom.terms.txt"
    explicit_terms.write_text("Custom\n", encoding="utf-8")
    task_explicit = GuiTask(tmp_path / "sample.mp4", outputs={"srt": srt, "terms": explicit_terms})
    assert task_report_paths(task_explicit) == (review, explicit_terms)


def test_pending_queue_serialization_skips_completed_and_keeps_missing_videos(tmp_path):
    from jp2zh_gui.models import deserialize_pending_queue, serialize_pending_queue

    v_wait = tmp_path / "wait.mp4"
    v_run = tmp_path / "run.mp4"
    v_fail = tmp_path / "fail.mp4"
    v_done = tmp_path / "done.mp4"
    v_gone = tmp_path / "gone.mp4"
    for p in (v_wait, v_run, v_fail, v_done):
        p.touch()

    tasks = [
        GuiTask(v_wait, status=TaskStatus.WAITING),
        GuiTask(v_run, status=TaskStatus.RUNNING),
        GuiTask(v_fail, status=TaskStatus.FAILED, error="oom"),
        GuiTask(v_done, status=TaskStatus.COMPLETED),
        GuiTask(v_gone, status=TaskStatus.CANCELLED),
    ]
    serialized = serialize_pending_queue(tasks)
    assert [item["status"] for item in serialized] == ["waiting", "waiting", "failed", "cancelled"]

    restored = deserialize_pending_queue(serialized)
    assert [(t.video, t.status, t.error) for t in restored] == [
        (v_wait.resolve(), TaskStatus.WAITING, ""),
        (v_run.resolve(), TaskStatus.WAITING, ""),
        (v_fail.resolve(), TaskStatus.FAILED, "oom"),
        (v_gone.absolute(), TaskStatus.CANCELLED, ""),
    ]
    assert not restored[-1].source_available


def test_gui_config_rejects_invalid_extraction_workers():
    issues = GuiConfig(extraction_workers=3).validate()
    assert [issue.code for issue in issues] == ["extraction_workers_invalid"]
