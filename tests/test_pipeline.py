import json
import threading
import subprocess
import sys
import time
from pathlib import Path

import pytest

from atomic_io import atomic_text_writer
from pipeline_configs import DEFAULT_WHISPERSEG_MODEL
from pipeline_runtime import CancellationToken, EventWriter, GpuMemoryError, PipelineCancelled
from translation_common import write_translation_review
from video_to_zh_srt import (
    JobLog,
    VideoJob,
    asr_manifest_path,
    asr_provenance_matches,
    audio_manifest_path,
    audio_provenance_matches,
    cleanup_intermediate_files,
    effective_cleanup_policy,
    main,
    output_path_for,
    run,
    run_pipeline,
    run_stage_command,
    require_python_module,
    srt_cue_count,
    translation_is_complete,
    translation_provenance_matches,
    validate_job_paths,
    write_asr_provenance,
    write_audio_provenance,
    write_translation_provenance,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_run_pipeline_processes_all_jobs_in_order():
    order = []
    failures = run_pipeline(
        list(range(5)),
        extract=lambda job: None,
        process=lambda job: order.append(job),
        continue_on_error=True,
    )
    assert order == [0, 1, 2, 3, 4]
    assert failures == []


def test_run_pipeline_overlaps_extraction_with_processing():
    # While the first job is being processed, the second job's audio must already
    # be extracting in the background thread (one step ahead).
    extract_of_job1_started = threading.Event()
    seen_overlap = {}

    def extract(job):
        if job == 1:
            extract_of_job1_started.set()

    def process(job):
        if job == 0:
            seen_overlap["during_job0"] = extract_of_job1_started.wait(timeout=2)

    run_pipeline([0, 1, 2], extract, process, continue_on_error=True)
    assert seen_overlap["during_job0"] is True


def test_run_pipeline_bounds_prefetch_depth():
    # Extraction is instant, processing of job 0 is slow. With maxsize=1 the producer
    # can only get one item into the queue plus one more blocked on put(), so while
    # job 0 is still processing it must NOT have extracted all jobs ahead.
    import time

    extracted = []
    snapshot = {}

    def extract(job):
        extracted.append(job)

    def process(job):
        if job == 0:
            time.sleep(0.4)
            snapshot["while_job0"] = list(extracted)

    run_pipeline(list(range(6)), extract, process, continue_on_error=True)
    ahead = snapshot["while_job0"]
    # Prefetch happened (job 1 is ready) but is bounded: not all 6 extracted ahead.
    assert 1 in ahead
    assert len(ahead) <= 3, ahead
    # Everything still gets extracted by the end.
    assert sorted(extracted) == list(range(6))


def test_run_pipeline_continues_after_extraction_error():
    processed = []

    def extract(job):
        if job == 1:
            raise RuntimeError("ffmpeg failed")

    failures = run_pipeline([0, 1, 2], extract, lambda job: processed.append(job), continue_on_error=True)
    assert processed == [0, 2]
    assert [job for job, _ in failures] == [1]


def test_run_pipeline_sends_done_after_extraction_base_exception():
    processed = []

    def extract(_job):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_pipeline([0, 1, 2], extract, lambda job: processed.append(job), continue_on_error=True)

    assert processed == []


def test_run_pipeline_raises_without_continue_on_error():
    def process(job):
        if job == 1:
            raise RuntimeError("gpu stage failed")

    with pytest.raises(RuntimeError):
        run_pipeline([0, 1, 2], lambda job: None, process, continue_on_error=False)


def test_run_pipeline_fail_fast_cancels_inflight_prefetch_and_preserves_error(
    tmp_path, monkeypatch
):
    import video_to_zh_srt as pipeline

    token = CancellationToken()
    prefetch_started = threading.Event()
    prefetch_stopped = threading.Event()

    def fake_run(command, _log, cancel_token):
        partial = Path(command[-1])
        partial.write_bytes(b"partial")
        if partial.name.startswith("1.wav"):
            prefetch_started.set()
            while not cancel_token.is_cancelled():
                time.sleep(0.01)
            prefetch_stopped.set()
            raise PipelineCancelled("prefetch cancelled")

    monkeypatch.setattr(pipeline, "run", fake_run)

    def extract(job):
        pipeline.extract_audio(
            tmp_path / f"{job}.mp4",
            tmp_path / f"{job}.wav",
            cancel_token=token,
        )

    def process(job):
        if job == 0:
            assert prefetch_started.wait(timeout=2)
            raise RuntimeError("GPU stage failed")

    with pytest.raises(RuntimeError, match="GPU stage failed"):
        run_pipeline(
            [0, 1, 2],
            extract,
            process,
            continue_on_error=False,
            cancel_token=token,
        )

    assert token.is_cancelled()
    assert prefetch_stopped.wait(timeout=1)
    assert not (tmp_path / "1.wav.part").exists()
    assert not (tmp_path / "1.wav").exists()


def test_run_pipeline_cancellation_stops_prefetch_without_deadlock():
    token = CancellationToken()
    processed = []

    def process(job):
        processed.append(job)
        token.request()
        token.raise_if_cancelled()

    started = time.monotonic()
    with pytest.raises(PipelineCancelled):
        run_pipeline(
            list(range(20)),
            extract=lambda job: None,
            process=process,
            continue_on_error=True,
            cancel_token=token,
        )

    assert processed == [0]
    assert time.monotonic() - started < 2


def test_run_terminates_a_running_child_when_cancelled():
    token = CancellationToken()
    timer = threading.Timer(0.2, token.request)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(PipelineCancelled):
            run([sys.executable, "-c", "import time; time.sleep(30)"], cancel_token=token)
    finally:
        timer.cancel()

    assert time.monotonic() - started < 3


def test_run_observes_external_cancel_file_while_child_is_running(tmp_path):
    cancel_file = tmp_path / "cancel.requested"
    token = CancellationToken(cancel_file)
    timer = threading.Timer(0.2, cancel_file.touch)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(PipelineCancelled):
            run([sys.executable, "-c", "import time; time.sleep(30)"], cancel_token=token)
    finally:
        timer.cancel()

    assert time.monotonic() - started < 3


def test_extract_audio_removes_partial_file_when_cancelled(tmp_path, monkeypatch):
    import video_to_zh_srt as pipeline

    audio = tmp_path / "sample.wav"
    partial = tmp_path / "sample.wav.part"

    def cancelled_run(command, _log, _cancel_token):
        Path(command[-1]).write_bytes(b"incomplete")
        raise PipelineCancelled("cancelled")

    monkeypatch.setattr(pipeline, "run", cancelled_run)
    with pytest.raises(PipelineCancelled):
        pipeline.extract_audio(
            tmp_path / "sample.mp4",
            audio,
            cancel_token=CancellationToken(),
        )

    assert not partial.exists()
    assert not audio.exists()


def test_atomic_text_writer_keeps_previous_output_when_write_fails(tmp_path):
    final = tmp_path / "result.srt"
    partial = tmp_path / "result.srt.part"
    final.write_text("previous", encoding="utf-8")
    with pytest.raises(RuntimeError):
        with atomic_text_writer(final) as output:
            output.write("broken")
            raise RuntimeError("interrupted")

    assert final.read_text(encoding="utf-8") == "previous"
    assert not partial.exists()


def test_run_stage_command_emits_completed_event_sequence(tmp_path):
    event_path = tmp_path / "events.jsonl"
    log = JobLog(tmp_path / "pipeline.log")
    try:
        with EventWriter(event_path) as events:
            run_stage_command(
                "asr",
                [sys.executable, "-c", "print('ok')"],
                log,
                events,
                CancellationToken(),
                tmp_path / "sample.mp4",
                1,
                2,
            )
    finally:
        log.close()

    payloads = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert [payload["event"] for payload in payloads] == ["stage_started", "stage_completed"]
    assert all(payload["stage"] == "asr" for payload in payloads)
    assert all(payload["stage_index"] == 2 and payload["stage_total"] == 6 for payload in payloads)
    assert all(payload["job_index"] == 1 and payload["job_total"] == 2 for payload in payloads)


def test_run_stage_command_converts_child_output_to_progress_events(tmp_path):
    event_path = tmp_path / "events.jsonl"
    log = JobLog(tmp_path / "pipeline.log")
    command = [
        sys.executable,
        "-c",
        "print('anime ASR: clips=10', flush=True); "
        "print('[anime-gen] 5/10 elapsed=1s eta=1s', flush=True); "
        "print('[anime-align] 4/8 elapsed=1s collapsed=0', flush=True)",
    ]
    try:
        with EventWriter(event_path) as events:
            run_stage_command(
                "asr",
                command,
                log,
                events,
                CancellationToken(),
                tmp_path / "sample.mp4",
                1,
                1,
            )
    finally:
        log.close()

    payloads = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    progress = [payload for payload in payloads if payload["event"] == "stage_progress"]
    assert [payload["status"] for payload in progress] == [
        "正在加载 Anime 模型",
        "正在进行 Anime 识别（5/10）",
        "正在进行强制对齐（4/8）",
    ]
    assert progress[1]["progress"] == pytest.approx(0.425)
    assert progress[2]["progress"] == pytest.approx(0.835)


def test_translate_progress_does_not_depend_on_command_argument_order(tmp_path):
    event_path = tmp_path / "events.jsonl"
    log = JobLog(tmp_path / "pipeline.log")
    command = [
        sys.executable,
        "-c",
        "print('1: First', flush=True); print('2: Second', flush=True)",
        "an-unrelated-extra-argument",
    ]
    try:
        with EventWriter(event_path) as events:
            run_stage_command(
                "translate",
                command,
                log,
                events,
                CancellationToken(),
                tmp_path / "sample.mp4",
                1,
                1,
                progress_total=2,
            )
    finally:
        log.close()

    payloads = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    progress = [payload for payload in payloads if payload["event"] == "stage_progress"]
    assert [payload["status_args"]["current"] for payload in progress] == [1, 2]
    assert progress[-1]["progress"] == 1.0


def test_run_stage_command_emits_failed_event(tmp_path):
    event_path = tmp_path / "events.jsonl"
    log = JobLog(tmp_path / "pipeline.log")
    try:
        with EventWriter(event_path) as events:
            with pytest.raises(subprocess.CalledProcessError):
                run_stage_command(
                    "translate",
                    [sys.executable, "-c", "raise SystemExit(4)"],
                    log,
                    events,
                    CancellationToken(),
                    tmp_path / "sample.mp4",
                    1,
                    1,
                )
    finally:
        log.close()

    payloads = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert [payload["event"] for payload in payloads] == ["stage_started", "stage_failed"]
    assert payloads[-1]["stage"] == "translate"
    assert "returned non-zero exit status 4" in payloads[-1]["error"]


def test_failed_child_reports_gpu_allocation_error(tmp_path):
    log = JobLog(tmp_path / "pipeline.log")
    try:
        with pytest.raises(GpuMemoryError, match="CUDA out of memory"):
            run([sys.executable, "-c", "raise RuntimeError('CUDA out of memory')"], log)
    finally:
        log.close()


def test_run_stage_command_emits_cancelled_event(tmp_path):
    event_path = tmp_path / "events.jsonl"
    log = JobLog(tmp_path / "pipeline.log")
    token = CancellationToken()
    token.request()
    try:
        with EventWriter(event_path) as events:
            with pytest.raises(PipelineCancelled):
                run_stage_command(
                    "quality",
                    [sys.executable, "-c", "pass"],
                    log,
                    events,
                    token,
                    tmp_path / "sample.mp4",
                    1,
                    1,
                )
    finally:
        log.close()

    payloads = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert [payload["event"] for payload in payloads] == ["stage_started", "stage_cancelled"]


def test_process_video_stages_emits_skips_for_resumed_and_disabled_stages(tmp_path, monkeypatch):
    import argparse
    import video_to_zh_srt as pipeline

    video = tmp_path / "sample.mp4"
    job_dir = tmp_path / "work"
    job_dir.mkdir()
    audio = job_dir / "sample.wav"
    audio.write_bytes(b"audio")
    video.write_bytes(b"video")
    output = tmp_path / "sample.zh.srt"
    ja_srt = job_dir / "sample.ja.srt"
    ja_srt.write_text(SRT_TWO_CUES, encoding="utf-8")
    output.write_text(SRT_TWO_CUES, encoding="utf-8")
    qwen_model = tmp_path / "qwen-model.bin"
    aligner_model = tmp_path / "aligner-model.bin"
    translate_model = tmp_path / "translate-model.gguf"
    for model in (qwen_model, aligner_model, translate_model):
        model.write_bytes(b"model")
    monkeypatch.setattr(pipeline, "QWEN_ASR_MODEL", qwen_model)
    monkeypatch.setattr(pipeline, "QWEN_ALIGNER_MODEL", aligner_model)
    monkeypatch.setattr(pipeline, "GALTRANSL_MODEL", translate_model)
    monkeypatch.setattr(pipeline, "build_qwen_command", lambda *_args: ["unused-asr"])
    monkeypatch.setattr(pipeline, "build_translate_command", lambda *_args: ["unused-translate"])

    args = argparse.Namespace(
        asr="qwen",
        translator="galtransl",
        target_language="zh-Hans",
        resume=True,
        bilingual=False,
        quality_report=False,
        skip_quality_report=False,
        delete_audio=False,
        no_copy_to_video_dir=True,
        display_wrap_max_chars=0,
    )
    ja_meta = ja_srt.with_suffix(".srt.meta.json")
    ja_meta.write_text("{}", encoding="utf-8")
    write_asr_provenance(asr_manifest_path(ja_srt), args, audio, ja_srt, ja_meta)
    write_translation_review(output, [])
    write_translation_provenance(
        job_dir / "sample.zh-Hans.translation.json", args, ja_srt, output
    )
    event_path = tmp_path / "events.jsonl"
    log = JobLog(job_dir / "pipeline.log")
    try:
        with EventWriter(event_path) as events:
            pipeline.process_video_stages(
                args,
                video,
                output,
                job_dir,
                audio,
                log,
                events=events,
                cancel_token=CancellationToken(),
                job_index=2,
                job_total=3,
            )
    finally:
        log.close()

    payloads = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert [e["status_key"] for e in payloads if e["event"] == "job_progress"] == ["verify_outputs"]
    skipped = [(p["stage"], p["reason"]) for p in payloads if p["event"] == "stage_skipped"]
    assert skipped == [
        ("asr", "resume"),
        ("translate", "resume"),
        ("ass", "disabled"),
        ("quality", "disabled"),
        ("cleanup", "keep_all"),
    ]
    assert len(payloads) == len(skipped) + 1
    assert all(payload["job_index"] == 2 and payload["job_total"] == 3 for payload in payloads)


SRT_TWO_CUES = """1
00:00:01,000 --> 00:00:02,000
こんにちは

2
00:00:03,000 --> 00:00:04,000
さようなら
"""


def test_srt_cue_count(tmp_path):
    srt = tmp_path / "a.srt"
    srt.write_text(SRT_TWO_CUES, encoding="utf-8")
    assert srt_cue_count(srt) == 2
    assert srt_cue_count(tmp_path / "missing.srt") == -1


def test_translation_is_complete_requires_matching_cue_counts(tmp_path):
    ja = tmp_path / "a.ja.srt"
    zh = tmp_path / "a.zh.srt"
    ja.write_text(SRT_TWO_CUES, encoding="utf-8")

    # Missing or empty translation: not complete.
    assert not translation_is_complete(zh, ja)
    zh.write_text("", encoding="utf-8")
    assert not translation_is_complete(zh, ja)

    # A crash mid-translation leaves fewer cues than the source: not complete.
    zh.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
    assert not translation_is_complete(zh, ja)

    # One cue per source cue: complete.
    zh.write_text(SRT_TWO_CUES.replace("こんにちは", "你好").replace("さようなら", "再见"), encoding="utf-8")
    assert translation_is_complete(zh, ja)


def test_translation_provenance_rejects_target_or_backend_change(tmp_path):
    import argparse

    path = tmp_path / "translation.json"
    args = argparse.Namespace(
        translator="galtransl", target_language="zh-Hans", context_size=6,
        translate_batch_size=8, lead_out_seconds=0.5, min_display_seconds=1.5,
    )
    write_translation_provenance(path, args)
    assert translation_provenance_matches(path, args)
    args.target_language = "zh-Hant"
    assert not translation_provenance_matches(path, args)
    args.target_language = "zh-Hans"
    args.translator = "sakura"
    assert not translation_provenance_matches(path, args)


def test_translation_provenance_rejects_same_cue_count_with_changed_source(tmp_path):
    import argparse

    path = tmp_path / "translation.json"
    ja = tmp_path / "sample.ja.srt"
    output = tmp_path / "sample.zh-s.srt"
    ja.write_text(SRT_TWO_CUES, encoding="utf-8")
    output.write_text(SRT_TWO_CUES, encoding="utf-8")
    args = argparse.Namespace(
        translator="galtransl",
        target_language="zh-Hans",
        context_size=6,
        translate_batch_size=8,
        lead_out_seconds=0.5,
        min_display_seconds=1.5,
    )
    write_translation_provenance(path, args, ja, output)
    assert translation_provenance_matches(path, args, ja, output)

    ja.write_text(SRT_TWO_CUES.replace("こんにちは", "こんばんは"), encoding="utf-8")
    assert srt_cue_count(ja) == 2
    assert not translation_provenance_matches(path, args, ja, output)


@pytest.mark.parametrize("translator,old_schema", [
    ("galtransl", "galtransl-v3-project-1"),
    ("galtransl", "galtransl-v3-project-2"),
    ("galtransl", "galtransl-v3-project-3"),
    ("galtransl", "galtransl-v3-project-4"),
    ("sakura", "sakura-v1-project-1"),
    ("sakura", "sakura-v1-project-2"),
    ("sakura", "sakura-v1-project-3"),
    ("sakura", "sakura-v1-project-4"),
    ("sugoi", "sugoi-numbered-batch-1"),
    ("sugoi", "sugoi-numbered-batch-2"),
])
def test_translation_resume_rejects_pre_fix_processing(tmp_path, translator, old_schema):
    import argparse

    path = tmp_path / "translation.json"
    args = argparse.Namespace(translator=translator, target_language="en" if translator == "sugoi" else "zh-Hans")
    write_translation_provenance(path, args)
    assert translation_provenance_matches(path, args)
    payload = json.loads(path.read_text())
    payload["translator_prompt_schema"] = old_schema
    path.write_text(json.dumps(payload))
    assert not translation_provenance_matches(path, args)


def test_translation_failure_emits_failure_and_removes_success_manifest(tmp_path, monkeypatch):
    import argparse
    import video_to_zh_srt as pipeline

    video, audio, output = (tmp_path / name for name in ("sample.mp4", "sample.wav", "out.srt"))
    ja = tmp_path / "sample.ja.srt"
    ja.write_text(SRT_TWO_CUES, encoding="utf-8")
    output.write_text("previous complete output", encoding="utf-8")
    manifest = tmp_path / "sample.zh-Hans.translation.json"
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pipeline, "build_qwen_command", lambda *args: ["asr"])
    monkeypatch.setattr(pipeline, "asr_provenance_matches", lambda *args: True)
    monkeypatch.setattr(pipeline, "build_translate_command", lambda *args: ["translate"])
    def fail(*args):
        raise RuntimeError("model execution failed")
    monkeypatch.setattr(pipeline, "run", fail)
    args = argparse.Namespace(resume=True, target_language="zh-Hans")
    events_path = tmp_path / "events.jsonl"
    log = JobLog(tmp_path / "pipeline.log")
    try:
        with EventWriter(events_path) as events, pytest.raises(RuntimeError, match="model execution"):
            pipeline.process_video_stages(args, video, output, tmp_path, audio, log, events=events)
    finally:
        log.close()
    assert not manifest.exists()
    assert output.read_text(encoding="utf-8") == "previous complete output"
    events = [json.loads(line) for line in events_path.read_text().splitlines()]
    assert events[-1]["event"] == "stage_failed"
    assert events[-1]["stage"] == "translate" and "model execution" in events[-1]["error"]


