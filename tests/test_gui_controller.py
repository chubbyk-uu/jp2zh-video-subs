import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QEventLoop, QProcess, QTimer
from PySide6.QtWidgets import QApplication

from jp2zh_gui.controller import PipelineController
from jp2zh_gui.models import GuiConfig, GuiTask, TaskStatus


def application():
    return QApplication.instance() or QApplication([])


def video_task(path: Path) -> GuiTask:
    path.touch()
    return GuiTask(path)


def wait_for_queue(controller: PipelineController, timeout_ms: int = 5000) -> bool:
    loop = QEventLoop()
    completed = {"value": False}

    def done():
        completed["value"] = True
        loop.quit()

    controller.queue_finished.connect(done)
    QTimer.singleShot(timeout_ms, loop.quit)
    loop.exec()
    return completed["value"]


def write_success_pipeline(path: Path) -> None:
    path.write_text(
        """
import argparse, json
from pathlib import Path
p = argparse.ArgumentParser(add_help=False)
p.add_argument('input')
p.add_argument('--event-log', type=Path, required=True)
p.add_argument('--cancel-file')
args, _ = p.parse_known_args()
events = [
    {'event': 'batch_started'},
    {'event': 'stage_started', 'stage': 'extract', 'stage_index': 1, 'stage_total': 6},
    {'event': 'stage_completed', 'stage': 'extract', 'stage_index': 1, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'asr', 'stage_index': 2, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'translate', 'stage_index': 3, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'ass', 'stage_index': 4, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'quality', 'stage_index': 5, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'cleanup', 'stage_index': 6, 'stage_total': 6},
    {'event': 'job_completed', 'outputs': {'ass': str(Path(args.input).with_suffix('.zh.ass'))}},
    {'event': 'batch_completed'},
]
with args.event_log.open('w', encoding='utf-8') as handle:
    for event in events:
        handle.write(json.dumps(event) + '\\n')
        handle.flush()
print('fake pipeline completed', flush=True)
""".lstrip(),
        encoding="utf-8",
    )


def write_cancellable_pipeline(path: Path) -> None:
    path.write_text(
        """
import argparse, json, time
from pathlib import Path
p = argparse.ArgumentParser(add_help=False)
p.add_argument('input')
p.add_argument('--event-log', type=Path, required=True)
p.add_argument('--cancel-file', type=Path, required=True)
args, _ = p.parse_known_args()
with args.event_log.open('w', encoding='utf-8') as handle:
    handle.write(json.dumps({'event': 'stage_started', 'stage': 'asr', 'stage_index': 2, 'stage_total': 6}) + '\\n')
    handle.flush()
    while not args.cancel_file.exists():
        time.sleep(0.02)
    handle.write(json.dumps({'event': 'stage_cancelled', 'stage': 'asr', 'stage_index': 2, 'stage_total': 6}) + '\\n')
    handle.write(json.dumps({'event': 'batch_cancelled'}) + '\\n')
    handle.flush()
raise SystemExit(130)
""".lstrip(),
        encoding="utf-8",
    )


def write_progress_pipeline(path: Path) -> None:
    path.write_text(
        """
import argparse, json
from pathlib import Path
p = argparse.ArgumentParser(add_help=False)
p.add_argument('input')
p.add_argument('--event-log', type=Path, required=True)
p.add_argument('--cancel-file')
args, _ = p.parse_known_args()
events = [
    {'event': 'stage_started', 'stage': 'asr', 'stage_index': 2, 'stage_total': 6},
    {'event': 'stage_progress', 'stage': 'asr', 'stage_index': 2, 'stage_total': 6,
     'progress': 0.5, 'status': '正在进行 Anime 识别（5/10）',
     'status_key': 'anime_recognising', 'status_args': {'current': 5, 'total': 10}},
    {'event': 'stage_completed', 'stage': 'asr', 'stage_index': 2, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'translate', 'stage_index': 3, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'ass', 'stage_index': 4, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'quality', 'stage_index': 5, 'stage_total': 6},
    {'event': 'stage_skipped', 'stage': 'cleanup', 'stage_index': 6, 'stage_total': 6},
    {'event': 'job_completed', 'outputs': {}},
]
with args.event_log.open('w', encoding='utf-8') as handle:
    for event in events:
        handle.write(json.dumps(event, ensure_ascii=False) + '\\n')
        handle.flush()
""".lstrip(),
        encoding="utf-8",
    )


