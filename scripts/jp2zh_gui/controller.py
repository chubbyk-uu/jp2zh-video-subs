"""QProcess controller bridging the GUI queue to the existing pipeline CLI."""
from __future__ import annotations

import codecs
import json
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QTimer, Signal

from atomic_io import atomic_write_text
from pipeline_runtime import is_gpu_memory_error

from .models import GuiConfig, GuiTask, PIPELINE_SCRIPT, PROJECT_ROOT, TaskStatus, queue_percent
from .process_utils import hide_windows_console


class PipelineController(QObject):
    task_updated = Signal(object)
    log_received = Signal(str)
    overall_progress_changed = Signal(int)
    running_changed = Signal(bool)
    queue_finished = Signal()
    staged_progress = Signal(str, int, int)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        pipeline_script: Path = PIPELINE_SCRIPT,
        python_executable: Path | str = sys.executable,
    ) -> None:
        super().__init__(parent)
        self.pipeline_script = pipeline_script
        self.python_executable = python_executable
        self.tasks: list[GuiTask] = []
        self.config = GuiConfig()
        self.process: QProcess | None = None
        self.current_task: GuiTask | None = None
        self.event_path: Path | None = None
        self.cancel_path: Path | None = None
        self._log_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._event_offset = 0
        self._event_buffer = b""
        self._stop_after_current = False
        self._runtime_dir: Path | None = None
        self._batch_tasks: dict[str, GuiTask] = {}
        self._stage_done: dict[str, set[str]] = {}
        self._fast_completed: set[str] = set()
        self._batch_error = ""
        self._gpu_memory_failed = False
        self._interrupted_task_ids: set[str] = set()
        self._event_timer = QTimer(self)
        self._event_timer.setInterval(100)
        self._event_timer.timeout.connect(self._read_events)

    @property
    def is_running(self) -> bool:
        return self._runtime_dir is not None

    @property
    def gpu_memory_failed(self) -> bool:
        return self._gpu_memory_failed

    @property
    def interrupted_task_ids(self) -> frozenset[str]:
        return frozenset(self._interrupted_task_ids)

    def start(self, tasks: list[GuiTask], config: GuiConfig) -> None:
        if self.is_running:
            raise RuntimeError("Pipeline queue is already running")
        config = replace(config, output_dir=config.output_dir.expanduser().resolve(),
                         work_dir=config.work_dir.expanduser().resolve())
        config.validate_queue_paths(tasks)
        for task in tasks:
            task.video = task.video.expanduser().resolve()
        self.tasks = tasks
        self.config = config
        self._stop_after_current = False
        self._gpu_memory_failed = False
        self._interrupted_task_ids.clear()
        # Poll control events locally even when work/output are on a slow network drive.
        for task in tasks:
            if task.status == TaskStatus.WAITING:
                task.diagnostics = {
                    "profile_gib": config.vram_profile, "asr": config.asr.value,
                    "translator": None if config.japanese_only else config.translator.value,
                    "target": "ja" if config.japanese_only else config.target_language.value,
                    "staged": config.staged_queue, "quality": config.quality_report,
                    "copy": config.copy_to_video_dir, "cleanup": config.cleanup_policy.value,
                }
        self._runtime_dir = Path(tempfile.mkdtemp(prefix="jp2zh-queue-")).resolve()
        self.running_changed.emit(True)
        if config.staged_queue:
            try:
                self._start_staged_queue()
            except (OSError, ValueError, RuntimeError):
                self._finish_queue()
                raise
        else:
            self._start_next_task()

    def _start_staged_queue(self) -> None:
        self._stage_done.clear()
        self._fast_completed.clear()
        self._batch_error = ""
        self._batch_tasks = {
            str(task.task_id): task for task in self.tasks
            if task.status == TaskStatus.WAITING and task.source_available
        }
        if not self._batch_tasks:
            self._finish_queue()
            return
        assert self._runtime_dir is not None
        manifest = self._runtime_dir / "queue.json"
        self.event_path = self._runtime_dir / "queue.events.jsonl"
        self.cancel_path = self._runtime_dir / "queue.cancel.requested"
        atomic_write_text(manifest, json.dumps({
            "schema_version": 1, "run_id": self._runtime_dir.name,
            "tasks": [{"task_id": task_id, "video": str(task.video)}
                      for task_id, task in self._batch_tasks.items()],
        }, ensure_ascii=False))
        first_task = next(iter(self._batch_tasks.values()))
        command = self.config.build_command(
            first_task.video, self.event_path, self.cancel_path,
            python_executable=self.python_executable, pipeline_script=self.pipeline_script,
        )
        command[2:3] = ["--queue-manifest", str(manifest), "--extract-workers",
                         str(self.config.extraction_workers), "--reuse-asr-models",
                         "--queue-parent-pid", str(os.getpid())]
        if not self.config.japanese_only:
            command.append("--reuse-translation-model")
        self._launch(command)

    def cancel(self) -> None:
        if not self.is_running:
            return
        already_requested = self._stop_after_current
        self._stop_after_current = True
        if self.cancel_path is None:
            return
        if self._batch_tasks and self.process is not None and not already_requested:
            process = self.process
            QTimer.singleShot(30000, lambda: self._stop_hung_staged_process(process))
        try:
            self.cancel_path.parent.mkdir(parents=True, exist_ok=True)
            self.cancel_path.touch(exist_ok=True)
        except OSError as exc:
            self.log_received.emit("\n" + self.tr("Could not write cancellation file: {error}").format(error=exc) + "\n")
            return
        self.log_received.emit("\n" + self.tr("Cancellation requested; waiting for the current stage to exit safely…") + "\n")

    def _stop_hung_staged_process(self, process: QProcess) -> None:
        if self.process is process and self._stop_after_current and process.state() != QProcess.ProcessState.NotRunning:
            process.kill()

    def _start_next_task(self) -> None:
        if self._stop_after_current:
            self._finish_queue()
            return
        task = next((item for item in self.tasks if item.status == TaskStatus.WAITING and item.source_available), None)
        if task is None:
            self._finish_queue()
            return

        assert self._runtime_dir is not None
        self.current_task = task
        task.status = TaskStatus.RUNNING
        task.error = ""
        task.error_key = ""
        task.error_args.clear()
        task.stage = None
        task.stage_index = 0
        task.completed_stages = 0
        task.review_count = 0
        task.detail_key = ""
        task.detail_args.clear()
        try:
            self._start_task(task)
        except (OSError, ValueError, RuntimeError) as exc:
            task.error = str(exc)
            self._process_error(QProcess.ProcessError.FailedToStart)

    def _start_task(self, task: GuiTask) -> None:
        self._log_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.event_path = self._runtime_dir / f"{task.task_id}.events.jsonl"
        self.cancel_path = self._runtime_dir / f"{task.task_id}.cancel.requested"
        self.event_path.unlink(missing_ok=True)
        self.cancel_path.unlink(missing_ok=True)
        self._event_offset = 0
        self._event_buffer = b""
        self.task_updated.emit(task)
        self._emit_overall_progress()

        command = self.config.build_command(
            task.video,
            self.event_path,
            self.cancel_path,
            python_executable=self.python_executable,
            pipeline_script=self.pipeline_script,
        )
        self.log_received.emit("\n" + self.tr("▶ Starting: {video}").format(video=task.video) + "\n")
        self._launch(command)

    def _launch(self, command: list[str]) -> None:
        self._log_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._event_offset = 0
        self._event_buffer = b""
        process = QProcess(self)
        hide_windows_console(process)
        process.setWorkingDirectory(str(PROJECT_ROOT))
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.readyReadStandardOutput.connect(self._read_process_output)
        process.finished.connect(self._process_finished)
        process.errorOccurred.connect(self._process_error)
        self.process = process
        self._event_timer.start()
        process.start(command[0], command[1:])

    def _read_process_output(self) -> None:
        if self.process is None:
            return
        data = bytes(self.process.readAllStandardOutput())
        if data:
            self.log_received.emit(self._log_decoder.decode(data))

    def _read_events(self, final: bool = False) -> None:
        if self.event_path is None or not self.event_path.exists():
            return
        try:
            with self.event_path.open("rb") as handle:
                handle.seek(self._event_offset)
                data = handle.read()
                self._event_offset = handle.tell()
        except OSError:
            return
        chunks = (self._event_buffer + data).split(b"\n")
        self._event_buffer = b"" if final else chunks.pop()
        for raw_line in chunks:
            if not raw_line:
                continue
            try:
                payload = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.log_received.emit("\n" + self.tr("Could not parse pipeline event: {error}").format(error=exc) + "\n")
                continue
            self._apply_event(payload)

    def _apply_event(self, payload: dict) -> None:
        if self._batch_tasks:
            if self._runtime_dir is None or payload.get("run_id") != self._runtime_dir.name:
                return
            if payload.get("event") == "batch_failed" and payload.get("error"):
                self._batch_error = str(payload["error"])
                self.log_received.emit(self._batch_error + "\n")
            task = self._batch_tasks.get(payload.get("task_id"))
        else:
            task = self.current_task
        if payload.get("error_key") == "gpu_memory" or (
            payload.get("event") in ("stage_failed", "job_failed")
            and is_gpu_memory_error(str(payload.get("error") or ""))
        ):
            self._gpu_memory_failed = True
            if task is not None:
                self._interrupted_task_ids.add(task.task_id)
        if task is None:
            return
        event = payload.get("event")
        if payload.get("log_path"):
            task.log_path = Path(payload["log_path"])
        if payload.get("error_code"):
            task.error_code = str(payload["error_code"])
        previous = task.detail_key, task.stage_progress, task.detail_args.get("current", 0)
        if event == "job_started":
            task.status = TaskStatus.RUNNING
        elif event == "job_progress":
            task.status = TaskStatus.RUNNING
            task.detail_key = str(payload.get("status_key") or "")
            task.detail_args.clear()
            task.detail = ""
            task.outputs.update({key: Path(path) for key, path in payload.get("outputs", {}).items()})
        elif event == "stage_started":
            task.status = TaskStatus.RUNNING
            task.stage = payload.get("stage")
            task.stage_index = int(payload.get("stage_index", task.stage_index))
            task.stage_total = int(payload.get("stage_total", task.stage_total))
            task.stage_progress = 0.0
            task.detail_key = str(payload.get("status_key") or "")
            task.detail_args = dict(payload.get("status_args") or {})
            task.detail = str(payload.get("status") or "")
        elif event == "stage_progress":
            task.stage = payload.get("stage", task.stage)
            task.stage_index = int(payload.get("stage_index", task.stage_index))
            task.stage_total = int(payload.get("stage_total", task.stage_total))
            task.stage_progress = max(
                task.stage_progress,
                min(1.0, max(0.0, float(payload.get("progress", task.stage_progress)))),
            )
            task.detail_key = str(payload.get("status_key") or task.detail_key)
            task.detail_args = dict(payload.get("status_args", task.detail_args) or {})
            task.detail = str(payload.get("status") or task.detail)
        elif event in ("stage_completed", "stage_skipped"):
            stage = payload.get("stage")
            if event == "stage_skipped" and (
                payload.get("reason") in ("disabled", "keep_all")
                or (self.config.japanese_only and stage in ("translate", "ass"))
            ):
                if self._batch_tasks:
                    self._stage_done.setdefault(stage, set()).add(str(task.task_id))
                return
            task.stage = stage
            task.stage_index = int(payload.get("stage_index", task.stage_index))
            task.stage_total = int(payload.get("stage_total", task.stage_total))
            task.completed_stages = max(task.completed_stages, task.stage_index)
            task.stage_progress = 1.0
            task.detail_key = "waiting_next"
            task.detail_args.clear()
            task.detail = ""
        elif event == "stage_failed":
            task.error_key = "stage_failed"
            task.error = str(payload.get("error") or "")
        elif event == "stage_cancelled":
            task.status = TaskStatus.CANCELLED
        elif event == "job_completed":
            task.outputs = {key: Path(value) for key, value in payload.get("outputs", {}).items()}
            task.review_count = int(payload.get("review_count", 0))
            task.no_japanese_cues = bool(payload.get("no_japanese_cues", False))
            task.job_completed = True
            if self._batch_tasks and task.stage is None:
                self._fast_completed.add(str(task.task_id))
            if self._batch_tasks and any(
                other is not task and other.status != TaskStatus.COMPLETED for other in self._batch_tasks.values()
            ):
                task.status = TaskStatus.COMPLETED
            else:
                # The final worker can still crash while releasing resources.
                task.status = TaskStatus.RUNNING
                task.detail_key = "waiting_exit"
                task.detail_args.clear()
        elif event == "stage_warning":
            task.review_count = int(payload.get("review_count", 0))
        elif event == "job_cancelled":
            task.status = TaskStatus.CANCELLED
        elif event == "job_failed":
            if self._batch_tasks:
                task.status = TaskStatus.FAILED
            task.error_key = "job_failed"
            task.error = str(payload.get("error") or "")
        if event in ("stage_completed", "stage_skipped", "stage_failed", "stage_cancelled", "job_failed", "job_cancelled"):
            task.stop_operation()
        elif event in ("job_progress", "job_completed", "stage_started", "stage_progress"):
            if task.status == TaskStatus.RUNNING and (
                event in ("job_progress", "job_completed") or task.stage in ("ass", "quality", "cleanup")
            ):
                advanced = (task.stage_progress > previous[1] or task.detail_args.get("current", 0) > previous[2])
                task.track_operation(restart=task.detail_key != previous[0], advanced=advanced)
            else:
                task.stop_operation()
        elif event not in ("stage_warning", "job_started"):
            return
        self.task_updated.emit(task)
        if self._batch_tasks and (stage := payload.get("stage")):
            finished = self._stage_done.setdefault(stage, set())
            if event in ("stage_completed", "stage_skipped", "stage_failed"):
                finished.add(str(task.task_id))
            excluded = sum(
                1
                for tid, item in self._batch_tasks.items()
                if tid in self._fast_completed
                or (
                    item.status in (TaskStatus.FAILED, TaskStatus.CANCELLED)
                    and tid not in finished
                    and item.stage != stage
                )
            )
            active_total = max(len(finished), len(self._batch_tasks) - excluded)
            self.staged_progress.emit(stage, len(finished), active_total)
        self._emit_overall_progress()

    def _process_finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        self._read_process_output()
        tail = self._log_decoder.decode(b"", final=True)
        if tail:
            self.log_received.emit(tail)
        self._read_events(final=True)
        self._event_timer.stop()
        if self._batch_tasks:
            self._finish_staged_queue(exit_code, exit_status)
            return
        task = self.current_task
        if task is not None:
            task.stop_operation()
            if exit_status == QProcess.ExitStatus.CrashExit:
                task.status = TaskStatus.FAILED
                if not task.error:
                    task.error_key = "process_crashed"
            elif exit_code == 0 and task.job_completed and not task.error_key:
                task.status = TaskStatus.COMPLETED
                task.completed_stages = task.stage_total
                task.stage_progress = 1.0
            elif exit_code == 130 or self._stop_after_current:
                task.status = TaskStatus.CANCELLED
            else:
                task.status = TaskStatus.FAILED
                if not task.error:
                    task.error_key = "exit_code" if exit_code else "incomplete"
                    task.error_args = {"code": exit_code}
            self.task_updated.emit(task)
        self.process = None
        process = self.sender()
        if isinstance(process, QProcess):
            process.deleteLater()
        self.current_task = None
        self._emit_overall_progress()
        if self._gpu_memory_failed and task is not None and task.status == TaskStatus.FAILED:
            self._interrupted_task_ids.add(task.task_id)
            self._finish_queue()
        else:
            QTimer.singleShot(0, self._start_next_task)

    def _finish_staged_queue(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        cancelled = exit_code == 130 or self._stop_after_current
        has_failed = any(task.status == TaskStatus.FAILED for task in self._batch_tasks.values())
        fail_waiting = (
            not cancelled
            and not self._gpu_memory_failed
            and (
                exit_code == 0
                or exit_status == QProcess.ExitStatus.CrashExit
                or bool(self._batch_error)
                or (exit_code != 0 and not has_failed)
            )
        )
        for task in self._batch_tasks.values():
            if task.status not in (TaskStatus.RUNNING, TaskStatus.WAITING):
                continue
            task.stop_operation()
            if (task.job_completed and not task.error_key and not self._batch_error
                    and exit_code == 0 and exit_status == QProcess.ExitStatus.NormalExit):
                task.status = TaskStatus.COMPLETED
            elif cancelled:
                if task.status == TaskStatus.RUNNING:
                    task.status = TaskStatus.CANCELLED
            elif self._gpu_memory_failed and task.status == TaskStatus.RUNNING and not task.error:
                self._interrupted_task_ids.add(task.task_id)
                task.reset_for_retry()
            elif task.status == TaskStatus.RUNNING or fail_waiting:
                task.status = TaskStatus.FAILED
                if exit_status == QProcess.ExitStatus.CrashExit:
                    task.error_key = "process_crashed"
                elif not self._batch_error and exit_code not in (0, -1):
                    task.error_key = "exit_code"
                    task.error_args = {"code": exit_code}
                else:
                    task.error_key = "job_failed"
                task.error = task.error or self._batch_error
            self.task_updated.emit(task)
        if self.process is not None:
            self.process.deleteLater()
        self._finish_queue()

    def _process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart and self._batch_tasks:
            for task in self._batch_tasks.values():
                task.status = TaskStatus.FAILED
                task.error_key = "failed_to_start"
                self.task_updated.emit(task)
            self._finish_staged_queue(-1, QProcess.ExitStatus.NormalExit)
            return
        if error != QProcess.ProcessError.FailedToStart or self.current_task is None:
            return
        task = self.current_task
        task.status = TaskStatus.FAILED
        task.error_key = "failed_to_start"
        self.task_updated.emit(task)
        self._event_timer.stop()
        if self.process is not None:
            self.process.deleteLater()
        self.process = None
        self.current_task = None
        self._emit_overall_progress()
        QTimer.singleShot(0, self._start_next_task)

    def _emit_overall_progress(self) -> None:
        self.overall_progress_changed.emit(queue_percent(self.tasks, self.is_running))

    def _finish_queue(self) -> None:
        self._batch_tasks.clear()
        self._stage_done.clear()
        self._fast_completed.clear()
        self._event_timer.stop()
        self.process = None
        self.current_task = None
        self._cleanup_runtime_dir()
        self.running_changed.emit(False)
        self._emit_overall_progress()
        self.queue_finished.emit()

    def _cleanup_runtime_dir(self) -> None:
        runtime_dir = self._runtime_dir
        self._runtime_dir = None
        self.event_path = None
        self.cancel_path = None
        if runtime_dir is None:
            return
        try:
            shutil.rmtree(runtime_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            self.log_received.emit("\n" + self.tr("Could not clean GUI runtime files: {error}").format(error=exc) + "\n")