@pytest.mark.parametrize("target", ["zh-Hans", "zh-Hant"])
def test_translation_review_finishes_ass_keeps_intermediates_and_disables_cache(tmp_path, monkeypatch, target):
    import argparse
    import video_to_zh_srt as pipeline
    from translation_common import translation_review_path

    video, audio, output = (tmp_path / name for name in ("sample.mp4", "sample.wav", "out.srt"))
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    ja = tmp_path / "sample.ja.srt"
    ja.write_text(SRT_TWO_CUES, encoding="utf-8")
    intermediate = tmp_path / "sample.zh-s.srt" if target == "zh-Hant" else output
    monkeypatch.setattr(pipeline, "build_qwen_command", lambda *args: ["asr"])
    monkeypatch.setattr(pipeline, "asr_provenance_matches", lambda *args: True)
    monkeypatch.setattr(pipeline, "build_translate_command", lambda *args: ["translate"])
    monkeypatch.setattr(pipeline, "build_bilingual_command", lambda *args: ["ass"])
    def run(command, log, *args):
        if command[0] == "translate":
            intermediate.write_text(SRT_TWO_CUES, encoding="utf-8")
            translation_review_path(intermediate).write_text(json.dumps({"schema": 1, "review_count": 1,
                                                                        "cues": [{"id": "1"}]}))
        elif str(pipeline.OPENCC_SCRIPT) in command:
            output.write_text(intermediate.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            output.with_suffix(".ass").write_text("ASS", encoding="utf-8")
    monkeypatch.setattr(pipeline, "run", run)
    args = argparse.Namespace(resume=True, translator="galtransl", target_language=target,
                              bilingual=True, quality_report=False, no_copy_to_video_dir=True,
                              cleanup_policy="final_only", delete_audio=False)
    events_path = tmp_path / "events.jsonl"
    log = JobLog(tmp_path / "pipeline.log")
    try:
        with EventWriter(events_path) as events:
            pipeline.process_video_stages(args, video, output, tmp_path, audio, log, events=events)
    finally:
        log.close()
    assert output.exists() and output.with_suffix(".ass").exists()
    assert json.loads(translation_review_path(output).read_text())["review_count"] == 1
    assert not (tmp_path / f"sample.{target}.translation.json").exists()
    assert audio.exists() and ja.exists()
    payloads = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert any(p["event"] == "stage_warning" and p["review_count"] == 1 for p in payloads)
    assert not any(p["event"] == "stage_failed" for p in payloads)


@pytest.mark.parametrize("target", ["zh-Hans", "zh-Hant"])
def test_pipeline_associates_only_current_or_verified_resumed_terms_report(tmp_path, monkeypatch, target):
    import argparse
    import video_to_zh_srt as pipeline

    video, audio, output = (tmp_path / name for name in ("sample.mp4", "sample.wav", "out.srt"))
    translated = tmp_path / "sample.zh-s.srt" if target == "zh-Hant" else output
    terms = translated.with_suffix(".terms.txt")
    terms.write_text("Old report", encoding="utf-8")
    (tmp_path / "sample.ja.srt").write_text(SRT_TWO_CUES, encoding="utf-8")
    args = argparse.Namespace(resume=True, translator="galtransl", target_language=target,
                              bilingual=False, quality_report=False, no_copy_to_video_dir=True,
                              cleanup_policy="keep_all", no_glossary=True)
    monkeypatch.setattr(pipeline, "build_qwen_command", lambda *_: ["asr"])
    monkeypatch.setattr(pipeline, "asr_provenance_matches", lambda *_: True)
    monkeypatch.setattr(pipeline, "build_translate_command", lambda *_: ["translate"])
    calls = []

    def run(command, *_):
        if command[0] == "translate":
            calls.append("translate")
            translated.write_text(SRT_TWO_CUES, encoding="utf-8")
            write_translation_review(translated, [])
            if not args.no_glossary:
                report_path = Path(command[command.index("--terms-report") + 1])
                report_path.write_text("New report", encoding="utf-8")
        elif str(pipeline.OPENCC_SCRIPT) in command:
            output.write_text(translated.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            pytest.fail(f"Unexpected command: {command}")

    monkeypatch.setattr(pipeline, "run", run)
    log = JobLog(tmp_path / "pipeline.log")
    try:
        assert pipeline.process_video_stages(args, video, output, tmp_path, audio, log) is None
        assert terms.read_text(encoding="utf-8") == "Old report"
        assert pipeline.process_video_stages(args, video, output, tmp_path, audio, log) is None
        args.no_glossary = False
        assert pipeline.process_video_stages(args, video, output, tmp_path, audio, log) == terms
        assert terms.read_text(encoding="utf-8") == "New report"
        assert pipeline.process_video_stages(args, video, output, tmp_path, audio, log) == terms
        terms.write_text("Replaced report", encoding="utf-8")
        assert pipeline.process_video_stages(args, video, output, tmp_path, audio, log) is None
    finally:
        log.close()
    assert calls == ["translate", "translate"]


def test_audio_provenance_rejects_replaced_input_or_audio(tmp_path):
    video = tmp_path / "sample.mp4"
    audio = tmp_path / "sample.wav"
    manifest = audio_manifest_path(audio)
    video.write_bytes(b"video-v1")
    audio.write_bytes(b"audio-v1")
    write_audio_provenance(manifest, video, audio)
    assert audio_provenance_matches(manifest, video, audio)

    video.write_bytes(b"video-v2-longer")
    assert not audio_provenance_matches(manifest, video, audio)
    video.write_bytes(b"video-v1")
    write_audio_provenance(manifest, video, audio)
    audio.write_bytes(b"audio-v2")
    assert not audio_provenance_matches(manifest, video, audio)


def test_asr_provenance_rejects_config_change(tmp_path, monkeypatch):
    import argparse
    import video_to_zh_srt as pipeline

    audio = tmp_path / "sample.wav"
    ja = tmp_path / "sample.ja.srt"
    meta = tmp_path / "sample.ja.srt.meta.json"
    manifest = asr_manifest_path(ja)
    qwen_model = tmp_path / "qwen-model.bin"
    aligner_model = tmp_path / "aligner-model.bin"
    for path, data in (
        (audio, b"audio"),
        (ja, b"subtitle"),
        (meta, b"{}"),
        (qwen_model, b"qwen"),
        (aligner_model, b"aligner"),
    ):
        path.write_bytes(data)
    monkeypatch.setattr(pipeline, "QWEN_ASR_MODEL", qwen_model)
    monkeypatch.setattr(pipeline, "QWEN_ALIGNER_MODEL", aligner_model)
    args = argparse.Namespace(asr="qwen", language="ja", min_cue_seconds=0.3)
    write_asr_provenance(manifest, args, audio, ja, meta)
    assert asr_provenance_matches(manifest, args, audio, ja, meta)

    old_payload = json.loads(manifest.read_text())
    old_payload["processing_schema"] = "asr-scene-timestamps-7"
    manifest.write_text(json.dumps(old_payload))
    assert not asr_provenance_matches(manifest, args, audio, ja, meta)
    old_payload.pop("processing_schema")
    manifest.write_text(json.dumps(old_payload))
    assert not asr_provenance_matches(manifest, args, audio, ja, meta)
    write_asr_provenance(manifest, args, audio, ja, meta)

    args.qwen_batch_size = 8
    assert not asr_provenance_matches(manifest, args, audio, ja, meta)
    args.qwen_batch_size = 24
    qwen_model.write_bytes(b"changed-qwen-model")
    assert not asr_provenance_matches(manifest, args, audio, ja, meta)


@pytest.mark.parametrize("backend", ["anime", "qwen"])
def test_asr_resume_rejects_replaced_vad_and_legacy_manifest(tmp_path, monkeypatch, backend):
    import argparse
    import video_to_zh_srt as pipeline

    paths = {key: tmp_path / key for key in ("audio", "ja", "meta", "text", "aligner", "vad")}
    for key, path in paths.items():
        path.write_bytes(key.encode())
    monkeypatch.setattr(pipeline, "QWEN_ASR_MODEL", paths["text"])
    monkeypatch.setattr(pipeline, "QWEN_ALIGNER_MODEL", paths["aligner"])
    args = argparse.Namespace(asr=backend, **{
        f"{backend}_whisperseg_model": str(paths["vad"]),
        f"{backend}_text_model": str(paths["text"]),
    })
    manifest = tmp_path / "asr.json"
    write_asr_provenance(manifest, args, paths["audio"], paths["ja"], paths["meta"])
    assert asr_provenance_matches(manifest, args, paths["audio"], paths["ja"], paths["meta"])
    legacy = json.loads(manifest.read_text())
    legacy["models"].pop("whisperseg")
    manifest.write_text(json.dumps(legacy))
    assert not asr_provenance_matches(manifest, args, paths["audio"], paths["ja"], paths["meta"])
    write_asr_provenance(manifest, args, paths["audio"], paths["ja"], paths["meta"])
    paths["vad"].write_bytes(b"replacement VAD weights")
    assert not asr_provenance_matches(manifest, args, paths["audio"], paths["ja"], paths["meta"])
    setattr(args, f"{backend}_vad_chunks", False)
    write_asr_provenance(manifest, args, paths["audio"], paths["ja"], paths["meta"])
    paths["vad"].write_bytes(b"unused weights must not invalidate fixed chunks")
    assert asr_provenance_matches(manifest, args, paths["audio"], paths["ja"], paths["meta"])


def test_sugoi_provenance_normalizes_batch_zero_and_ignores_context(tmp_path):
    import argparse

    path = tmp_path / "translation.json"
    args = argparse.Namespace(
        translator="sugoi", target_language="en", context_size=None,
        translate_batch_size=0, display_wrap_max_chars=None,
        lead_out_seconds=0.5, min_display_seconds=1.5,
    )
    write_translation_provenance(path, args)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["context_size"] is None
    assert stored["translate_batch_size"] == 1


def test_top_level_rejects_context_for_sugoi():
    import argparse

    from video_to_zh_srt import validate_runtime_args

    args = argparse.Namespace(
        translator="sugoi", target_language="en", context_size=6, asr="anime"
    )
    with pytest.raises(SystemExit, match="not supported by the Sugoi"):
        validate_runtime_args(args)


def test_top_level_rejects_invalid_asr_numeric_before_file_probes(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "video_to_zh_srt.py",
            "missing-input.mp4",
            "--asr",
            "qwen",
            "--qwen-batch-size",
            "0",
        ],
    )

    with pytest.raises(SystemExit, match=r"--qwen-batch-size must be greater than 0"):
        main()


def test_opencc_dependency_probe_has_actionable_error(monkeypatch):
    def missing(_module):
        raise ImportError("not installed")

    monkeypatch.setattr("video_to_zh_srt.importlib.import_module", missing)
    with pytest.raises(SystemExit, match=r"Missing OpenCC Python package \(opencc\)"):
        require_python_module("opencc", "OpenCC")


@pytest.mark.parametrize(
    ("policy", "remaining"),
    [
        (
            "keep_all",
            {
                "sample.wav",
                "sample.wav.manifest.json",
                "sample.ja.srt",
                "sample.ja.srt.meta.json",
                "sample.ja.srt.manifest.json",
                "pipeline.log",
                "sample.quality.txt",
            },
        ),
        (
            "delete_audio",
            {
                "sample.ja.srt",
                "sample.ja.srt.meta.json",
                "sample.ja.srt.manifest.json",
                "pipeline.log",
                "sample.quality.txt",
            },
        ),
        ("final_only", {"pipeline.log", "sample.quality.txt"}),
    ],
)
def test_cleanup_intermediate_files_deletes_only_known_files(tmp_path, policy, remaining):
    audio = tmp_path / "sample.wav"
    ja_srt = tmp_path / "sample.ja.srt"
    for name in (
        "sample.wav",
        "sample.wav.manifest.json",
        "sample.ja.srt",
        "sample.ja.srt.meta.json",
        "sample.ja.srt.manifest.json",
        "pipeline.log",
        "sample.quality.txt",
    ):
        (tmp_path / name).write_text("x", encoding="utf-8")

    cleanup_intermediate_files(policy, audio, ja_srt)

    assert {path.name for path in tmp_path.iterdir()} == remaining


def test_effective_cleanup_policy_preserves_delete_audio_compatibility():
    import argparse

    assert effective_cleanup_policy(argparse.Namespace(cleanup_policy=None, delete_audio=False)) == "keep_all"
    assert effective_cleanup_policy(argparse.Namespace(cleanup_policy=None, delete_audio=True)) == "delete_audio"
    assert effective_cleanup_policy(argparse.Namespace(cleanup_policy="final_only", delete_audio=False)) == "final_only"
    with pytest.raises(SystemExit, match="conflicts"):
        effective_cleanup_policy(argparse.Namespace(cleanup_policy="final_only", delete_audio=True))


def test_output_path_for_includes_relative_parent_when_present(tmp_path):
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "outputs"
    input_dir.mkdir()
    video = input_dir / "set-a" / "sample.mp4"

    assert output_path_for(video, input_dir, output_dir, recursive=False) == (output_dir / "set-a__sample.zh-s.srt").resolve()


def test_output_path_for_keeps_flat_directory_names(tmp_path):
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "outputs"
    input_dir.mkdir()
    video = input_dir / "sample.mp4"

    assert output_path_for(video, input_dir, output_dir, recursive=False) == (output_dir / "sample.zh-s.srt").resolve()


def test_validate_job_paths_rejects_non_srt_explicit_output(tmp_path):
    import argparse

    video = tmp_path / "sample.mp4"
    job = VideoJob(1, video, tmp_path / "output.txt", tmp_path / "work", tmp_path / "work" / "sample.wav")
    args = argparse.Namespace(target_language="zh-Hans", bilingual=False, no_copy_to_video_dir=True)

    with pytest.raises(SystemExit, match=r"--output must use the \.srt extension"):
        validate_job_paths([job], args, explicit_output=True)


def test_validate_job_paths_rejects_output_equal_to_input_video(tmp_path):
    import argparse

    video = tmp_path / "sample.mp4"
    job = VideoJob(1, video, video, tmp_path / "work", tmp_path / "work" / "sample.wav")
    args = argparse.Namespace(target_language="zh-Hans", bilingual=False, no_copy_to_video_dir=True)

    with pytest.raises(SystemExit, match="input video and output SRT"):
        validate_job_paths([job], args)


def test_validate_job_paths_rejects_output_collision_with_intermediate(tmp_path):
    import argparse

    video = tmp_path / "sample.mp4"
    work = tmp_path / "work"
    job = VideoJob(1, video, work / "sample.ja.srt", work, work / "sample.wav")
    args = argparse.Namespace(target_language="zh-Hans", bilingual=False, no_copy_to_video_dir=True)

    with pytest.raises(SystemExit, match="output SRT and Japanese SRT"):
        validate_job_paths([job], args, explicit_output=True)


def test_validate_job_paths_uses_windows_case_insensitive_comparison(tmp_path):
    import argparse

    video = tmp_path / "sample.mp4"
    work = tmp_path / "work"
    job = VideoJob(1, video, work / "SAMPLE.JA.SRT", work, work / "sample.wav")
    args = argparse.Namespace(target_language="zh-Hans", bilingual=False, no_copy_to_video_dir=True)

    with pytest.raises(SystemExit, match="collision"):
        validate_job_paths([job], args, explicit_output=True, case_insensitive=True)


@pytest.mark.parametrize("control", ["event_log", "cancel_file"])
@pytest.mark.parametrize("target", ["video", "output", "audio", "manifest", "terms"])
def test_control_paths_cannot_alias_job_files(tmp_path, control, target):
    import argparse

    video = tmp_path / "sample.mp4"
    video.write_bytes(b"original video")
    work = tmp_path / "work"
    output = tmp_path / "sample.zh-s.srt"
    job = VideoJob(1, video, output, work, work / "sample.wav")
    targets = {"video": video, "output": output, "audio": job.audio,
               "manifest": audio_manifest_path(job.audio), "terms": output.with_suffix(".terms.txt")}
    args = argparse.Namespace(bilingual=False, no_copy_to_video_dir=True, **{control: targets[target]})
    with pytest.raises(SystemExit, match="collision"):
        validate_job_paths([job], args)
    assert video.read_bytes() == b"original video"


def test_control_paths_reject_windows_case_alias_and_each_other(tmp_path):
    import argparse

    video = tmp_path / "sample.mp4"
    job = VideoJob(1, video, tmp_path / "out.srt", tmp_path / "work", tmp_path / "work/sample.wav")
    args = argparse.Namespace(bilingual=False, no_copy_to_video_dir=True, event_log=tmp_path / "SAMPLE.MP4")
    with pytest.raises(SystemExit, match="collision"):
        validate_job_paths([job], args, case_insensitive=True)
    args.event_log = tmp_path / "events.jsonl"
    args.cancel_file = args.event_log
    with pytest.raises(SystemExit, match="collision"):
        validate_job_paths([job], args)


@pytest.mark.parametrize(
    ("target_language", "expected"),
    (("zh-Hans", "sample.zh-s.srt"), ("zh-Hant", "sample.zh-t.srt"), ("en", "sample.en.srt")),
)
def test_output_path_for_uses_target_language_suffix(tmp_path, target_language, expected):
    video = tmp_path / "sample.mp4"
    assert output_path_for(video, video, tmp_path / "out", False, target_language) == (tmp_path / "out" / expected).resolve()


def test_english_print_config_uses_arial_target_font(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["video_to_zh_srt.py", "unused.mp4", "--target-language", "en", "--translator", "sugoi", "--print-config"],
    )
    main()
    assert 'bilingual_font = "Arial"' in capsys.readouterr().out


def test_build_qwen_command_survives_unexposed_config_fields(tmp_path):
    """Regression: the orchestrator must not crash when QwenAsrConfig has a field with
    no matching --qwen-<field> flag. config_from_prefixed falls back to the dataclass
    default instead of raising AttributeError (which previously took down the pipeline)."""
    import argparse

    from video_to_zh_srt import build_qwen_command

    # Namespace with only the override sources present — every qwen_<field> is
    # absent, exactly the situation for the newly added text_backend/vad_backend/etc.
    ns = argparse.Namespace(language="ja", min_cue_seconds=0.3, asr="qwen")
    cmd = build_qwen_command(ns, tmp_path / "audio.wav", tmp_path / "out.ja.srt")

    assert str(tmp_path / "audio.wav") in cmd
    assert "--text-backend" in cmd          # unexposed field serialized from its default
    assert cmd[cmd.index("--text-backend") + 1] == "qwen"  # --asr qwen stays on qwen
    assert cmd[cmd.index("--timestamp-mode") + 1] == "aligner_fallback"
    assert cmd[cmd.index("--vad-backend") + 1] == "whisperseg"
    assert cmd[cmd.index("--scene-backend") + 1] == "semantic"
    assert cmd[cmd.index("--max-new-tokens") + 1] == "4096"
    assert cmd[cmd.index("--repetition-penalty") + 1] == "1.1"
    assert cmd[cmd.index("--max-tokens-per-second") + 1] == "20.0"
    assert cmd[cmd.index("--min-tokens-floor") + 1] == "256"
    assert cmd[cmd.index("--whisperseg-context-mode") + 1] == "none"
    assert cmd[cmd.index("--whisperseg-context-merge-gap") + 1] == "1.0"
    assert cmd[cmd.index("--whisperseg-context-target-seconds") + 1] == "10.0"
    assert cmd[cmd.index("--whisperseg-context-after-target-gap") + 1] == "0.2"
    assert cmd[cmd.index("--whisperseg-context-hard-max-seconds") + 1] == "15.0"


def test_top_level_rejects_qwen_vad_only_with_context_merge():
    import argparse

    from video_to_zh_srt import validate_runtime_args

    ns = argparse.Namespace(
        language="ja",
        min_cue_seconds=0.3,
        asr="qwen",
        qwen_timestamp_mode="vad_only",
        qwen_vad_backend="whisperseg",
        qwen_whisperseg_context_mode="merge",
    )

    with pytest.raises(SystemExit, match="Qwen vad_only cannot be combined"):
        validate_runtime_args(ns)


def test_top_level_allows_qwen_vad_only_with_context_none():
    import argparse

    from video_to_zh_srt import validate_runtime_args

    ns = argparse.Namespace(
        language="ja",
        min_cue_seconds=0.3,
        asr="qwen",
        qwen_timestamp_mode="vad_only",
        qwen_vad_backend="whisperseg",
        qwen_whisperseg_context_mode="none",
    )

    validate_runtime_args(ns)


def test_build_qwen_command_can_override_qwen_framing(tmp_path):
    import argparse

    from video_to_zh_srt import build_qwen_command

    ns = argparse.Namespace(
        language="ja",
        min_cue_seconds=0.3,
        asr="qwen",
        qwen_vad_backend="whisperseg",
        qwen_whisperseg_max_group=7.0,
        qwen_whisperseg_chunk_threshold=0.8,
        qwen_whisperseg_context_mode="merge",
        qwen_whisperseg_context_merge_gap=1.25,
        qwen_whisperseg_context_target_seconds=18.0,
        qwen_whisperseg_context_hard_max_seconds=36.0,
        qwen_scene_backend="semantic",
        qwen_scene_max_seconds=36.0,
    )
    cmd = build_qwen_command(ns, tmp_path / "audio.wav", tmp_path / "out.ja.srt")

    assert cmd[cmd.index("--text-backend") + 1] == "qwen"
    assert cmd[cmd.index("--vad-backend") + 1] == "whisperseg"
    assert cmd[cmd.index("--whisperseg-max-group") + 1] == "7.0"
    assert cmd[cmd.index("--whisperseg-chunk-threshold") + 1] == "0.8"
    assert cmd[cmd.index("--whisperseg-context-mode") + 1] == "merge"
    assert cmd[cmd.index("--whisperseg-context-merge-gap") + 1] == "1.25"
    assert cmd[cmd.index("--whisperseg-context-target-seconds") + 1] == "18.0"
    assert cmd[cmd.index("--whisperseg-context-hard-max-seconds") + 1] == "36.0"
    assert cmd[cmd.index("--scene-backend") + 1] == "semantic"
    assert cmd[cmd.index("--scene-max-seconds") + 1] == "36.0"


def test_build_qwen_command_asr_anime_selects_anime_backend(tmp_path):
    """--asr anime runs the shared qwen sub-script with text_backend=anime."""
    import argparse

    from video_to_zh_srt import build_qwen_command

    ns = argparse.Namespace(language="ja", min_cue_seconds=0.3, asr="anime")
    cmd = build_qwen_command(ns, tmp_path / "audio.wav", tmp_path / "out.ja.srt")

    assert cmd[cmd.index("--text-backend") + 1] == "anime"
    # anime defaults reach the shared sub-script through AnimeAsrConfig serialization
    assert cmd[cmd.index("--vad-backend") + 1] == "whisperseg"
    assert cmd[cmd.index("--timestamp-mode") + 1] == "aligner_fallback"
    assert cmd[cmd.index("--scene-backend") + 1] == "semantic"
    assert cmd[cmd.index("--whisperseg-chunk-threshold") + 1] == "0.5"


def test_build_qwen_command_asr_anime_uses_anime_prefixed_overrides(tmp_path):
    import argparse

    from video_to_zh_srt import build_qwen_command

    ns = argparse.Namespace(
        language="ja",
        min_cue_seconds=0.3,
        asr="anime",
        anime_batch_size=7,
        anime_text_batch_size=3,
        anime_timestamp_mode="aligner_fallback",
        anime_scene_backend="none",
        anime_whisperseg_chunk_threshold=0.75,
    )
    cmd = build_qwen_command(ns, tmp_path / "audio.wav", tmp_path / "out.ja.srt")

    assert cmd[cmd.index("--text-backend") + 1] == "anime"
    assert cmd[cmd.index("--batch-size") + 1] == "7"
    assert cmd[cmd.index("--text-batch-size") + 1] == "3"
    assert cmd[cmd.index("--timestamp-mode") + 1] == "aligner_fallback"
    assert cmd[cmd.index("--scene-backend") + 1] == "none"
    assert cmd[cmd.index("--whisperseg-chunk-threshold") + 1] == "0.75"


def test_build_qwen_command_asr_anime_legacy_alias_yields_to_anime_prefix(tmp_path):
    import argparse

    from cli_config import add_prefixed_dataclass_arguments
    from pipeline_configs import AnimeAsrConfig
    from video_to_zh_srt import ANIME_PREFIX_SKIP, build_qwen_command

    parser = argparse.ArgumentParser()
    parser.add_argument("--qwen-timestamp-mode", choices=("aligner_fallback", "aligner_only", "vad_only"), default=None)
    parser.add_argument("--asr", default="anime")
    parser.add_argument("--language", default="ja")
    parser.add_argument("--min-cue-seconds", type=float, default=0.3)
    add_prefixed_dataclass_arguments(
        parser,
        AnimeAsrConfig,
        "anime_",
        skip=ANIME_PREFIX_SKIP,
        default_none=True,
    )

    legacy = parser.parse_args(["--qwen-timestamp-mode", "aligner_fallback"])
    cmd = build_qwen_command(legacy, tmp_path / "audio.wav", tmp_path / "out.ja.srt")
    assert cmd[cmd.index("--timestamp-mode") + 1] == "aligner_fallback"

    explicit = parser.parse_args([
        "--qwen-timestamp-mode", "aligner_fallback",
        "--anime-timestamp-mode", "vad_only",
    ])
    cmd = build_qwen_command(explicit, tmp_path / "audio.wav", tmp_path / "out.ja.srt")
    assert cmd[cmd.index("--timestamp-mode") + 1] == "vad_only"


def test_build_quality_command_asr_anime_prefers_metadata_and_configures_whisperseg_fallback(tmp_path):
    import argparse

    from video_to_zh_srt import build_quality_command

    ns = argparse.Namespace(asr="anime", vad_min_silence_ms=500, vad_speech_pad_ms=200)
    cmd = build_quality_command(
        ns,
        tmp_path / "in.ja.srt",
        tmp_path / "in.zh.srt",
        tmp_path / "in.wav",
        tmp_path / "quality.txt",
        tmp_path / "metrics.jsonl",
        "sample",
        tmp_path / "in.ja.srt.meta.json",
    )

    assert cmd[cmd.index("--vad-backend") + 1] == "auto"
    assert cmd[cmd.index("--whisperseg-model") + 1] == DEFAULT_WHISPERSEG_MODEL
    assert cmd[cmd.index("--whisperseg-hard-max-speech") + 1] == "8.0"
    assert cmd[cmd.index("--whisperseg-soft-split-lookback") + 1] == "1.0"


def test_build_quality_command_can_override_quality_vad_backend(tmp_path):
    import argparse

    from video_to_zh_srt import build_quality_command

    ns = argparse.Namespace(
        asr="anime",
        vad_min_silence_ms=500,
        vad_speech_pad_ms=200,
        quality_vad_backend="metadata",
    )
    cmd = build_quality_command(
        ns,
        tmp_path / "in.ja.srt",
        tmp_path / "in.zh.srt",
        tmp_path / "in.wav",
        tmp_path / "quality.txt",
        tmp_path / "metrics.jsonl",
        "sample",
        tmp_path / "in.ja.srt.meta.json",
    )

    assert cmd[cmd.index("--vad-backend") + 1] == "metadata"


def test_quality_report_is_opt_in_by_default():
    def printed_config(*extra: str) -> str:
        result = subprocess.run(
            [sys.executable, "scripts/video_to_zh_srt.py", "sample.mp4", "--print-config", *extra],
            cwd=PROJECT_ROOT,
            text=True,
            capture_output=True,
            check=True,
        )
        return result.stdout

    default = printed_config()
    assert "quality_report = false" in default
    assert "skip_quality_report = false" in default
    # None means the runtime chooses the language-aware default (Chinese 20,
    # English 60), so this key is intentionally absent from printed TOML.
    assert "display_wrap_max_chars" not in default
    assert 'target_language = "zh-Hans"' in default
    assert "event_log" not in default
    assert "cancel_file" not in default

    enabled = printed_config("--quality-report")
    assert "quality_report = true" in enabled
    assert "skip_quality_report = false" in enabled

    legacy_skip = printed_config("--skip-quality-report")
    assert "quality_report = false" in legacy_skip
    assert "skip_quality_report = true" in legacy_skip


def test_build_qwen_command_asr_anime_can_select_aligner_mode(tmp_path):
    import argparse

    from video_to_zh_srt import build_qwen_command

    ns = argparse.Namespace(language="ja", min_cue_seconds=0.3, asr="anime", qwen_timestamp_mode="aligner_fallback")
    cmd = build_qwen_command(ns, tmp_path / "audio.wav", tmp_path / "out.ja.srt")

    assert cmd[cmd.index("--text-backend") + 1] == "anime"
    assert cmd[cmd.index("--timestamp-mode") + 1] == "aligner_fallback"


def test_build_qwen_command_asr_anime_can_disable_semantic_scene(tmp_path):
    import argparse

    from video_to_zh_srt import build_qwen_command

    ns = argparse.Namespace(language="ja", min_cue_seconds=0.3, asr="anime", qwen_scene_backend="none")
    cmd = build_qwen_command(ns, tmp_path / "audio.wav", tmp_path / "out.ja.srt")

    assert cmd[cmd.index("--text-backend") + 1] == "anime"
    assert cmd[cmd.index("--scene-backend") + 1] == "none"


def test_build_translate_command_forwards_glossary_and_no_glossary(tmp_path):
    import argparse

    from video_to_zh_srt import build_translate_command

    glossary = tmp_path / "terms.txt"
    glossary.write_text("契約->约定\n", encoding="utf-8")
    ns = argparse.Namespace(
        translator="galtransl",
        target_language="zh-Hans",
        galtransl_model=None,
        sakura_model=None,
        sugoi_model=None,
        n_gpu_layers=-1,
        n_ctx=None,
        context_size=None,
        translate_batch_size=None,
        translate_threads=None,
        lead_out_seconds=0.35,
        min_display_seconds=1.1,
        display_wrap_max_chars=None,
        glossary=glossary,
        no_glossary=True,
    )
    cmd = build_translate_command(ns, tmp_path / "in.ja.srt", tmp_path / "out.zh-s.srt")
    assert cmd[cmd.index("--glossary") + 1] == str(glossary)
    assert "--no-glossary" in cmd


@pytest.mark.parametrize("profile,batch,extra", [(12, 24, []), (10, 24, []),
                                                  (8, 24, ["--n-ubatch", "128"]),
                                                  (6, 8, ["--n-gpu-layers", "18"]),
                                                  (4, 4, ["--n-ubatch", "128", "--n-gpu-layers", "6"])])
def test_vram_profile_configures_both_inference_stages(tmp_path, profile, batch, extra):
    from argparse import Namespace
    from video_to_zh_srt import asr_config_for_command, build_translate_command, translation_provenance

    args = Namespace(asr="anime", translator="galtransl", vram_profile=profile,
                     anime_batch_size=1, anime_text_batch_size=99, context_size=6,
                     translate_batch_size=8, lead_out_seconds=0.5, min_display_seconds=1.5)
    config = asr_config_for_command(args)
    assert (config.batch_size, config.text_batch_size) == (batch, 0)
    assert config.dtype == ("float16" if profile == 4 else "bfloat16")
    command = build_translate_command(args, tmp_path / "in.srt", tmp_path / "out.srt")
    actual = [part for flag in ("--n-ubatch", "--n-gpu-layers")
              if flag in command for part in command[command.index(flag):command.index(flag) + 2]]
    assert actual == extra
    provenance = translation_provenance(args)
    assert provenance["context_size"] == 6 and provenance["translate_batch_size"] == 8
    for flag, value in zip(extra[::2], extra[1::2]):
        assert provenance["translation_" + flag.removeprefix("--n-").replace("-", "_")] == int(value)


def test_four_gib_resume_tracks_effective_settings(tmp_path):
    from argparse import Namespace
    import video_to_zh_srt as pipeline

    video = tmp_path / "clip.mp4"
    video.touch()
    job = VideoJob(1, video, tmp_path / "clip.zh-s.srt", tmp_path, tmp_path / "clip.wav")
    args = Namespace(asr="anime", translator="galtransl", target_language="zh-Hans",
                     vram_profile=4, anime_dtype=None, bilingual=False, colour_by_speaker=False)
    key = pipeline.finished_job_key(args, job)
    args.anime_dtype = "float32"
    args.anime_batch_size = 99
    assert pipeline.finished_job_key(args, job) == key
    cmd = pipeline.build_qwen_command(args, job.audio, tmp_path / "clip.ja.srt")
    assert cmd[cmd.index("--dtype") + 1] == "float16"
    args.vram_profile = 6
    assert pipeline.finished_job_key(args, job) != key


@pytest.mark.parametrize("profile, total, free, stage, error", [
    (6, 6000, 5119, "translate", "5119 MiB free, 5120 MiB required"),
    (6, 6000, 5120, "translate", None),
    (6, 6000, 4096, "asr", None),
    (6, 4000, 3900, "asr", "GPU capacity is 4000 MiB"),
    (6, 6000, 7000, "asr", "Could not verify available CUDA memory"),
    (4, 3839, 3300, "asr", "GPU capacity is 3839 MiB"),
    (4, 3840, 3072, "asr", None),
    (4, 4096, 3071, "asr", "3071 MiB free, 3072 MiB required"),
    (4, 4096, 2560, "anime_text", None),
    (4, 4096, 2559, "anime_aligner", "2559 MiB free, 2560 MiB required"),
    (6, 6000, 4095, "anime_aligner", "4095 MiB free, 4096 MiB required"),
    (4, 4096, 2560, "translate", None),
    (4, 4096, 2559, "translate", "2559 MiB free, 2560 MiB required"),
])
def test_gpu_stage_preflight_uses_current_memory(monkeypatch, profile, total, free, stage, error):
    from argparse import Namespace
    from video_to_zh_srt import check_profile_memory

    payload = json.dumps({"torch_cuda": True, "gpu_total_bytes": total * 1024**2, "gpu_free_bytes": free * 1024**2})
    popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda _cmd, **kwargs: popen(
        [sys.executable, "-c", f"print('CUDA log'); print({payload!r})"], **kwargs
    ))
    args = Namespace(vram_profile=profile, asr="anime", translator="galtransl")
    if error:
        with pytest.raises(GpuMemoryError, match=error):
            check_profile_memory(args, stage, CancellationToken())
    else:
        check_profile_memory(args, stage, CancellationToken())