def test_controller_runs_queue_and_applies_jsonl_events(tmp_path):
    application()
    fake_pipeline = tmp_path / "fake_pipeline.py"
    write_success_pipeline(fake_pipeline)
    tasks = [video_task(tmp_path / "one.mp4"), GuiTask(tmp_path / "two.mp4")]
    config = GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work")
    controller = PipelineController(pipeline_script=fake_pipeline)
    logs = []
    controller.log_received.connect(logs.append)

    controller.start(tasks, config)

    assert wait_for_queue(controller)
    assert [task.status for task in tasks] == [TaskStatus.COMPLETED, TaskStatus.WAITING]
    tasks[1].video.touch()
    controller.start(tasks, config)
    assert wait_for_queue(controller)
    assert [task.status for task in tasks] == [TaskStatus.COMPLETED, TaskStatus.COMPLETED]
    assert all(task.progress_percent == 100 for task in tasks)
    assert tasks[0].outputs["ass"].name == "one.zh.ass"
    assert "fake pipeline completed" in "".join(logs)


def test_controller_preserves_review_count_and_report_on_completion(tmp_path):
    application()
    task = GuiTask(tmp_path / "one.mp4")
    controller = PipelineController()
    controller.current_task = task
    controller._apply_event({"event": "stage_warning", "review_count": 2})
    assert task.review_count == 2
    report = tmp_path / "one.review.json"
    controller._apply_event({"event": "job_completed", "review_count": 2,
                             "outputs": {"review": str(report)}})
    controller._process_finished(0, QProcess.ExitStatus.NormalExit)
    assert task.status == TaskStatus.COMPLETED
    assert task.review_count == 2 and task.outputs["review"] == report


def test_controller_rejects_colliding_queue_before_starting_or_writing(tmp_path):
    application()
    tasks = [GuiTask(tmp_path / "A" / "episode.mp4"), GuiTask(tmp_path / "B" / "episode.mkv")]
    config = GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work", recursive=True)
    controller = PipelineController()
    with pytest.raises(ValueError, match="collision"):
        controller.start(tasks, config)
    assert controller.process is None
    assert controller._runtime_dir is None
    assert all(task.status == TaskStatus.WAITING for task in tasks)
    assert not config.work_dir.exists()


def test_controller_applies_detailed_status_and_monotonic_stage_progress(tmp_path):
    application()
    fake_pipeline = tmp_path / "fake_pipeline.py"
    write_progress_pipeline(fake_pipeline)
    task = video_task(tmp_path / "one.mp4")
    controller = PipelineController(pipeline_script=fake_pipeline)
    seen = []
    controller.task_updated.connect(
        lambda updated: seen.append((updated.detail_key, dict(updated.detail_args), updated.progress_percent))
    )

    controller.start(
        [task],
        GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work"),
    )

    assert wait_for_queue(controller)
    assert ("anime_recognising", {"current": 5, "total": 10}, 32) in seen
    assert task.status == TaskStatus.COMPLETED


def test_controller_cancel_stops_after_current_and_leaves_rest_waiting(tmp_path):
    application()
    fake_pipeline = tmp_path / "fake_pipeline.py"
    write_cancellable_pipeline(fake_pipeline)
    tasks = [video_task(tmp_path / name) for name in ("one.mp4", "two.mp4")]
    config = GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work")
    controller = PipelineController(pipeline_script=fake_pipeline)

    controller.start(tasks, config)
    QTimer.singleShot(150, controller.cancel)

    assert wait_for_queue(controller)
    assert tasks[0].status == TaskStatus.CANCELLED
    assert tasks[1].status == TaskStatus.WAITING
    assert not controller.is_running


def test_controller_treats_crash_exit_as_failure_even_with_zero_exit_code(tmp_path):
    application()
    task = GuiTask(tmp_path / "one.mp4")
    controller = PipelineController()
    controller.tasks = [task]
    controller.current_task = task
    task.status = TaskStatus.RUNNING

    controller._process_finished(0, QProcess.ExitStatus.CrashExit)

    assert task.status == TaskStatus.FAILED
    assert task.error_key == "process_crashed"
    assert task.error == ""