def test_unsupported_gpu_is_not_a_recoverable_memory_pause(monkeypatch):
    from argparse import Namespace
    from video_to_zh_srt import check_profile_memory

    payload = json.dumps({"torch_cuda": False, "unsupported_sm": 61, "minimum_sm": 75})
    popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda _cmd, **kwargs: popen(
        [sys.executable, "-c", f"print({payload!r})"], **kwargs
    ))
    args = Namespace(vram_profile=4, asr="anime")
    with pytest.raises(RuntimeError, match="sm_61.*sm_75") as exc:
        check_profile_memory(args, "asr", CancellationToken())
    assert not isinstance(exc.value, GpuMemoryError)


@pytest.mark.parametrize("phase,expected", [
    ("asr", [0, 1]), ("whisperseg", [0]), ("asr_model", [1]),
    ("anime_text", [1]), ("anime_aligner", [1]), ("translate", [0]),
])
def test_profile_checks_the_device_used_by_each_phase(monkeypatch, phase, expected):
    from argparse import Namespace
    import video_to_zh_srt as pipeline

    args = Namespace(asr="anime", translator="galtransl", vram_profile=4, anime_device="cuda:1")
    checked = []
    monkeypatch.setattr(pipeline, "_check_gpu_memory", lambda _profile, _stage, index, *_: checked.append(index))
    pipeline.check_profile_memory(args, phase, CancellationToken())
    assert checked == expected