def test_controller_removes_its_runtime_directory_after_queue(tmp_path):
    application()
    fake_pipeline = tmp_path / "fake_pipeline.py"
    write_success_pipeline(fake_pipeline)
    controller = PipelineController(pipeline_script=fake_pipeline)

    controller.start(
        [video_task(tmp_path / "one.mp4")],
        GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work"),
    )
    runtime_dir = controller._runtime_dir

    assert runtime_dir is not None and runtime_dir.is_dir()
    assert wait_for_queue(controller)
    assert not runtime_dir.exists()
    assert controller._runtime_dir is None


@pytest.mark.parametrize("cancel", [False, True])
def test_relative_gui_paths_work_from_a_different_launch_directory(tmp_path, monkeypatch, cancel):
    application()
    launch = tmp_path / "launch"
    launch.mkdir()
    monkeypatch.chdir(launch)
    fake_pipeline = tmp_path / "fake.py"
    (write_cancellable_pipeline if cancel else write_success_pipeline)(fake_pipeline)
    controller = PipelineController(pipeline_script=fake_pipeline)
    task = video_task(Path("one.mp4"))
    config = GuiConfig(output_dir=Path("out"), work_dir=Path("work"))
    controller.start([task], config)
    runtime_dir = controller._runtime_dir
    assert controller.config.work_dir == launch / "work"
    assert controller.config.output_dir == launch / "out"
    assert controller.event_path.is_absolute() and controller.cancel_path.is_absolute()
    assert task.video == launch / "one.mp4"
    assert config.work_dir == Path("work")  # Caller-owned configuration stays unchanged.
    if cancel:
        QTimer.singleShot(150, controller.cancel)
    assert wait_for_queue(controller)
    assert task.status == (TaskStatus.CANCELLED if cancel else TaskStatus.COMPLETED)
    if not cancel:
        assert task.outputs["ass"] == launch / "one.zh.ass"
    assert not runtime_dir.exists()


def test_cancel_during_queue_transition_stops_the_next_task(tmp_path):
    application()
    controller = PipelineController()
    controller._runtime_dir = tmp_path / "queue"
    task = video_task(tmp_path / "waiting.mp4")
    controller.tasks = [task]
    assert controller.is_running
    controller.cancel()
    controller._start_next_task()
    assert task.status == TaskStatus.WAITING
    assert not controller.is_running


def test_final_unterminated_event_applied_after_split_utf8(tmp_path):
    application()
    controller = PipelineController()
    task = GuiTask(tmp_path / "video.mp4")
    controller.current_task = task
    controller.event_path = tmp_path / "events"
    raw = '{"event":"job_completed","review_count":3,"outputs":{"ass":"日.ass"}}'.encode()
    split = raw.index("日".encode()) + 1
    controller.event_path.write_bytes(raw[:split])
    controller._read_events()
    with controller.event_path.open("ab") as stream:
        stream.write(raw[split:])
    controller._read_events(final=True)
    assert task.review_count == 3
    assert task.outputs["ass"].name == "日.ass"


def test_staged_queue_updates_tasks_by_id_and_preserves_success_on_partial_failure(tmp_path):
    application()
    worker = tmp_path / "worker.py"
    worker.write_text("""
import json
import sys
from pathlib import Path
args = sys.argv
queue = json.loads(Path(args[args.index('--queue-manifest')+1]).read_text(encoding='utf-8'))
event = Path(args[args.index('--event-log')+1])
with event.open('w', encoding='utf-8') as handle:
    for idx in (1, 0):
        task = queue['tasks'][idx]
        for name in ('job_started', 'job_completed' if idx == 0 else 'job_failed'):
            handle.write(json.dumps(dict(event=name, run_id=queue['run_id'], task_id=task['task_id']))+'\\n')
raise SystemExit(1)
""", encoding="utf-8")
    tasks = [video_task(tmp_path / "A.mp4"), video_task(tmp_path / "bad.mp4")]
    controller = PipelineController(pipeline_script=worker)
    config = GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work", staged_queue=True, extraction_workers=2)
    controller.start(tasks, config)
    assert wait_for_queue(controller)
    assert [task.status for task in tasks] == [TaskStatus.COMPLETED, TaskStatus.FAILED]
    assert not controller.is_running