def test_validate_runtime_args_rejects_glossary_for_sugoi_and_invalid_opencc(tmp_path):
    import argparse

    from video_to_zh_srt import validate_runtime_args

    ns_sugoi = argparse.Namespace(
        asr="anime",
        translator="sugoi",
        target_language="en",
        glossary=tmp_path / "terms.txt",
        opencc_config="s2t",
    )
    with pytest.raises(SystemExit, match="--glossary is not supported"):
        validate_runtime_args(ns_sugoi)

    ns_opencc = argparse.Namespace(
        asr="anime",
        translator="galtransl",
        target_language="zh-Hant",
        glossary=None,
        opencc_config="invalid_profile",
    )
    with pytest.raises(SystemExit, match="--opencc-config must be one of"):
        validate_runtime_args(ns_opencc)


def test_validate_job_paths_allows_shared_glossary_but_blocks_overwrite(tmp_path):
    import argparse

    glossary = tmp_path / "glossary.txt"
    glossary.write_text("契約->约定\n", encoding="utf-8")
    v1 = tmp_path / "a.mp4"
    v2 = tmp_path / "b.mp4"
    j1 = VideoJob(1, v1, tmp_path / "a.zh-s.srt", tmp_path / "w1", tmp_path / "w1/a.wav")
    j2 = VideoJob(2, v2, tmp_path / "b.zh-s.srt", tmp_path / "w2", tmp_path / "w2/b.wav")
    args = argparse.Namespace(bilingual=False, no_copy_to_video_dir=True, glossary=glossary)
    validate_job_paths([j1, j2], args)

    # Output colliding with the glossary path must be rejected.
    bad_args = argparse.Namespace(bilingual=False, no_copy_to_video_dir=True, glossary=tmp_path / "a.zh-s.srt")
    with pytest.raises(SystemExit, match="collision"):
        validate_job_paths([j1], bad_args, explicit_output=True)


def test_translation_provenance_invalidates_on_glossary_or_opencc_change(tmp_path):
    import argparse

    ja = tmp_path / "sample.ja.srt"
    out = tmp_path / "sample.zh-t.srt"
    glossary = tmp_path / "glossary.txt"
    ja.write_text("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n", encoding="utf-8")
    out.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
    glossary.write_text("契約->约定\n", encoding="utf-8")

    args = argparse.Namespace(
        translator="galtransl",
        target_language="zh-Hant",
        opencc_config="s2twp",
        glossary=glossary,
        no_glossary=False,
        galtransl_model=None,
        sakura_model=None,
        sugoi_model=None,
        n_ctx=None,
        context_size=None,
        translate_batch_size=None,
        lead_out_seconds=0.35,
        min_display_seconds=1.1,
        display_wrap_max_chars=None,
    )
    manifest = out.with_suffix(out.suffix + ".manifest.json")
    write_translation_provenance(manifest, args, ja, out)
    assert translation_provenance_matches(manifest, args, ja, out)

    args_s2hk = argparse.Namespace(**vars(args))
    args_s2hk.opencc_config = "s2hk"
    assert not translation_provenance_matches(manifest, args_s2hk, ja, out)

    glossary.write_text("契約->协议\n", encoding="utf-8")
    assert not translation_provenance_matches(manifest, args, ja, out)


def test_glossary_edit_during_translation_does_not_poison_resume_provenance(tmp_path):
    import argparse

    from video_to_zh_srt import snapshot_glossary_file

    ja = tmp_path / "sample.ja.srt"
    out = tmp_path / "sample.zh-s.srt"
    manifest = out.with_suffix(out.suffix + ".manifest.json")
    glossary = tmp_path / "glossary.txt"
    ja.write_text("1\n00:00:01,000 --> 00:00:02,000\n契約を結ぶ。\n", encoding="utf-8")
    out.write_text("1\n00:00:01,000 --> 00:00:02,000\n缔结约定。\n", encoding="utf-8")
    glossary.write_text("契約->约定\n", encoding="utf-8")

    args = argparse.Namespace(
        translator="galtransl",
        target_language="zh-Hans",
        opencc_config="s2t",
        glossary=glossary,
        no_glossary=False,
        galtransl_model=None,
        sakura_model=None,
        sugoi_model=None,
        n_ctx=None,
        context_size=None,
        translate_batch_size=None,
        lead_out_seconds=0.35,
        min_display_seconds=1.1,
        display_wrap_max_chars=None,
    )

    with snapshot_glossary_file(glossary, tmp_path) as (snapshot, identity):
        assert snapshot.read_text(encoding="utf-8") == "契約->约定\n"

        # User edits the glossary while translation is still running.
        glossary.write_text("契約->合同\n", encoding="utf-8")
        assert snapshot.read_text(encoding="utf-8") == "契約->约定\n"

    assert not snapshot.exists()
    # Manifest written after translation finishes must record the pre-edit snapshot identity.
    write_translation_provenance(manifest, args, ja, out, glossary_identity=identity)
    assert not translation_provenance_matches(manifest, args, ja, out)


def test_translation_failure_preserves_glossary_matching_previous_snapshot_name(tmp_path, monkeypatch):
    import argparse
    import video_to_zh_srt as pipeline

    glossary = tmp_path / "sample.glossary.snapshot.json"
    content = '[{"src":"契約","dst":"合同"}]\n'
    glossary.write_text(content, encoding="utf-8")
    snapshots = []

    def fail(_stage, command, *_args, **_kwargs):
        snapshot = Path(command[command.index("--glossary") + 1])
        snapshots.append(snapshot)
        assert snapshot.suffix == ".json"
        assert snapshot.read_text(encoding="utf-8") == content
        raise RuntimeError("translation failed")

    monkeypatch.setattr(pipeline, "build_qwen_command", lambda *_: ["asr"])
    monkeypatch.setattr(pipeline, "asr_provenance_matches", lambda *_: True)
    monkeypatch.setattr(pipeline, "run_stage_command", fail)
    args = argparse.Namespace(resume=True, translator="galtransl", glossary=glossary, context_size=None,
                              translate_batch_size=None, lead_out_seconds=0.5, min_display_seconds=1.5)
    log = JobLog(tmp_path / "pipeline.log")
    try:
        with pytest.raises(RuntimeError, match="translation failed"):
            pipeline.process_video_stages(
                args, tmp_path / "sample.mp4", tmp_path / "out.srt", tmp_path, tmp_path / "sample.wav", log,
            )
    finally:
        log.close()

    assert glossary.read_text(encoding="utf-8") == content
    assert len(snapshots) == 1 and not snapshots[0].parent.exists()


def test_staged_queue_waits_for_audio_and_asr_barriers_and_isolates_failures():
    from staged_queue import run_staged_queue

    second_started = threading.Event()
    extracted = []
    recognised = []
    finished = []

    def extract(job):
        if job == 0:
            assert second_started.wait(2)
        if job == 1:
            second_started.set()
            raise ValueError("unreadable audio")
        extracted.append(job)

    def transcribe(job):
        assert set(extracted) == {0, 2, 3}
        if job == 2:
            raise ValueError("bad ASR input")
        recognised.append(job)

    def finish(job):
        assert recognised == [0, 3]
        finished.append(job)

    result = run_staged_queue(
        [0, 1, 2, 3], extract=extract, transcribe=transcribe, finish=finish,
        extraction_workers=2, cancel_token=CancellationToken(),
        can_continue=lambda error: isinstance(error, ValueError),
    )
    assert [job for job, _ in result] == [1, 2]
    assert finished == [0, 3]


def test_staged_queue_cancellation_drains_started_extractions():
    from staged_queue import run_staged_queue

    token = CancellationToken()
    workers_started = threading.Barrier(2)
    stopped = []

    def extract(job):
        workers_started.wait(timeout=2)
        try:
            token.request()
            token.raise_if_cancelled()
        finally:
            stopped.append(job)

    with pytest.raises(PipelineCancelled):
        run_staged_queue(
            [0, 1, 2], extract=extract, transcribe=lambda _: pytest.fail("started ASR"),
            finish=lambda _: pytest.fail("started translation"), extraction_workers=2,
            cancel_token=token, can_continue=lambda _: True,
        )
    assert sorted(stopped) == [0, 1]