def test_staged_queue_cancel_file_stops_pending_tasks(tmp_path):
    application()
    worker = tmp_path / "worker.py"
    worker.write_text("""
import sys
import time
from pathlib import Path
args = sys.argv
cancel = Path(args[args.index('--cancel-file')+1])
while not cancel.exists():
    time.sleep(.01)
raise SystemExit(130)
""", encoding="utf-8")
    tasks = [video_task(tmp_path / "A.mp4"), video_task(tmp_path / "B.mp4")]
    controller = PipelineController(pipeline_script=worker)
    controller.start(tasks, GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work", staged_queue=True))
    controller.cancel()
    assert wait_for_queue(controller)
    assert all(task.status == TaskStatus.WAITING for task in tasks)


@pytest.mark.parametrize("staged", [False, True])
def test_gpu_memory_failure_stops_queue_with_remaining_jobs_waiting(tmp_path, staged):
    application()
    worker = tmp_path / "worker.py"
    worker.write_text("""
import json
import sys
from pathlib import Path
args = sys.argv
event = Path(args[args.index('--event-log') + 1])
fields = {}
if '--queue-manifest' in args:
    queue = json.loads(Path(args[args.index('--queue-manifest') + 1]).read_text(encoding='utf-8'))
    fields = dict(run_id=queue['run_id'], task_id=queue['tasks'][0]['task_id'])
with event.open('w', encoding='utf-8') as handle:
    if fields:
        handle.write(json.dumps(dict(event='job_started', run_id=queue['run_id'], task_id=queue['tasks'][1]['task_id']))+'\\n')
    for name in ('job_started', 'job_failed', 'batch_failed'):
        handle.write(json.dumps(dict(event=name, error='CUDA out of memory', **fields))+'\\n')
raise SystemExit(1)
""", encoding="utf-8")
    tasks = [video_task(tmp_path / "A.mp4"), video_task(tmp_path / "B.mp4")]
    controller = PipelineController(pipeline_script=worker)
    controller.start(tasks, GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work", staged_queue=staged))
    assert wait_for_queue(controller)
    assert controller.gpu_memory_failed
    assert [task.status for task in tasks] == [TaskStatus.FAILED, TaskStatus.WAITING]
    assert tasks[0].task_id in controller.interrupted_task_ids


def test_staged_queue_startup_failure_marks_waiting_tasks_failed(tmp_path):
    application()
    worker = tmp_path / "worker.py"
    worker.write_text("import sys; sys.exit(2)\n", encoding="utf-8")
    tasks = [video_task(tmp_path / "A.mp4"), video_task(tmp_path / "B.mp4")]
    controller = PipelineController(pipeline_script=worker)
    controller.start(tasks, GuiConfig(output_dir=tmp_path / "out", work_dir=tmp_path / "work", staged_queue=True))
    assert wait_for_queue(controller)
    assert [task.status for task in tasks] == [TaskStatus.FAILED, TaskStatus.FAILED]
    assert all(task.error_key == "exit_code" and task.error_args == {"code": 2} for task in tasks)


def test_staged_progress_excludes_fast_completed_tasks_from_stage_denominator(tmp_path):
    application()
    tasks = [video_task(tmp_path / name) for name in ("done.mp4", "one.mp4", "two.mp4")]
    controller = PipelineController()
    controller._runtime_dir = tmp_path / "run1"
    controller._batch_tasks = {str(task.task_id): task for task in tasks}
    seen = []
    controller.staged_progress.connect(lambda stage, done, total: seen.append((stage, done, total)))

    run_id = controller._runtime_dir.name
    controller._apply_event({"event": "job_completed", "run_id": run_id, "task_id": tasks[0].task_id, "outputs": {}})
    controller._apply_event({"event": "stage_completed", "run_id": run_id, "task_id": tasks[1].task_id, "stage": "extract"})
    controller._apply_event({"event": "stage_completed", "run_id": run_id, "task_id": tasks[2].task_id, "stage": "extract"})

    assert seen == [("extract", 1, 2), ("extract", 2, 2)]


def test_staged_progress_excludes_upstream_failed_tasks_from_later_stage_denominator(tmp_path):
    application()
    tasks = [video_task(tmp_path / name) for name in ("bad.mp4", "one.mp4", "two.mp4")]
    controller = PipelineController()
    controller._runtime_dir = tmp_path / "run2"
    controller._batch_tasks = {str(task.task_id): task for task in tasks}
    seen = []
    controller.staged_progress.connect(lambda stage, done, total: seen.append((stage, done, total)))

    run_id = controller._runtime_dir.name
    controller._apply_event({"event": "stage_started", "run_id": run_id, "task_id": tasks[0].task_id, "stage": "extract"})
    controller._apply_event({"event": "stage_failed", "run_id": run_id, "task_id": tasks[0].task_id, "stage": "extract", "error": "corrupt"})
    controller._apply_event({"event": "job_failed", "run_id": run_id, "task_id": tasks[0].task_id, "error": "corrupt"})
    controller._apply_event({"event": "stage_completed", "run_id": run_id, "task_id": tasks[1].task_id, "stage": "extract"})
    controller._apply_event({"event": "stage_completed", "run_id": run_id, "task_id": tasks[2].task_id, "stage": "extract"})

    controller._apply_event({"event": "stage_completed", "run_id": run_id, "task_id": tasks[1].task_id, "stage": "asr"})
    controller._apply_event({"event": "stage_completed", "run_id": run_id, "task_id": tasks[2].task_id, "stage": "asr"})

    asr_updates = [entry for entry in seen if entry[0] == "asr"]
    assert asr_updates == [("asr", 1, 2), ("asr", 2, 2)]


def test_staged_memory_preflight_error_includes_interrupted_task(tmp_path):
    application()
    controller = PipelineController()
    task = video_task(tmp_path / "A.mp4")
    controller._runtime_dir = tmp_path / "run"
    controller._batch_tasks = {task.task_id: task}
    fields = dict(run_id="run", error_key="gpu_memory", error="translate: 4800 MiB free, 5120 MiB required")
    controller._apply_event(dict(event="job_failed", task_id=task.task_id, **fields))
    controller._apply_event(dict(event="batch_failed", **fields))
    assert controller.gpu_memory_failed
    assert task.task_id in controller.interrupted_task_ids


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_last_task_waits_for_real_worker_exit(tmp_path, staged, exit_code):
    application()
    controller = PipelineController()
    tasks = [video_task(tmp_path / f"movie{i}.mp4") for i in range(4)]
    controller.tasks = tasks
    controller._runtime_dir = tmp_path / "runtime"
    controller._runtime_dir.mkdir()
    if staged:
        controller._batch_tasks = {t.task_id: t for t in tasks}
    else:
        controller.current_task = tasks[-1]
    for t in tasks[:-1]:
        t.status = TaskStatus.COMPLETED
    seen = []
    controller.overall_progress_changed.connect(seen.append)
    task = tasks[-1]

    def emit(event, **kwargs):
        controller._apply_event(dict(event=event, task_id=task.task_id, run_id="runtime", **kwargs))

    emit("job_started", log_path=str(tmp_path / "pipeline.log"))
    emit("stage_started", stage="quality", status_key="generate_quality")
    assert task.progress_percent == 95
    emit("stage_progress", stage="quality", status_key="quality_gaps", progress=0.65)
    assert 95 <= task.progress_percent < 98
    emit("stage_completed", stage="quality")
    assert task.progress_percent == 97 and task.operation_started is None
    emit("job_progress", status_key="copy_ja")
    assert task.progress_percent == 97
    emit("job_progress", status_key="verify_outputs")
    assert task.progress_percent == 98
    emit("stage_skipped", stage="cleanup", reason="keep_all")
    assert task.detail_key == "verify_outputs"
    emit("job_progress", status_key="save_results")
    assert task.progress_percent == 99
    emit("job_completed", outputs={"ja_srt": "a.srt"})
    assert task.status == TaskStatus.RUNNING and task.detail_key == "waiting_exit"
    assert task.log_path == tmp_path / "pipeline.log"
    assert task.progress_percent == 99 and max(seen) == 99
    controller._process_finished(exit_code, QProcess.ExitStatus.NormalExit)
    application().processEvents()
    assert task.status == (TaskStatus.COMPLETED if exit_code == 0 else TaskStatus.FAILED)
    assert seen[-1] == (100 if exit_code == 0 else 99)
    assert task.operation_started is None
    task.reset_for_retry()
    assert not task.outputs and task.log_path is None and not task.job_completed and task.progress_percent == 0


def test_zero_exit_without_completion_is_not_success(tmp_path):
    application()
    controller = PipelineController()
    task = video_task(tmp_path / "movie.mp4")
    controller.tasks = [task]
    controller.current_task = task
    controller._apply_event({"event": "job_progress", "status_key": "verify_outputs",
                             "outputs": {"srt": "partial.srt"}})
    controller._process_finished(0, QProcess.ExitStatus.NormalExit)
    assert task.status == TaskStatus.FAILED and task.error_key == "incomplete"
    assert task.outputs["srt"] == Path("partial.srt") and task.progress_percent == 98
    application().processEvents()


def test_disabled_stages_do_not_overwrite_japanese_status_or_staged_counts(tmp_path):
    application()
    controller = PipelineController()
    task = video_task(tmp_path / "movie.mp4")
    controller.config = GuiConfig(japanese_only=True, staged_queue=True)
    controller._runtime_dir = tmp_path / "run"
    controller._batch_tasks = {task.task_id: task}
    counts = []
    controller.staged_progress.connect(lambda *args: counts.append(args))
    base = {"task_id": task.task_id, "run_id": "run"}
    controller._apply_event({**base, "event": "stage_completed", "stage": "asr"})
    for stage in ("translate", "ass", "quality"):
        controller._apply_event({**base, "event": "stage_skipped", "stage": stage, "reason": "disabled"})
    assert task.stage == "asr" and task.progress_percent == 60
    assert counts == [("asr", 1, 1)]


def test_timeouts_ignore_duplicate_progress_and_reset_on_real_advance(tmp_path, monkeypatch):
    import jp2zh_gui.models as models
    from types import SimpleNamespace

    application()
    controller = PipelineController()
    task = video_task(tmp_path / "movie.mp4")
    controller.current_task = task
    now = 0
    monkeypatch.setattr(models, "time", SimpleNamespace(monotonic=lambda: now))
    controller._apply_event({"event": "stage_started", "stage": "quality"})
    payload = dict(event="stage_progress", stage="quality", status_key="quality_vad", progress=0.1,
                   status_args={"current": 1, "total": 10})
    controller._apply_event(payload)
    now = 50
    task.update_elapsed()
    assert task.warning_level == 0 and task.operation_seconds == 50
    now = 100
    controller._apply_event(payload)
    task.update_elapsed()
    assert task.warning_level == 1
    now = 301
    task.update_elapsed()
    assert task.warning_level == 2
    controller._apply_event({**payload, "status_args": {"current": 2, "total": 10}, "progress": 0.2})
    task.update_elapsed()
    assert task.operation_seconds == 301 and task.warning_level == 0
    controller._apply_event({"event": "stage_completed", "stage": "quality"})
    now = 1000
    task.update_elapsed()
    assert task.warning_level == 0 and task.operation_started is None
    controller._apply_event({"event": "job_progress", "status_key": "copy_ass"})
    now = 1030
    task.update_elapsed()
    assert task.warning_level == 1 and task.operation_seconds == 30
    controller._apply_event({"event": "job_cancelled"})
    assert task.warning_level == 0 and task.operation_started is None


def test_job_start_and_review_warning_are_visible_before_stage_changes(tmp_path):
    application()
    controller = PipelineController()
    task = video_task(tmp_path / "movie.mp4")
    controller.current_task = task
    seen = []
    controller.task_updated.connect(lambda t: seen.append((t.status, t.log_path, t.review_count)))
    path = tmp_path / "pipeline.log"
    controller._apply_event({"event": "job_started", "log_path": str(path)})
    controller._apply_event({"event": "stage_warning", "review_count": 3})
    assert seen == [(TaskStatus.RUNNING, path, 0), (TaskStatus.RUNNING, path, 3)]