@pytest.mark.parametrize("reuse_translation_model", [False, True])
def test_staged_entry_uses_task_ids_and_revalidates_resume(tmp_path, monkeypatch, reuse_translation_model):
    import wave

    import video_to_zh_srt as pipeline

    videos = [tmp_path / name for name in ("日本語 A.mp4", "bad.mp4", "B.mp4")]
    for video in videos:
        video.touch()
    manifest, events = tmp_path / "tasks.json", tmp_path / "events.jsonl"
    pipeline.atomic_write_json(manifest, {
        "schema_version": 1, "run_id": "run",
        "tasks": [{"task_id": f"id-{i}", "video": str(video)} for i, video in enumerate(videos)],
    })
    monkeypatch.setattr(pipeline, "require_file", lambda *_: None)
    monkeypatch.setattr(pipeline.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(pipeline, "asr_provenance_matches", lambda path, *_: path.is_file())
    monkeypatch.setattr(pipeline, "write_asr_provenance", lambda path, *_: path.touch())
    called = []

    def fake_run(command, *_):
        if command[0] == "ffmpeg":
            name = Path(command[3]).stem
            called.append(("audio", name))
            if name == "bad":
                raise OSError("bad video")
            with wave.open(command[-1], "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                wav.writeframes(b"\x00\x00")

    def fake_stage(stage, command, *_args, **kwargs):
        if stage == "asr":
            ja = Path(command[3])
            called.append(("asr", ja.name.split(".ja.srt")[0]))
            ja.write_text("1\n00:00:00,000 --> 00:00:01,000\n日本語\n", encoding="utf-8")
        else:
            source = Path(command[2])
            called.append(("translate", source.name.split(".ja.srt")[0]))
            output = Path(command[command.index("--output") + 1])
            if session := kwargs.get("translation_session"):
                session.translate(command[2:], CancellationToken(), lambda _: None)
            else:
                output.write_text(source.read_text(encoding="utf-8").replace("日本語", "日语"), encoding="utf-8")
            write_translation_review(output, [])

    class FakeTranslationSession:
        def __init__(self, backend):
            assert backend == "galtransl"

        def translate(self, argv, cancel_token, report):
            cancel_token.raise_if_cancelled()
            output = Path(argv[argv.index("--output") + 1])
            output.write_text(Path(argv[0]).read_text(encoding="utf-8"), encoding="utf-8")

        def close(self):
            called.append(("release", "galtransl"))

    monkeypatch.setattr(pipeline, "StagedTranslation", FakeTranslationSession)
    monkeypatch.setattr(pipeline, "run", fake_run)
    monkeypatch.setattr(pipeline, "run_stage_command", fake_stage)
    monkeypatch.setattr(pipeline, "wrap_srt_display_file", lambda *_: 0)

    argv = ["pipeline", "--queue-manifest", str(manifest), "--event-log", str(events),
            "--work-dir", str(tmp_path / "work"), "--output-dir", str(tmp_path / "out"),
            "--no-bilingual", "--output-japanese", "--resume"]
    if reuse_translation_model:
        argv.append("--reuse-translation-model")
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as first:
        pipeline.main()
    assert first.value.code == 1
    release = [("release", "galtransl")] if reuse_translation_model else []
    assert called == [
        ("audio", "日本語 A"), ("audio", "bad"), ("audio", "B"),
        ("asr", "日本語 A"), ("asr", "B"), ("translate", "日本語 A"), ("translate", "B"),
    ] + release
    payload = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    assert {event["run_id"] for event in payload} == {"run"}
    assert [event["task_id"] for event in payload if event["event"] == "job_completed"] == ["id-0", "id-2"]
    assert [event["task_id"] for event in payload if event["event"] == "job_failed"] == ["id-1"]
    completed = [event for event in payload if event["event"] == "job_completed"]
    for event in completed:
        exported = Path(event["outputs"]["ja_srt"])
        assert exported.parent == tmp_path / "out"
        assert exported.read_bytes() == (tmp_path / exported.name).read_bytes()
        assert "日本語" in exported.read_text(encoding="utf-8")

    called.clear()
    with pytest.raises(SystemExit):
        pipeline.main()
    assert called == [("audio", "bad")] + release

    # A damaged video-side copy invalidates only its job's final receipt.
    copied = tmp_path / "B.ja.srt"
    copied.unlink()
    called.clear()
    with pytest.raises(SystemExit):
        pipeline.main()
    assert copied.read_bytes() == (tmp_path / "out" / copied.name).read_bytes()
    assert called == [("audio", "bad")] + release


def test_staged_extract_keeps_previous_audio_if_source_changes(tmp_path, monkeypatch):
    import wave

    import video_to_zh_srt as pipeline

    source = tmp_path / "video.mp4"
    source.write_bytes(b"source")
    audio = tmp_path / "video.wav"
    audio.write_bytes(b"previous result")
    source_identity = pipeline.file_stat_identity(source)

    def write_partial(command, *_args):
        with wave.open(command[-1], "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x00\x00")
        source.write_bytes(b"replacement video")

    monkeypatch.setattr(pipeline, "run", write_partial)
    with pytest.raises(RuntimeError, match="Source video changed"):
        pipeline.extract_audio(source, audio, expected_source=source_identity)
    assert audio.read_bytes() == b"previous result"
    assert not audio.with_suffix(".wav.part").exists()


def test_staged_queue_stops_dispatch_on_shared_failure():
    import errno

    from staged_queue import run_staged_queue

    token = CancellationToken()
    attempted = []

    def extract(job):
        attempted.append(job)
        raise OSError(errno.ENOSPC, "work disk full")

    with pytest.raises(OSError, match="work disk full"):
        run_staged_queue(
            [0, 1], extract=extract, transcribe=lambda _: pytest.fail("started ASR"),
            finish=lambda _: pytest.fail("started translation"), extraction_workers=1,
            cancel_token=token, can_continue=lambda _: False,
        )
    assert attempted == [0]
    assert token.is_cancelled()


def test_run_propagates_log_failure_and_stops_child(tmp_path):
    import errno

    class UnwritableLog(JobLog):
        def write_raw(self, text):
            raise OSError(errno.ENOSPC, "log disk full")

    log = UnwritableLog(tmp_path / "pipeline.log")
    try:
        with pytest.raises(OSError, match="log disk full"):
            run([sys.executable, "-u", "-c", "print('ready'); import time; time.sleep(5)"], log)
    finally:
        log.close()


def test_staged_queue_finishes_only_after_releasing_shared_translator():
    from staged_queue import run_staged_queue

    order = []
    failures = run_staged_queue(
        [0, 1], extract=lambda job: order.append(("extract", job)),
        transcribe=lambda job: order.append(("asr", job)),
        translate=lambda job: order.append(("translate", job)),
        release_translator=lambda: order.append(("release", None)),
        finish=lambda job: order.append(("finish", job)),
        extraction_workers=1, cancel_token=CancellationToken(), can_continue=lambda _: False,
    )
    assert not failures
    assert order == [
        ("extract", 0), ("extract", 1), ("asr", 0), ("asr", 1),
        ("translate", 0), ("translate", 1), ("release", None), ("finish", 0), ("finish", 1),
    ]


def test_staged_anime_phases_release_models_and_skip_failed_jobs():
    from staged_queue import run_staged_queue

    order = []

    def generate(job):
        order.append(("generate", job))
        if job == 1:
            raise ValueError("bad audio")

    failures = run_staged_queue(
        [0, 1], extract=lambda job: None,
        prepare_asr=lambda job: order.append(("prepare", job)),
        release_vad=lambda: order.append(("release-vad", None)),
        generate_asr_text=generate,
        release_asr_text=lambda: order.append(("release-text", None)),
        transcribe=lambda job: order.append(("align", job)),
        release_asr=lambda: order.append(("release-asr", None)),
        finish=lambda job: order.append(("finish", job)),
        extraction_workers=1, cancel_token=CancellationToken(), can_continue=lambda _: True,
    )
    assert [job for job, _ in failures] == [1]
    assert order == [
        ("prepare", 0), ("prepare", 1), ("release-vad", None),
        ("generate", 0), ("generate", 1), ("release-text", None),
        ("align", 0), ("release-asr", None), ("finish", 0),
    ]


def test_asr_stage_checkpoint_rejects_changed_input_and_edited_artifact(tmp_path):
    from staged_asr import StagedAsr

    path = tmp_path / "frames.json"
    source = {"audio": "one"}
    data = [[{"start": 0, "end": 1}], "fixed"]
    StagedAsr.save_checkpoint(path, source, data)
    assert StagedAsr.checkpoint(path, source) == data
    assert StagedAsr.checkpoint(path, {"audio": "two"}) is None
    payload = json.loads(path.read_text())
    payload["data"][0][0]["end"] = 5
    path.write_text(json.dumps(payload))
    assert StagedAsr.checkpoint(path, source) is None


def test_staged_output_reuses_valid_ass_after_copy_failure(tmp_path, monkeypatch):
    import argparse

    import video_to_zh_srt as pipeline

    raw = tmp_path / "source"
    raw.mkdir()
    video = raw / "clip.mp4"
    video.touch()
    work = tmp_path / "work"
    work.mkdir()
    audio = work / "clip.wav"
    audio.write_bytes(b"audio")
    pipeline.write_audio_provenance(pipeline.audio_manifest_path(audio), video, audio)
    ja_srt = work / "clip.ja.srt"
    ja_srt.write_text("1")
    output = tmp_path / "clip.zh-s.srt"
    output.write_text("1")
    write_translation_review(output, [])
    args = argparse.Namespace(
        bilingual=True, colour_by_speaker=False, quality_report=False,
        no_copy_to_video_dir=False, resume=True, cleanup_policy="keep_all",
    )
    generated = []

    def render(stage, *_args, **_kwargs):
        assert stage == "ass"
        generated.append(stage)
        output.with_suffix(".ass").write_text("ASS")

    def fail_copy(*_):
        raise PermissionError("destination locked")

    monkeypatch.setattr(pipeline, "build_bilingual_command", lambda *_: ["render"])
    monkeypatch.setattr(pipeline, "run_stage_command", render)
    with monkeypatch.context() as failure:
        failure.setattr(pipeline, "atomic_copy_file", fail_copy)
        log = JobLog(work / "pipeline.log")
        try:
            with pytest.raises(PermissionError, match="locked"):
                pipeline.process_output_stages(args, video, output, work, audio, ja_srt, log,
                                               EventWriter(), CancellationToken(), 1, 1, True)
        finally:
            log.close()

    log = JobLog(work / "pipeline.log")
    try:
        pipeline.process_output_stages(args, video, output, work, audio, ja_srt, log,
                                       EventWriter(), CancellationToken(), 1, 1, True)
    finally:
        log.close()
    assert generated == ["ass"]
    assert (raw / "clip.zh-s.ass").read_text() == "ASS"


@pytest.mark.parametrize("bilingual,copy", [(True, True), (False, True), (False, False)])
def test_exported_japanese_survives_final_only_cleanup(tmp_path, monkeypatch, bilingual, copy):
    import argparse
    import video_to_zh_srt as pipeline

    video, work, out = tmp_path / "clip.mp4", tmp_path / "work", tmp_path / "out"
    work.mkdir()
    out.mkdir()
    source = work / "clip.ja.srt"
    audio = work / "clip.wav"
    output = out / "clip.zh-t.srt"
    japanese = "1\n00:00:00,200 --> 00:00:01,100\n日本語\n".encode()
    source.write_bytes(japanese)
    audio.touch()
    output.write_text(SRT_TWO_CUES, encoding="utf-8")
    write_translation_review(output, [])
    args = argparse.Namespace(bilingual=bilingual, output_japanese=True, colour_by_speaker=False,
                              quality_report=False, no_copy_to_video_dir=not copy, target_language="zh-Hant",
                              resume=False, cleanup_policy="final_only")
    monkeypatch.setattr(pipeline, "build_bilingual_command", lambda *_: ["render"])
    monkeypatch.setattr(pipeline, "run_stage_command", lambda *_, **kw: output.with_suffix(".ass").touch())
    log = JobLog(work / "pipeline.log")
    try:
        pipeline.process_output_stages(args, video, output, work, audio, source, log,
                                       EventWriter(), CancellationToken(), 1, 1, False)
    finally:
        log.close()
    assert (out / "clip.ja.srt").read_bytes() == japanese
    assert not source.exists() and not audio.exists()
    sidecar = tmp_path / "clip.ja.srt"
    assert sidecar.exists() is copy
    if copy:
        assert sidecar.read_bytes() == japanese
        assert (tmp_path / ("clip.zh-t.ass" if bilingual else "clip.zh-t.srt")).is_file()


def test_japanese_export_is_included_in_output_collision_checks(tmp_path):
    from argparse import Namespace

    job = VideoJob(1, tmp_path / "clip.mp4", tmp_path / "clip.ja.srt", tmp_path / "work", tmp_path / "work/clip.wav")
    args = Namespace(output_japanese=True, no_copy_to_video_dir=True, event_log=tmp_path / "clip.ja.ja.srt")
    with pytest.raises(SystemExit, match="event log.*output Japanese SRT"):
        validate_job_paths([job], args)


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("japanese", [SRT_TWO_CUES, ""])
def test_japanese_only_skips_translation_and_resumes_after_cleanup(tmp_path, monkeypatch, staged, japanese):
    import wave
    import video_to_zh_srt as pipeline

    video = tmp_path / "clip.mp4"
    video.touch()
    work, out, event_log = tmp_path / "work", tmp_path / "out", tmp_path / "events"
    args = ["pipeline", str(video), "--japanese-only", "--resume", "--cleanup-policy", "final_only",
            "--work-dir", str(work), "--output-dir", str(out), "--event-log", str(event_log),
            "--target-language", "zh-Hant", "--translator", "sugoi",
            "--glossary", str(tmp_path / "missing.txt"), "--quality-report"]
    anime_dir = tmp_path / "anime-model"
    anime_dir.mkdir()
    (anime_dir / "model.safetensors").write_bytes(b"anime")
    whisperseg_model = tmp_path / "whisperseg.onnx"
    whisperseg_model.write_bytes(b"whisperseg")
    aligner_dir = tmp_path / "aligner"
    aligner_dir.mkdir()
    (aligner_dir / "model.safetensors").write_bytes(b"aligner")
    monkeypatch.setattr(pipeline, "QWEN_ALIGNER_MODEL", aligner_dir)
    args += ["--anime-text-model", str(anime_dir), "--anime-whisperseg-model", str(whisperseg_model)]
    if staged:
        manifest = tmp_path / "queue.json"
        manifest.write_text(json.dumps({"schema_version": 1, "run_id": "test",
                                        "tasks": [{"task_id": "clip", "video": str(video)}]}))
        args[1:2] = ["--queue-manifest", str(manifest), "--reuse-translation-model"]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(pipeline, "translate_backend", lambda *_: pytest.fail("Translation model required"))
    monkeypatch.setattr(pipeline, "StagedTranslation", lambda *_: pytest.fail("Translation session started"))
    monkeypatch.setattr(pipeline, "require_python_module", lambda *_: pytest.fail("OpenCC required"))
    monkeypatch.setattr(pipeline, "require_file", lambda *_: None)
    monkeypatch.setattr(pipeline.shutil, "which", lambda key: "ffmpeg" if key == "ffmpeg" else None)
    stages = []

    def extract(_video, audio, **_):
        stages.append("extract")
        with wave.open(str(audio), "wb") as handle:
            handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            handle.writeframes(bytes(32000))
        return True

    def run_stage(stage, command, *_args, **_kwargs):
        stages.append(stage)
        if stage == "asr":
            Path(command[3]).write_text(japanese, encoding="utf-8")
            Path(command[command.index("--meta-output") + 1]).write_text("{}")
        elif stage == "quality":
            assert "--target-srt" not in command
            Path(command[command.index("--output") + 1]).write_text("Japanese report")
        else:
            pytest.fail(f"Unexpected stage: {stage}")

    monkeypatch.setattr(pipeline, "extract_audio", extract)
    monkeypatch.setattr(pipeline, "run_stage_command", run_stage)
    pipeline.main()
    assert stages == ["extract", "asr", "quality"]
    assert (out / "clip.ja.srt").read_text() == japanese
    assert (tmp_path / "clip.ja.srt").is_file()
    assert not list(work.rglob("*.wav")) and not list(work.rglob("*.srt"))
    assert (work / "clip" / "clip.ja.quality.txt").is_file()
    assert not list(out.glob("*.ass"))
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    completed = next(event for event in events if event["event"] == "job_completed")
    assert completed["outputs"] == {"ja_srt": str(out / "clip.ja.srt")}
    assert completed["no_japanese_cues"] is (not japanese)
    stages.clear()
    path = work / "clip" / "clip.ja.finished.json"
    record = json.loads(path.read_text())
    assert "translator" not in record["key"]["settings"]
    assert record["key"]["asr_processing_schema"] == "asr-scene-timestamps-7"
    args[args.index("sugoi")] = "galtransl"
    args.extend(["--translate-seed", "0"])
    pipeline.main()
    assert not stages
    # Existing Anime receipts from v0.1.5 should still work after a translator switch.
    record["key"]["settings"]["translator"] = "sugoi"
    pipeline.atomic_write_json(path, record)
    pipeline.main()
    assert not stages
    completed = next(event for event in map(json.loads, event_log.read_text().splitlines())
                     if event["event"] == "job_completed")
    assert completed["no_japanese_cues"] is (not japanese)


def test_finished_job_key_ignores_queue_parent_pid_and_scopes_by_target_language(tmp_path):
    import argparse

    import video_to_zh_srt as pipeline

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    glossary = tmp_path / "terms.txt"
    glossary.write_text("契約->约定\n", encoding="utf-8")
    job = VideoJob(1, video, tmp_path / "clip.zh-s.srt", tmp_path / "work", tmp_path / "work" / "clip.wav")

    base = dict(
        asr="anime",
        translator="galtransl",
        target_language="zh-Hans",
        bilingual=True,
        colour_by_speaker=False,
        glossary=glossary,
        no_glossary=False,
        queue_parent_pid=1001,
        print_config=False,
        continue_on_error=True,
        resume=True,
        extract_workers=1,
    )
    first = argparse.Namespace(**base)
    restarted = argparse.Namespace(**{**base, "queue_parent_pid": 9999, "continue_on_error": False})
    assert pipeline.finished_job_key(first, job) == pipeline.finished_job_key(restarted, job)

    # Language-scoped checkpoint paths must not collide between zh-Hans and zh-Hant.
    assert pipeline.finished_job_path(job, "zh-Hans") != pipeline.finished_job_path(job, "zh-Hant")


def test_staged_translation_emits_stage_failed_not_completed_when_opencc_fails(tmp_path, monkeypatch):
    import argparse

    import video_to_zh_srt as pipeline

    video = tmp_path / "clip.mp4"
    video.touch()
    work = tmp_path / "work"
    work.mkdir()
    ja_srt = work / "clip.ja.srt"
    ja_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n", encoding="utf-8")
    output = tmp_path / "clip.zh-t.srt"
    events_path = tmp_path / "events.jsonl"

    def fake_run(command, *_args, **_kwargs):
        if str(pipeline.OPENCC_SCRIPT) in command:
            raise RuntimeError("opencc failed")
        out_path = Path(command[command.index("--output") + 1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n\n", encoding="utf-8")
        pipeline.atomic_write_json(pipeline.translation_review_path(out_path), {"review_count": 0, "cues": []})

    monkeypatch.setattr(pipeline, "run", fake_run)
    args = argparse.Namespace(
        translator="galtransl",
        target_language="zh-Hant",
        opencc_config="s2t",
        resume=False,
        glossary=None,
        no_glossary=True,
        context_size=None,
        translate_batch_size=None,
        display_wrap_max_chars=None,
        lead_out_seconds=0.35,
        min_display_seconds=1.1,
        queue_manifest=tmp_path / "queue.json",
    )
    log = JobLog(work / "pipeline.log")
    try:
        with EventWriter(events_path) as events, pytest.raises(RuntimeError, match="opencc failed"):
            pipeline.process_translation_stage(
                args, video, output, work, ja_srt, log, events, CancellationToken(), 1, 1
            )
    finally:
        log.close()

    emitted = [json.loads(line)["event"] for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert "stage_failed" in emitted
    assert "stage_completed" not in emitted


def test_cached_and_silent_jobs_do_not_consume_first_model_memory_check(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import transcribe_ja_srt_qwen as asr
    from pipeline_runtime import GpuMemoryError
    from staged_asr import PreparedAudio, StagedAsr

    session = StagedAsr(CancellationToken())
    cfg = SimpleNamespace(audio=tmp_path / "clip.wav", output=tmp_path / "clip.ja.srt",
                          device="cuda:0", text_model="")
    jobs = [asr.ChunkJob(0.0, 1.0, 0.0, float("inf"))]
    monkeypatch.setattr(session, "checkpoint", lambda *_: [["text"], 0, 0.0, None])
    monkeypatch.setattr(asr, "load_full_audio", lambda _: ([0], 16000))
    monkeypatch.setattr(asr, "load_anime_text_model", lambda _: pytest.fail("must check before loading"))
    checks = []

    def check(phase):
        checks.append(phase)
        raise GpuMemoryError("low memory")

    session.prepared[1] = PreparedAudio(cfg, jobs, "whisperseg", {}, True)
    session.prepared[2] = PreparedAudio(cfg, [], "whisperseg", {}, False)
    session.prepared[3] = PreparedAudio(cfg, jobs, "whisperseg", {}, False)
    for index in (1, 2):
        session.generate_anime(index, lambda _: None, before_load=check)
    assert not checks
    with pytest.raises(GpuMemoryError, match="low memory"):
        session.generate_anime(3, lambda _: None, before_load=check)
    assert checks == ["asr_model"]


def test_staged_asr_checks_whisperseg_cuda_before_segmenting_and_detects_model_change(tmp_path, monkeypatch):
    import numpy as np
    import transcribe_ja_srt_qwen as asr
    from staged_asr import AsrSessionError, StagedAsr

    audio_path = tmp_path / "clip.wav"
    audio_path.touch()
    out_path = tmp_path / "clip.ja.srt"
    ws_model = tmp_path / "whisperseg.onnx"
    ws_model.write_bytes(b"v1")

    monkeypatch.setattr(asr, "load_full_audio", lambda _: (np.zeros(16000, dtype=np.float32), 16000))

    # 1. CPU fallback on CUDA device must fail before running build_whisperseg_jobs.
    class CpuFallbackVad:
        actual_device = "unloaded"
        check_cancelled = None

        def ensure_loaded(self):
            self.actual_device = "CPU"

        def cleanup(self):
            pass

    monkeypatch.setattr(asr, "load_whisperseg", lambda _cfg: CpuFallbackVad())
    monkeypatch.setattr(
        asr,
        "build_whisperseg_jobs",
        lambda *_args, **_kwargs: pytest.fail("Should fail before running full-video VAD on CPU"),
    )
    session = StagedAsr(CancellationToken())
    argv = [str(audio_path), str(out_path), "--text-backend", "anime", "--device", "cuda:0",
            "--whisperseg-model", str(ws_model)]
    with pytest.raises(AsrSessionError, match="could not initialize CUDA"):
        session.prepare(1, argv, lambda _: None, identity={"id": 1}, resume=False)

    # 2. On-disk model modification mid-queue raises AsrSessionError on next video.
    class CudaVad:
        actual_device = "GPU (CUDAExecutionProvider)"
        check_cancelled = None

        def ensure_loaded(self):
            pass

        def cleanup(self):
            pass

    monkeypatch.setattr(asr, "load_whisperseg", lambda _cfg: CudaVad())
    monkeypatch.setattr(
        asr,
        "build_whisperseg_jobs",
        lambda *_args, **_kwargs: [asr.ChunkJob(0.0, 1.0, 0.0, float("inf"))],
    )
    session2 = StagedAsr(CancellationToken())
    session2.prepare(1, argv, lambda _: None, identity={"id": 1}, resume=False)
    ws_model.write_bytes(b"v2-modified-weights")
    with pytest.raises(AsrSessionError, match="model files changed"):
        session2.prepare(2, argv, lambda _: None, identity={"id": 2}, resume=False)

    # 3. Empty jobs produce valid strict JSON (no Infinity) and int split count.
    session3 = StagedAsr(CancellationToken())
    monkeypatch.setattr(asr, "build_whisperseg_jobs", lambda *_args, **_kwargs: [])
    session3.prepare(1, argv, lambda _: None, identity={"id": 1}, resume=False)
    session3.generate_anime(1, lambda _: None)
    assert session3.text[1] == ([], 0, 0.0, None)
    raw_checkpoint = out_path.with_suffix(".anime-text.json").read_text(encoding="utf-8")
    assert "Infinity" not in raw_checkpoint


def test_asr_provenance_expands_tilde_and_records_pre_inference_models_snapshot(tmp_path, monkeypatch):
    import argparse

    import video_to_zh_srt as pipeline

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    anime_dir = tmp_path / "custom-anime"
    anime_dir.mkdir()
    weights = anime_dir / "model.safetensors"
    weights.write_bytes(b"v1-weights")
    ws_model = tmp_path / "whisperseg.onnx"
    ws_model.write_bytes(b"ws-v1")
    aligner_dir = tmp_path / "aligner"
    aligner_dir.mkdir()
    (aligner_dir / "model.safetensors").write_bytes(b"al-v1")
    monkeypatch.setattr(pipeline, "QWEN_ALIGNER_MODEL", aligner_dir)

    video = tmp_path / "clip.mp4"
    video.touch()
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"audio")
    ja_srt = tmp_path / "clip.ja.srt"
    ja_meta = ja_srt.with_suffix(".srt.meta.json")
    manifest = asr_manifest_path(ja_srt)

    args = argparse.Namespace(
        asr="anime",
        resume=False,
        language="ja",
        min_cue_seconds=0.3,
        anime_text_model="~/custom-anime",
        anime_whisperseg_model=str(ws_model),
    )

    def fake_stage(stage, *_args, **_kwargs):
        assert stage == "asr"
        # Simulate external model weight replacement mid-inference.
        weights.write_bytes(b"v2-replaced-during-inference")
        ja_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n", encoding="utf-8")
        ja_meta.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pipeline, "run_stage_command", fake_stage)
    log = JobLog(tmp_path / "pipeline.log")
    try:
        pipeline.process_asr_stage(args, video, audio, ja_srt, log, EventWriter(), CancellationToken(), 1, 1)
    finally:
        log.close()

    # Manifest must record the pre-inference v1 weights, so matching against on-disk v2 returns False.
    assert manifest.is_file()
    assert not asr_provenance_matches(manifest, args, audio, ja_srt, ja_meta)


def test_staged_translation_defers_stage_completed_until_after_wrapping(tmp_path, monkeypatch):
    import argparse

    import video_to_zh_srt as pipeline

    video = tmp_path / "clip.mp4"
    video.touch()
    work = tmp_path / "work"
    work.mkdir()
    ja_srt = work / "clip.ja.srt"
    ja_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n", encoding="utf-8")
    output = tmp_path / "clip.zh-s.srt"
    events_path = tmp_path / "events.jsonl"

    def fake_run(command, *_args, **_kwargs):
        out_path = Path(command[command.index("--output") + 1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n\n", encoding="utf-8")
        pipeline.atomic_write_json(pipeline.translation_review_path(out_path), {"review_count": 0, "cues": []})

    monkeypatch.setattr(pipeline, "run", fake_run)
    monkeypatch.setattr(
        pipeline,
        "wrap_srt_display_file",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("wrap failed")),
    )
    args = argparse.Namespace(
        translator="galtransl",
        target_language="zh-Hans",
        opencc_config="s2t",
        resume=False,
        glossary=None,
        no_glossary=True,
        context_size=None,
        translate_batch_size=None,
        display_wrap_max_chars=None,
        lead_out_seconds=0.35,
        min_display_seconds=1.1,
        queue_manifest=tmp_path / "queue.json",
    )
    log = JobLog(work / "pipeline.log")
    try:
        with EventWriter(events_path) as events, pytest.raises(OSError, match="wrap failed"):
            pipeline.process_translation_stage(
                args, video, output, work, ja_srt, log, events, CancellationToken(), 1, 1
            )
    finally:
        log.close()

    emitted = [json.loads(line)["event"] for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert "stage_failed" in emitted
    assert "stage_completed" not in emitted


def test_quality_report_path_is_scoped_by_target_language(tmp_path):
    import video_to_zh_srt as pipeline

    zh_s = pipeline.quality_report_path(tmp_path, "clip", "zh-Hans")
    zh_t = pipeline.quality_report_path(tmp_path, "clip", "zh-Hant")
    en = pipeline.quality_report_path(tmp_path, "clip", "en")
    assert zh_s == tmp_path / "clip.quality.txt"
    assert zh_t == tmp_path / "clip.zh-Hant.quality.txt"
    assert en == tmp_path / "clip.en.quality.txt"
    assert len({zh_s, zh_t, en}) == 3


def test_finished_job_key_reuses_verified_asr_manifest_models_after_asr_cache_hit(tmp_path, monkeypatch):
    import wave

    import video_to_zh_srt as pipeline

    anime_dir = tmp_path / "anime-model"
    anime_dir.mkdir()
    weights = anime_dir / "model.safetensors"
    weights.write_bytes(b"asr-v1")
    ws_model = tmp_path / "whisperseg.onnx"
    ws_model.write_bytes(b"ws-v1")
    aligner_dir = tmp_path / "aligner"
    aligner_dir.mkdir()
    (aligner_dir / "model.safetensors").write_bytes(b"aligner-v1")
    gal_model = tmp_path / "galtransl.gguf"
    gal_model.write_bytes(b"gal-v1")
    monkeypatch.setattr(pipeline, "QWEN_ALIGNER_MODEL", aligner_dir)
    monkeypatch.setattr(pipeline, "GALTRANSL_MODEL", gal_model)

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video-bytes")
    work_dir = tmp_path / "work"
    job_dir = work_dir / "clip"
    job_dir.mkdir(parents=True)
    out_dir = tmp_path / "out"
    manifest_file = tmp_path / "queue.json"
    pipeline.atomic_write_json(manifest_file, {
        "schema_version": 1, "run_id": "run-cache",
        "tasks": [{"task_id": "t1", "video": str(video)}],
    })

    audio = job_dir / "clip.wav"
    with wave.open(str(audio), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00")
    pipeline.write_audio_provenance(pipeline.audio_manifest_path(audio), video, audio)

    ja_srt = job_dir / "clip.ja.srt"
    ja_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n", encoding="utf-8")
    ja_meta = ja_srt.with_suffix(".srt.meta.json")
    ja_meta.write_text("{}", encoding="utf-8")

    # Seed a valid ASR manifest tied to asr-v1.
    seed_args = pipeline.argparse.Namespace(
        asr="anime", language="ja", min_cue_seconds=0.3,
        anime_text_model=str(anime_dir), anime_whisperseg_model=str(ws_model),
    )
    pipeline.write_asr_provenance(asr_manifest_path(ja_srt), seed_args, audio, ja_srt, ja_meta)

    monkeypatch.setattr(pipeline, "require_file", lambda *_: None)
    monkeypatch.setattr(pipeline.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(pipeline, "wrap_srt_display_file", lambda *_: 0)

    def fake_run(command, *_args, **_kwargs):
        # Replace ASR weights on disk during translation (after ASR cache hit, before finished.json is written).
        weights.write_bytes(b"asr-v2-replaced-after-asr-hit")
        out_path = Path(command[command.index("--output") + 1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n\n", encoding="utf-8")
        pipeline.atomic_write_json(pipeline.translation_review_path(out_path), {"review_count": 0, "cues": []})

    monkeypatch.setattr(pipeline, "run", fake_run)
    argv = [
        "pipeline", "--queue-manifest", str(manifest_file),
        "--work-dir", str(work_dir), "--output-dir", str(out_dir),
        "--anime-text-model", str(anime_dir), "--anime-whisperseg-model", str(ws_model),
        "--no-bilingual", "--no-copy-to-video-dir", "--no-glossary",
        "--resume", "--reuse-asr-models",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    pipeline.main()

    finished = pipeline.read_json_object(job_dir / "clip.zh-Hans.finished.json")
    assert finished is not None
    # finished.json must record asr-v1 (the verified ASR manifest model), NOT the new asr-v2 on disk!
    recorded_anime = finished["key"]["models"][1]
    assert recorded_anime != pipeline.model_identity(anime_dir)


def test_raw_translation_resume_defers_stage_skipped_until_after_wrapping(tmp_path, monkeypatch):
    import argparse

    import video_to_zh_srt as pipeline

    video = tmp_path / "clip.mp4"
    video.touch()
    work = tmp_path / "work"
    work.mkdir()
    ja_srt = work / "clip.ja.srt"
    ja_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n", encoding="utf-8")
    output = tmp_path / "clip.zh-s.srt"
    events_path = tmp_path / "events.jsonl"

    args = argparse.Namespace(
        translator="galtransl",
        target_language="zh-Hans",
        opencc_config="s2t",
        resume=True,
        glossary=None,
        no_glossary=True,
        context_size=None,
        translate_batch_size=None,
        display_wrap_max_chars=20,
        lead_out_seconds=0.35,
        min_display_seconds=1.1,
        queue_manifest=tmp_path / "queue.json",
    )

    # Seed verified raw translation checkpoint matching raw_identity.
    raw_path = work / "clip.zh-Hans.raw.srt"
    raw_review = pipeline.translation_review_path(raw_path)
    raw_manifest = raw_path.with_suffix(".json")
    raw_path.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n\n", encoding="utf-8")
    pipeline.atomic_write_json(raw_review, {"review_count": 0, "cues": []})
    raw_identity = pipeline.translation_provenance(args, ja_srt)
    raw_identity.pop("display_wrap_max_chars", None)
    raw_identity.pop("opencc_config", None)
    pipeline.atomic_write_json(raw_manifest, {
        "key": raw_identity,
        "srt": pipeline.hashed_output_identity(raw_path),
        "review": pipeline.hashed_output_identity(raw_review),
        "terms": None,
        "clean": True,
    })

    monkeypatch.setattr(
        pipeline,
        "wrap_srt_display_file",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("wrap failed on raw resume")),
    )
    log = JobLog(work / "pipeline.log")
    try:
        with EventWriter(events_path) as events, pytest.raises(OSError, match="wrap failed on raw resume"):
            pipeline.process_translation_stage(
                args, video, output, work, ja_srt, log, events, CancellationToken(), 1, 1
            )
    finally:
        log.close()

    emitted = [json.loads(line)["event"] for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert "stage_failed" in emitted
    assert "stage_skipped" not in emitted


@pytest.fixture
def staged_sample(tmp_path, monkeypatch):
    import video_to_zh_srt as pipeline
    from types import SimpleNamespace

    video, model = tmp_path / "sample.mp4", tmp_path / "translator.gguf"
    video.write_bytes(b"source")
    model.write_bytes(b"model")
    manifest = tmp_path / "tasks.json"
    pipeline.atomic_write_json(manifest, {
        "schema_version": 1, "run_id": "run",
        "tasks": [{"task_id": "task", "video": str(video)}],
    })
    events = tmp_path / "events.jsonl"
    work, out = tmp_path / "work", tmp_path / "out"
    sample = SimpleNamespace(video=video, model=model, work=work / "sample", events=events,
                             output=out / "sample.zh-s.srt", stages=[], reviews=0, release=lambda: None)
    monkeypatch.setattr(pipeline, "GALTRANSL_MODEL", model)
    monkeypatch.setattr(pipeline, "QWEN_ALIGNER_MODEL", tmp_path / "aligner")
    for name in ("aligner", "anime", "vad"):
        (tmp_path / name).write_bytes(name.encode())
    monkeypatch.setattr(pipeline.shutil, "which", lambda name: name if name == "ffmpeg" else None)
    monkeypatch.setattr(sys, "argv", [
        "pipeline", "--queue-manifest", str(manifest), "--event-log", str(events),
        "--work-dir", str(work), "--output-dir", str(out), "--no-bilingual", "--no-copy-to-video-dir",
        "--anime-text-model", str(tmp_path / "anime"), "--anime-whisperseg-model", str(tmp_path / "vad"),
        "--reuse-translation-model", "--resume",
    ])

    def extract(_video, dest, **kwargs):
        if kwargs["reuse_existing"]:
            return False
        sample.stages.append("extract")
        dest.write_bytes(b"identical audio")
        return True

    def run_stage(stage, command, *_args, **kwargs):
        sample.stages.append(stage)
        if stage == "asr":
            Path(command[3]).write_text(SRT_TWO_CUES, encoding="utf-8")
            Path(command[command.index("--meta-output") + 1]).write_text("{}")
        else:
            assert stage == "translate"
            output = Path(command[command.index("--output") + 1])
            output.write_text(SRT_TWO_CUES.replace("こんにちは", "你好"), encoding="utf-8")
            write_translation_review(output, [{"id": str(i)} for i in range(sample.reviews)])

    monkeypatch.setattr(pipeline, "extract_audio", extract)
    monkeypatch.setattr(pipeline, "run_stage_command", run_stage)
    monkeypatch.setattr(pipeline.StagedTranslation, "close", lambda _: sample.release())
    return sample


@pytest.fixture
def serial_japanese(staged_sample):
    sample = staged_sample
    sys.argv[1:3] = [str(sample.video), "--japanese-only"]
    sys.argv.remove("--reuse-translation-model")
    sample.output = sample.output.with_name("sample.ja.srt")
    return sample


@pytest.mark.parametrize("change", ["after_extract", "video", "audio", "model", "after_cleanup"])
def test_serial_japanese_rejects_changed_inputs(serial_japanese, monkeypatch, change):
    import video_to_zh_srt as pipeline

    sample = serial_japanese
    sys.argv.extend(["--cleanup-policy", "final_only"])
    audio = sample.work / "sample.wav"
    run_stage, extract, cleanup = pipeline.run_stage_command, pipeline.extract_audio, pipeline.cleanup_intermediate_files

    def extract_and_change(*args, **kwargs):
        assert kwargs["expected_source"] == pipeline.file_stat_identity(sample.video)
        result = extract(*args, **kwargs)
        if change == "after_extract":
            sample.video.write_bytes(b"replaced before ASR")
        return result

    def change_during_asr(stage, *args, **kwargs):
        run_stage(stage, *args, **kwargs)
        if change in ("video", "audio", "model"):
            {"video": sample.video, "audio": audio, "model": sample.video.parent / "anime"}[change].write_bytes(
                b"replaced during ASR"
            )

    def cleanup_and_change(*args):
        result = cleanup(*args)
        if change == "after_cleanup":
            sample.video.write_bytes(b"replaced after cleanup")
        return result

    monkeypatch.setattr(pipeline, "extract_audio", extract_and_change)
    monkeypatch.setattr(pipeline, "run_stage_command", change_during_asr)
    monkeypatch.setattr(pipeline, "cleanup_intermediate_files", cleanup_and_change)
    with pytest.raises(RuntimeError, match="changed"):
        main()
    assert not (sample.work / "sample.ja.finished.json").exists()
    events = [json.loads(line)["event"] for line in sample.events.read_text().splitlines()]
    assert "job_failed" in events and "job_completed" not in events
    if change != "after_cleanup":
        assert audio.exists() and not sample.output.exists()
        assert "stage_failed" in events and not asr_manifest_path(sample.work / "sample.ja.srt").exists()
    if change == "after_extract":
        assert sample.stages == ["extract"]


def test_serial_japanese_uses_verified_models_after_cache_hit(serial_japanese, monkeypatch):
    import video_to_zh_srt as pipeline

    sample = serial_japanese
    main()
    sample.output.unlink()
    sample.stages.clear()
    anime = sample.video.parent / "anime"
    initial = pipeline.model_identity(anime)
    original = pipeline.process_asr_stage

    def replace_after_hit(*args, **kwargs):
        original(*args, **kwargs)
        anime.write_bytes(b"new weights after cache hit")

    monkeypatch.setattr(pipeline, "process_asr_stage", replace_after_hit)
    main()
    assert not sample.stages
    record = json.loads((sample.work / "sample.ja.finished.json").read_text())
    assert record["key"]["models"][0] == initial != pipeline.model_identity(anime)
    monkeypatch.setattr(pipeline, "process_asr_stage", original)
    main()
    assert sample.stages == ["asr"]


def test_serial_japanese_accepts_explicit_wav_without_video_receipt(serial_japanese, monkeypatch):
    import video_to_zh_srt as pipeline

    sample = serial_japanese
    sample.work.mkdir(parents=True)
    (sample.work / "sample.wav").write_bytes(b"manual audio")
    sys.argv.remove("--resume")
    sys.argv.append("--reuse-existing-audio")
    monkeypatch.setattr(pipeline, "run", lambda *_: pytest.fail("unexpected extraction"))
    main()
    assert sample.stages == ["asr"] and sample.output.is_file()
    assert not (sample.work / "sample.ja.finished.json").exists()


def test_explicit_zero_seed_rejects_legacy_translation_and_finished_cache(staged_sample):
    import video_to_zh_srt as pipeline

    sample = staged_sample
    sys.argv.extend(["--translate-seed", "0"])
    main()
    for suffix, keys in (("finished", ("key", "settings")), ("translation", ()), ("raw", ("key",))):
        path = sample.work / f"sample.zh-Hans.{suffix}.json"
        record = json.loads(path.read_text())
        settings = record
        for key in keys:
            settings = settings[key]
        assert settings.pop("explicit_zero_seed") is True
        pipeline.atomic_write_json(path, record)
    sample.stages.clear()
    main()
    assert sample.stages == ["translate"]
    sample.stages.clear()
    main()
    assert not sample.stages


def test_staged_audio_replacement_during_asr_never_commits_or_reports_success(staged_sample, monkeypatch):
    import video_to_zh_srt as pipeline

    run_stage = pipeline.run_stage_command
    sample = staged_sample

    def replace_audio(stage, *args, **kwargs):
        run_stage(stage, *args, **kwargs)
        assert stage == "asr" and not kwargs["emit_completed"]
        (sample.work / "sample.wav").write_bytes(b"changed audio")

    monkeypatch.setattr(pipeline, "run_stage_command", replace_audio)
    with pytest.raises(SystemExit):
        main()
    assert not (sample.work / "sample.ja.srt.manifest.json").exists()
    events = [json.loads(line) for line in sample.events.read_text().splitlines()]
    assert [evt["event"] for evt in events if evt.get("stage") == "asr"] == ["stage_failed"]


@pytest.mark.parametrize("changed", ["video", "audio", "model", "output", "japanese", "review"])
def test_staged_queue_rejects_changes_before_final_output(staged_sample, changed):
    import video_to_zh_srt as pipeline

    sample = staged_sample
    sys.argv.extend(["--cleanup-policy", "final_only"])
    files = {"video": sample.video, "audio": sample.work / "sample.wav", "model": sample.model, "output": sample.output,
             "japanese": sample.work / "sample.ja.srt", "review": pipeline.translation_review_path(sample.output)}
    sample.release = lambda: files[changed].write_bytes(b"unexpected replacement")
    with pytest.raises((SystemExit, pipeline.TranslationSessionError)):
        pipeline.main()
    assert not list(sample.work.glob("*.finished.json"))
    assert (sample.work / "sample.wav").exists()
    assert "changed" in (sample.work / "pipeline.log").read_text()
    sample.release = lambda: None
    sample.stages.clear()
    pipeline.main()
    assert "job_started" in sample.events.read_text()
    assert "unexpected replacement" not in sample.output.read_text()
    assert list(sample.work.glob("*.finished.json"))


def test_staged_resume_retries_flagged_translation(staged_sample):
    sample = staged_sample
    sample.reviews = 1
    main()
    sample.stages.clear()
    sample.reviews = 0
    main()
    assert sample.stages == ["translate"]
    sample.stages.clear()
    main()
    assert not sample.stages


@pytest.mark.parametrize("replacement", [None, b"\xff", b'{"review_count":false,"cues":[]}',
                                          b'{"review_count":0,"cues":[{}]}'])
def test_staged_resume_repairs_invalid_review_from_verified_raw(staged_sample, replacement):
    from video_to_zh_srt import translation_review_path

    main()
    report = translation_review_path(staged_sample.output)
    original = report.read_bytes()
    if replacement is None:
        report.unlink()
    else:
        report.write_bytes(replacement)
    staged_sample.stages.clear()
    main()
    assert not staged_sample.stages
    assert report.read_bytes() == original


def test_missing_fresh_review_does_not_promote_or_clean_staged_translation(staged_sample, monkeypatch):
    import video_to_zh_srt as pipeline

    sample = staged_sample
    sys.argv.extend(["--cleanup-policy", "final_only"])
    sample.output.parent.mkdir()
    sample.output.write_bytes(b"previous subtitles")
    original = pipeline.run_stage_command

    def without_review(stage, command, *args, **kwargs):
        original(stage, command, *args, **kwargs)
        if stage == "translate":
            output = Path(command[command.index("--output") + 1])
            pipeline.translation_review_path(output).unlink()

    monkeypatch.setattr(pipeline, "run_stage_command", without_review)
    with pytest.raises(SystemExit):
        main()
    assert sample.output.read_bytes() == b"previous subtitles"
    assert not list(sample.work.glob("*.finished.json"))
    assert (sample.work / "sample.wav").exists()
    assert "invalid translation review" in (sample.work / "pipeline.log").read_text()


def test_reextraction_reuses_identical_audio_but_not_changed_video(staged_sample):
    sample = staged_sample
    sys.argv.extend(["--cleanup-policy", "delete_audio"])
    main()
    assert not (sample.work / "sample.wav").exists()
    sample.stages.clear()
    sys.argv.extend(["--context-size", "4"])
    main()
    assert sample.stages == ["extract", "translate"]
    sample.stages.clear()
    sample.video.write_bytes(b"another input")
    main()
    assert sample.stages[:2] == ["extract", "asr"]


@pytest.mark.parametrize("phase", ["asr", "translate"])
@pytest.mark.parametrize("profile", [4, 6])
def test_staged_preflight_failure_retains_task_and_traceback(staged_sample, monkeypatch, phase, profile):
    import video_to_zh_srt as pipeline

    def preflight(_args, stage, *_):
        if stage == phase:
            raise GpuMemoryError(f"{stage}: 4800 MiB free, 5120 MiB required")

    sys.argv.extend(["--vram-profile", str(profile)])
    monkeypatch.setattr(pipeline, "check_profile_memory", preflight)
    with pytest.raises(GpuMemoryError):
        main()
    failures = [event for event in map(json.loads, staged_sample.events.read_text().splitlines())
                if event["event"].endswith("_failed")]
    assert [event["event"] for event in failures] == ["stage_failed", "job_failed", "batch_failed"]
    assert all(event.get("error_key") == "gpu_memory" for event in failures)
    assert failures[0]["stage"] == phase
    assert failures[0]["task_id"] == failures[1]["task_id"] == "task"
    log = (staged_sample.work / "pipeline.log").read_text()
    assert "Traceback" in log and "GpuMemoryError" in log and "4800 MiB" in log
    staged_sample.stages.clear()
    monkeypatch.setattr(pipeline, "check_profile_memory", lambda *_: None)
    main()
    assert staged_sample.stages == (["asr", "translate"] if phase == "asr" else ["translate"])
    staged_sample.stages.clear()
    main()
    assert not staged_sample.stages


def test_quality_child_progress_matches_only_known_steps_and_reports_real_counts(tmp_path):
    script = ("for line in ['structure', 'vad', 'vad 1/4', 'vad 4/4', 'gaps', 'write', 'metrics', "
              "'bogus', 'write unexpected']: print('[quality]', line)")
    path = tmp_path / "events"
    with EventWriter(path) as events, JobLog(tmp_path / "log") as log:
        run_stage_command("quality", [sys.executable, "-c", script], log, events, CancellationToken(),
                          tmp_path / "sample.mp4", 1, 1)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    progress = [row for row in rows if row["event"] == "stage_progress"]
    assert [p["status_key"] for p in progress] == [
        "quality_structure", "quality_vad", "quality_vad", "quality_vad",
        "quality_gaps", "quality_write", "quality_metrics",
    ]
    assert progress[2]["status_args"] == {"current": 1, "total": 4}
    values = [r["progress"] for r in progress]
    assert values == sorted(values) and values[-1] < 1
    assert rows[-1]["event"] == "stage_completed"


@pytest.mark.parametrize("failure", ["quality", "copy", "corruption", "cleanup", "cancel", "receipt"])
def test_output_failures_leave_subtitles_retryable(staged_sample, monkeypatch, failure):
    import errno
    import video_to_zh_srt as pipeline

    sample = staged_sample
    sys.argv.remove("--no-copy-to-video-dir")
    sys.argv.extend(["--quality-report", "--cleanup-policy", "final_only", "--output-japanese"])
    cancel = sample.video.parent / "cancel"
    sys.argv.extend(["--cancel-file", str(cancel)])
    real_stage = pipeline.run_stage_command
    real_copy = pipeline.atomic_copy_file
    real_write = pipeline.atomic_write_json
    faulty = True

    def run_stage(stage, command, *args, **kwargs):
        if stage != "quality":
            return real_stage(stage, command, *args, **kwargs)
        if faulty and failure == "quality":
            raise OSError(errno.ENOSPC, "full")
        Path(command[command.index("--output") + 1]).write_text("report")
        sample.stages.append(stage)

    def copy(src, dst):
        if faulty and dst.parent == sample.video.parent:
            if failure == "copy":
                raise PermissionError(errno.EACCES, "access denied")
            if failure == "corruption":
                dst.write_text("truncated")
                return
            if failure == "cancel":
                cancel.touch()
        real_copy(src, dst)

    def save(path, data):
        if faulty and failure == "receipt" and path.name.endswith(".finished.json"):
            raise OSError(errno.ENOSPC, "full")
        real_write(path, data)

    monkeypatch.setattr(pipeline, "run_stage_command", run_stage)
    monkeypatch.setattr(pipeline, "atomic_copy_file", copy)
    monkeypatch.setattr(pipeline, "atomic_write_json", save)
    with monkeypatch.context() as patch:
        if failure == "cleanup":
            def fail(*_):
                raise PermissionError(errno.EACCES, "denied")
            patch.setattr(pipeline, "cleanup_intermediate_files", fail)
        if failure in ("quality", "receipt"):
            with pytest.raises(OSError) as exc:
                pipeline.main()
            assert exc.value.errno == errno.ENOSPC
        else:
            with pytest.raises(SystemExit) as exc:
                pipeline.main()
            assert exc.value.code == (130 if failure == "cancel" else 1)
    rows = [json.loads(line) for line in sample.events.read_text().splitlines()]
    names = [r["event"] for r in rows]
    assert ("job_cancelled" if failure == "cancel" else "job_failed") in names
    assert "job_completed" not in names and not list(sample.work.glob("*.finished.json"))
    assert sample.output.is_file()
    if failure != "receipt":
        assert (sample.work / "sample.wav").exists()
    steps = [r["status_key"] for r in rows if r["event"] == "job_progress"]
    assert steps[-1] == {"quality": "prepare_quality", "copy": "copy_srt", "corruption": "verify_outputs",
                         "cancel": "copy_srt", "cleanup": "cleanup", "receipt": "save_results"}[failure]
    faulty = False
    cancel.unlink(missing_ok=True)
    sample.stages.clear()
    pipeline.main()
    assert sample.stages == (["quality"] if failure == "quality" else [])
    assert (sample.video.parent / "sample.zh-s.srt").read_bytes() == sample.output.read_bytes()
    assert not (sample.work / "sample.wav").exists()
    assert list(sample.work.glob("*.finished.json"))
    rows = [json.loads(line) for line in sample.events.read_text().splitlines()]
    steps = [r["status_key"] for r in rows if r["event"] == "job_progress"]
    if failure in ("cleanup", "receipt"):
        assert steps == ["cleanup", "save_results"]
        assert not list(sample.work.glob("*.cleanup.json"))
    else:
        assert steps == ["prepare_quality", "export_ja", "copy_srt", "copy_ja", "verify_outputs", "cleanup", "save_results"]
    assert rows[-2]["event"] == "job_completed"
    log = (sample.work / "pipeline.log").read_text()
    assert "[output] verify_outputs finished" in log and "[output] save_results finished" in log


@pytest.mark.parametrize("kind,writable,transient", [
    (32, True, True), (33, True, True), (5, False, False), (5, True, True), (112, True, False),
])
def test_atomic_copy_only_retries_likely_lock_errors(tmp_path, monkeypatch, kind, writable, transient):
    from types import SimpleNamespace
    import atomic_io

    monkeypatch.setattr(atomic_io, "os", SimpleNamespace(name="nt", W_OK=2, access=lambda *_: writable))

    source, dest = tmp_path / "source", tmp_path / "dest"
    source.write_text("new")
    dest.write_text("old")
    replace = Path.replace
    attempts = []

    def locked(path, destination):
        attempts.append(path)
        if len(attempts) < 3:
            error = PermissionError("locked")
            error.winerror = kind
            raise error
        return replace(path, destination)

    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr(atomic_io.time, "sleep", lambda _: None)
    if transient:
        atomic_io.atomic_copy_file(source, dest)
        assert dest.read_text() == "new" and len(attempts) == 3
    else:
        with pytest.raises(PermissionError):
            atomic_io.atomic_copy_file(source, dest)
        assert dest.read_text() == "old" and len(attempts) == 1
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("changed", ["untouched", "intermediate", "output", "cancel"])
def test_cleanup_recovery_validates_outputs_and_never_deletes_replaced_files(staged_sample, monkeypatch, changed):
    import video_to_zh_srt as pipeline

    sample = staged_sample
    sys.argv.extend(["--cleanup-policy", "final_only"])
    original = pipeline.retry_busy
    intermediate = sample.work / "sample.ja.srt"
    token = sample.video.parent / "cancel"
    sys.argv.extend(["--cancel-file", str(token)])

    def interrupt(action, *, target=None):
        if target == intermediate:
            if changed == "cancel":
                token.touch()
            else:
                raise PermissionError("locked")
        original(action, target=target)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "retry_busy", interrupt)
        with pytest.raises(SystemExit) as exc:
            pipeline.main()
        assert exc.value.code == (130 if changed == "cancel" else 1)
    token.unlink(missing_ok=True)
    assert not (sample.work / "sample.wav").exists()
    pending = next(sample.work.glob("*.cleanup.json"))
    assert sample.output.exists() and not list(sample.work.glob("*.finished.json"))
    sample.stages.clear()
    foreign = sample.work / "unrelated.txt"
    foreign.write_text("unrelated")
    data = json.loads(pending.read_text())
    data["remaining"][foreign.name] = [0] * 5
    pipeline.atomic_write_json(pending, data)
    if changed == "intermediate":
        intermediate.write_text("changed since interruption")
        with pytest.raises(SystemExit):
            pipeline.main()
        assert intermediate.read_text() == "changed since interruption"
        assert not sample.stages and pending.exists()
        assert "Intermediates changed" in (sample.work / "pipeline.log").read_text()
    else:
        if changed == "output":
            sample.output.write_text("changed")
        pipeline.main()
        assert ("extract" in sample.stages) == (changed == "output")
        assert not intermediate.exists() and not pending.exists()
        assert list(sample.work.glob("*.finished.json"))
    assert foreign.read_text() == "unrelated"


def test_slow_operation_logs_once_without_inventing_event_progress(tmp_path, monkeypatch):
    import video_to_zh_srt as pipeline
    from types import SimpleNamespace

    written = threading.Event()
    done = threading.Event()

    class SlowClock:
        def wait(self, seconds):
            if seconds == 30:
                return False
            written.set()
            return done.wait(2)

        def set(self):
            done.set()

    monkeypatch.setattr(pipeline, "threading", SimpleNamespace(
        Lock=threading.Lock, Event=SlowClock, Thread=threading.Thread,
    ))
    path = tmp_path / "events"
    with JobLog(tmp_path / "log") as log, EventWriter(path) as events:
        with pipeline.output_operation(log, events, {}, "verify_outputs", CancellationToken()):
            assert written.wait(2)
    assert done.is_set()
    assert (tmp_path / "log").read_text().count("still running") == 1
    assert json.loads(path.read_text())["status_key"] == "verify_outputs"
