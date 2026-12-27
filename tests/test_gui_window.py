import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QProcess, QSettings, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QFileDialog, QListWidget, QMessageBox

from app_version import APP_BUILD, APP_VERSION
from jp2zh_gui.models import CleanupPolicy, GuiConfig, TargetLanguage, TranslatorPreset
import jp2zh_gui.window as window_module
from jp2zh_gui.window import MainWindow, format_device_status, format_device_tooltip


def application():
    return QApplication.instance() or QApplication([])


def window_settings(tmp_path):
    settings = QSettings(str(tmp_path / "gui-test.ini"), QSettings.Format.IniFormat)
    if not settings.contains("ui_language"):
        settings.setValue("ui_language", "zh_CN")
    return settings


@pytest.mark.parametrize("language,label", [("zh_CN", "已完成（2 条需复核）"),
                                            ("zh_TW", "已完成（2 條需複核）"),
                                            ("en", "Completed (2 cues need review)")])
def test_completed_review_status_is_visible_and_localized(tmp_path, language, label):
    from jp2zh_gui.models import GuiTask, TaskStatus
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window.language_manager.set_language(language)
        task = GuiTask(tmp_path / "video.mp4", status=TaskStatus.COMPLETED, review_count=2)
        assert window._task_status_text(task) == label
        task.reset_for_retry()
        assert task.review_count == 0
    finally:
        window.close()


def test_start_shows_queue_collision_without_starting_process(tmp_path, monkeypatch):
    from jp2zh_gui.models import GuiTask, TaskStatus

    application()
    window = MainWindow(settings=window_settings(tmp_path))
    warnings = []
    monkeypatch.setattr(window_module, "missing_model_files", lambda config: [])
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, message: warnings.append(message))
    paths = [tmp_path / "A/episode.mp4", tmp_path / "B/episode.mkv"]
    for path in paths:
        path.parent.mkdir()
        path.touch()
    window.tasks = [GuiTask(path) for path in paths]
    window.output_edit.setText(str(tmp_path / "out"))
    window.work_edit.setText(str(tmp_path / "work"))
    try:
        window._start()
        assert len(warnings) == 1 and "collision" in warnings[0]
        assert window.controller.process is None
        assert all(task.status == TaskStatus.WAITING for task in window.tasks)
    finally:
        window.close()


def test_main_window_has_model_and_cleanup_choices(tmp_path):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        assert window.asr_combo.count() == 2
        assert window.translator_combo.count() == 2
        assert window.target_language_combo.count() == 4
        assert window.target_language_combo.findData("ja") >= 0
        assert window.cleanup_combo.count() == 3
        assert window.cleanup_combo.findData(CleanupPolicy.FINAL_ONLY.value) >= 0
        assert window.minimumSize().toTuple() == (1280, 720)
        assert window.size().toTuple() == (1280, 720)
        assert window.vram_combo.currentData() == 12
        assert [window.vram_combo.itemData(i) for i in range(window.vram_combo.count())] == [12, 10, 8, 6, 4]
        assert not window.advanced_dialog.isVisible()
        assert window.colour_buttons["zh"].text().startswith("#")
        assert window.bilingual_check.isChecked()
        assert not window.japanese_check.isChecked()
        assert window.copy_check.isChecked()
        assert not window.recursive_check.isChecked()
        assert not window.resume_check.isChecked()
        assert window.log_toggle.isChecked()
        assert window.probe_on_startup_action.isChecked()
        assert not window.open_output_on_finish_action.isChecked()
        assert not window.guidance_group.isHidden()
        assert window.guidance_label.alignment() & window_module.Qt.AlignmentFlag.AlignVCenter
        assert window.log_edit.maximumHeight() > 130
    finally:
        window.close()


def test_about_dialog_identifies_application_version_and_build(tmp_path, monkeypatch):
    application()
    shown = []
    monkeypatch.setattr(
        QMessageBox,
        "about",
        lambda _parent, title, text: shown.append((title, text)),
    )
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window._show_about()
        assert len(shown) == 1
        title, text = shown[0]
        assert "jp2zh" in title
        assert APP_VERSION in text
        assert APP_BUILD in text
    finally:
        window.close()


def test_extra_window_height_defaults_to_log_and_splitter_remains_adjustable(tmp_path):
    app = application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window.resize(1280, 720)
        window.show()
        app.processEvents()
        default_content_height = window.content_panel.height()
        default_log_height = window.log_edit.height()

        window.resize(1280, 900)
        app.processEvents()
        grown_log_height = window.log_edit.height()
        assert abs(window.content_panel.height() - default_content_height) <= 1
        assert grown_log_height > default_log_height

        window.log_splitter.setSizes([window.log_splitter.height(), default_log_height])
        app.processEvents()
        assert window.content_panel.height() > default_content_height
        assert window.log_edit.height() < grown_log_height

        window.log_splitter.setSizes([0, window.log_splitter.height()])
        app.processEvents()
        assert window.content_panel.height() >= default_content_height
        assert window.log_splitter.handleWidth() == 10
        assert window.log_splitter_handle.cursor().shape() == window_module.Qt.CursorShape.SizeVerCursor
        assert window.log_splitter_handle.toolTip() == "拖动调整日志高度"
    finally:
        window.close()


def test_log_panel_can_be_hidden_and_setting_is_restored(tmp_path):
    app = application()
    settings = window_settings(tmp_path)
    first = MainWindow(settings=settings)
    try:
        first.show()
        first.log_toggle.setChecked(False)
        app.processEvents()
        assert not first.log_edit.isVisible()
        first._save_settings()
        settings.sync()
    finally:
        first.close()

    second = MainWindow(settings=settings)
    try:
        second.show()
        app.processEvents()
        assert not second.log_toggle.isChecked()
        assert not second.log_edit.isVisible()
    finally:
        second.close()


def test_main_window_add_paths_expands_folder_and_deduplicates(tmp_path):
    application()
    first = tmp_path / "first.mp4"
    nested_dir = tmp_path / "nested"
    nested_dir.mkdir()
    second = nested_dir / "second.mkv"
    first.touch()
    second.touch()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window.recursive_check.setChecked(True)
        assert window.add_paths([tmp_path, first]) == 2
        assert window.add_paths([first]) == 0
        assert window.task_table.rowCount() == 2
        assert {task.video for task in window.tasks} == {first.resolve(), second.resolve()}
    finally:
        window.close()


def test_native_model_combos_keep_target_language_enabled(tmp_path):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        assert type(window.asr_combo) is QComboBox
        assert type(window.target_language_combo) is QComboBox
        assert type(window.translator_combo) is QComboBox
        for _ in range(3):
            window.asr_combo.setCurrentIndex(1 - window.asr_combo.currentIndex())
            window.target_language_combo.setCurrentIndex(
                window.target_language_combo.findData(TargetLanguage.ENGLISH.value)
            )
            assert window.target_language_combo.isEnabled()
            assert not window.translator_combo.isEnabled()
            window.target_language_combo.setCurrentIndex(
                window.target_language_combo.findData(TargetLanguage.SIMPLIFIED_CHINESE.value)
            )
            assert window.target_language_combo.isEnabled()
            assert window.translator_combo.isEnabled()
    finally:
        window.close()


def test_advanced_wrap_can_be_disabled(tmp_path):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window.advanced_dialog.wrap_check.setChecked(False)
        assert window._config_from_ui().display_wrap_max_chars == 0
        window.advanced_dialog.wrap_check.setChecked(True)
        window.wrap_spin.setValue(20)
        assert window._config_from_ui().display_wrap_max_chars == 20
    finally:
        window.close()


def test_translation_batch_is_disabled_for_sakura(tmp_path):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        assert window.translator_combo.currentData() == TranslatorPreset.GALTRANSL.value
        assert window.batch_spin.isEnabled()
        assert window.advanced_dialog.batch_label.text() == "翻译批大小"

        window.translator_combo.setCurrentIndex(
            window.translator_combo.findData(TranslatorPreset.SAKURA.value)
        )
        assert not window.batch_spin.isEnabled()
        assert not window.advanced_dialog.batch_label.isEnabled()

        window.translator_combo.setCurrentIndex(
            window.translator_combo.findData(TranslatorPreset.GALTRANSL.value)
        )
        assert window.batch_spin.isEnabled()
        assert window.advanced_dialog.batch_label.isEnabled()
    finally:
        window.close()


def test_target_language_switches_translator_and_restores_chinese_choice(tmp_path):
    from PySide6.QtGui import QFont

    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        candidate_font = (
            window.font_combo.itemText(0)
            if window.font_combo.count() > 0
            else window.font_combo.currentFont().family()
        )
        window.font_combo.setCurrentFont(QFont(candidate_font))
        chosen_zh_font = window.font_combo.currentFont().family()
        initial_ja_font = window.ja_font_combo.currentFont().family()
        window.translator_combo.setCurrentIndex(window.translator_combo.findData(TranslatorPreset.SAKURA.value))
        window.batch_spin.setValue(7)
        window.wrap_spin.setValue(18)
        window.target_language_combo.setCurrentIndex(
            window.target_language_combo.findData(TargetLanguage.ENGLISH.value)
        )
        assert window.translator_combo.currentData() == TranslatorPreset.SUGOI.value
        assert not window.translator_combo.isEnabled()
        assert window.batch_spin.value() == 10
        assert window.wrap_spin.value() == 60
        assert window._last_chinese_font == chosen_zh_font
        assert window._last_english_font == "Arial"
        assert window.ja_font_combo.currentFont().family() == initial_ja_font
        assert not window.context_spin.isEnabled()

        window.target_language_combo.setCurrentIndex(
            window.target_language_combo.findData(TargetLanguage.TRADITIONAL_CHINESE.value)
        )
        assert window.translator_combo.currentData() == TranslatorPreset.SAKURA.value
        assert window.translator_combo.isEnabled()
        assert window.batch_spin.value() == 7
        assert window.wrap_spin.value() == 18
        assert window.font_combo.currentFont().family() == chosen_zh_font
        assert window.context_spin.isEnabled()
    finally:
        window.close()


def test_english_target_persists_and_keeps_last_chinese_translator(tmp_path):
    application()
    settings = window_settings(tmp_path)
    first = MainWindow(settings=settings)
    try:
        first.translator_combo.setCurrentIndex(first.translator_combo.findData(TranslatorPreset.SAKURA.value))
        first.batch_spin.setValue(7)
        first.wrap_spin.setValue(18)
        first.target_language_combo.setCurrentIndex(
            first.target_language_combo.findData(TargetLanguage.ENGLISH.value)
        )
        first.batch_spin.setValue(9)
        first.wrap_spin.setValue(40)
        first._save_settings()
        settings.sync()
    finally:
        first.close()

    second = MainWindow(settings=settings)
    try:
        assert second.target_language_combo.currentData() == TargetLanguage.ENGLISH.value
        assert second.translator_combo.currentData() == TranslatorPreset.SUGOI.value
        second.target_language_combo.setCurrentIndex(
            second.target_language_combo.findData(TargetLanguage.SIMPLIFIED_CHINESE.value)
        )
        assert second.translator_combo.currentData() == TranslatorPreset.SAKURA.value
        assert second.batch_spin.value() == 7
        assert second.wrap_spin.value() == 18
        second.target_language_combo.setCurrentIndex(
            second.target_language_combo.findData(TargetLanguage.ENGLISH.value)
        )
        assert second.batch_spin.value() == 9
        assert second.wrap_spin.value() == 40
    finally:
        second.close()


@pytest.mark.parametrize("profile,target", [(10, "zh-Hant"), (8, "zh-Hans"), (6, "zh-Hant"), (4, "zh-Hans")])
def test_switch_back_from_english_uses_compatible_model_without_forgetting_sakura(tmp_path, profile, target):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    try:
        select = window._set_combo_value
        select(window.translator_combo, "sakura")
        select(window.target_language_combo, "en")
        select(window.vram_combo, profile)
        window._vram_profile_selected(window.vram_combo.currentIndex())
        assert window.translator_combo.currentData() == "sugoi" and not window.start_button.isEnabled()
        select(window.target_language_combo, target)
        assert window.translator_combo.currentData() == "galtransl" and window.start_button.isEnabled()
        assert window.batch_spin.isEnabled()
    finally:
        window.close()

    reopened = MainWindow(settings=settings)
    try:
        assert reopened.translator_combo.currentData() == "galtransl"
        select(reopened.vram_combo, 12)
        select(reopened.target_language_combo, "en")
        select(reopened.target_language_combo, target)
        assert reopened.translator_combo.currentData() == "sakura"
    finally:
        reopened.close()


def test_restore_defaults_uses_target_language_translation_defaults(tmp_path):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window.target_language_combo.setCurrentIndex(
            window.target_language_combo.findData(TargetLanguage.ENGLISH.value)
        )
        window.batch_spin.setValue(4)
        window.wrap_spin.setValue(24)
        window.advanced_dialog.restore_defaults()
        assert window.batch_spin.value() == 10
        assert window.wrap_spin.value() == 60
        assert window.font_combo.currentFont().family() != "Microsoft YaHei"

        window.target_language_combo.setCurrentIndex(
            window.target_language_combo.findData(TargetLanguage.SIMPLIFIED_CHINESE.value)
        )
        window.advanced_dialog.restore_defaults()
        assert window.batch_spin.value() == GuiConfig().translate_batch_size
        assert window.wrap_spin.value() == GuiConfig().display_wrap_max_chars
    finally:
        window.close()


def test_font_combo_menu_selects_and_destroys_popup(tmp_path):
    app = application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        combo = window.font_combo
        combo.showPopup()
        menu = combo._popup_menu
        assert menu is not None
        picker = menu.findChild(QListWidget)
        assert picker is not None
        target = picker.item(1 if picker.count() > 1 else 0)
        target_family = target.text()
        picker.itemClicked.emit(target)
        app.processEvents()
        assert combo._popup_menu is None
        assert combo.currentFont().family().casefold() == target_family.casefold()
    finally:
        window.close()


def test_device_refresh_keeps_focus_off_output_path(tmp_path):
    app = application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window.show()
        window._device_probe.waitForFinished(15000)
        app.processEvents()
        window.refresh_device_button.setFocus()
        window._start_device_probe()
        app.processEvents()
        assert window.refresh_device_button.hasFocus()
        assert not window.output_edit.hasFocus()
        assert window.refresh_device_button.text() == "检测中…"
    finally:
        window.close()


def test_device_status_does_not_report_cpu_when_whisperseg_model_is_missing(tmp_path):
    window_module.LanguageManager(application(), window_settings(tmp_path)).start()
    text, colour = format_device_status(
        {
            "torch_cuda": True,
            "onnx_cuda": False,
            "onnx_status": "missing_model",
            "llama_cuda": True,
            "gpu_name": "NVIDIA GeForce RTX 5080",
        }
    )

    assert "语音切分 未检测（缺少模型）" in text
    assert "语音切分 CPU" not in text
    assert colour == "#a56500"


def test_device_status_still_reports_cpu_after_a_real_cpu_probe(tmp_path):
    window_module.LanguageManager(application(), window_settings(tmp_path)).start()
    text, _colour = format_device_status(
        {
            "torch_cuda": True,
            "onnx_cuda": False,
            "onnx_status": "cpu",
            "llama_cuda": True,
            "gpu_name": "GPU",
        }
    )

    assert "语音切分 CPU" in text


def test_device_tooltip_is_a_compact_two_line_summary():
    tooltip = format_device_tooltip(
        {
            "torch_cuda": True,
            "onnx_cuda": True,
            "onnx_status": "cuda",
            "llama_cuda": True,
            "gpu_name": "NVIDIA GeForce RTX 5080",
            "details": "ONNX Runtime providers: a very long raw diagnostic line",
        }
    )

    assert tooltip.count("\n") == 1
    assert "RTX 5080" in tooltip
    assert "ASR" in tooltip
    assert "ONNX Runtime providers" not in tooltip


def test_drop_event_adds_local_video_and_accepts_action(tmp_path):
    application()
    video = tmp_path / "拖放 测试.mp4"
    video.touch()

    class MimeData:
        @staticmethod
        def urls():
            return [QUrl.fromLocalFile(str(video))]

    class DropEvent:
        accepted = False

        @staticmethod
        def mimeData():
            return MimeData()

        def acceptProposedAction(self):
            self.accepted = True

    window = MainWindow(settings=window_settings(tmp_path))
    event = DropEvent()
    try:
        window.dropEvent(event)
        assert event.accepted
        assert [task.video for task in window.tasks] == [video.resolve()]
    finally:
        window.close()


def test_choose_files_uses_dialog_result_and_adds_video(tmp_path, monkeypatch):
    application()
    video = tmp_path / "dialog.mp4"
    video.touch()
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *_args: ([str(video)], ""))
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window._choose_files()
        assert [task.video for task in window.tasks] == [video.resolve()]
    finally:
        window.close()


def test_saved_settings_restore_in_new_window(tmp_path):
    application()
    settings = window_settings(tmp_path)
    first = MainWindow(settings=settings)
    try:
        first._set_combo_value(first.vram_combo, 8)
        first._vram_profile_selected(first.vram_combo.currentIndex())
        first.quality_check.setChecked(True)
        first.japanese_check.setChecked(True)
        first.resume_check.setChecked(True)
        first.cleanup_combo.setCurrentIndex(first.cleanup_combo.findData(CleanupPolicy.FINAL_ONLY.value))
        first.context_spin.setValue(9)
        first.zh_size_spin.setValue(41)
        first.probe_on_startup_action.setChecked(False)
        first.open_output_on_finish_action.setChecked(True)
        first._save_settings()
        settings.sync()
    finally:
        first.close()

    second = MainWindow(settings=settings)
    try:
        assert second.vram_combo.currentData() == 8
        assert second.quality_check.isChecked()
        assert second.japanese_check.isChecked()
        assert "--output-japanese" in second._config_from_ui().build_command(
            tmp_path / "clip.mp4", tmp_path / "events", tmp_path / "cancel"
        )
        assert second.resume_check.isChecked()
        assert second.cleanup_combo.currentData() == CleanupPolicy.FINAL_ONLY.value
        assert second.context_spin.value() == 9
        assert second.zh_size_spin.value() == 41
        assert not second.probe_on_startup_action.isChecked()
        assert second.open_output_on_finish_action.isChecked()
        assert second._device_probe.state() == QProcess.ProcessState.NotRunning
        assert "已关闭启动时自动检测" in second.device_status_label.text()
    finally:
        second.close()


def test_japanese_only_gui_disables_translation_controls_and_remembers_selection(tmp_path):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    try:
        window._set_combo_value(window.target_language_combo, TargetLanguage.TRADITIONAL_CHINESE.value)
        window._set_combo_value(window.translator_combo, TranslatorPreset.SAKURA.value)
        window.japanese_check.setChecked(True)
        window._set_combo_value(window.target_language_combo, "ja")
        for widget in (window.translator_combo, window.bilingual_check, window.japanese_check,
                       window.speaker_check, window.advanced_button):
            assert not widget.isEnabled()
        assert window.quality_check.isEnabled() and window.copy_check.isEnabled()
        config = window._config_from_ui()
        assert config.japanese_only and config.active_translator is None
        command = config.build_command(tmp_path / "a.mp4", tmp_path / "events", tmp_path / "cancel")
        assert "--japanese-only" in command and "--output-japanese" not in command
    finally:
        window.close()
    reopened = MainWindow(settings=settings)
    try:
        assert reopened.target_language_combo.currentData() == "ja"
        assert not reopened.translator_combo.isEnabled()
        reopened._set_combo_value(reopened.target_language_combo, TargetLanguage.TRADITIONAL_CHINESE.value)
        assert reopened.translator_combo.isEnabled()
        assert reopened.translator_combo.currentData() == TranslatorPreset.SAKURA.value
        assert reopened.japanese_check.isChecked()
    finally:
        reopened.close()


def test_advanced_dialog_cancel_restores_snapshot(tmp_path, monkeypatch):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    original_context = window.context_spin.value()

    def reject_after_change():
        window.context_spin.setValue(original_context + 5)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(window.advanced_dialog, "exec", reject_after_change)
    try:
        window._show_advanced_settings()
        assert window.context_spin.value() == original_context
    finally:
        window.close()


def test_missing_model_files_blocks_start_and_shows_paths(tmp_path, monkeypatch):
    application()
    video = tmp_path / "input.mp4"
    video.touch()
    missing = tmp_path / "models" / "missing.gguf"
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(window_module, "missing_model_files", lambda _config: [missing])
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, title, text: shown.append((title, text)))
    window = MainWindow(settings=window_settings(tmp_path))
    window.add_paths([video])
    started = False

    def record_start(*_args):
        nonlocal started
        started = True

    monkeypatch.setattr(window.controller, "start", record_start)
    try:
        window._start()
        assert not started
        assert shown == [("模型不完整", f"所选模型缺少文件：\n{missing}")]
    finally:
        window.close()


@pytest.mark.parametrize("outcome", ["cancel", "failed", "collision", "success"])
def test_start_probe_guards_queue_until_launch_or_abort(tmp_path, monkeypatch, outcome):
    from jp2zh_gui.models import GuiTask, TaskStatus

    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    video = tmp_path / "clip.mp4"
    other = tmp_path / "other" / "clip.mkv"
    other.parent.mkdir()
    video.touch()
    other.touch()
    launched, warnings = [], []
    monkeypatch.setattr(window_module, "missing_model_files", lambda _: [])
    monkeypatch.setattr(window_module, "ModelDownloadDialog", lambda *a, **kw: pytest.fail("model manager opened"))
    monkeypatch.setattr(window._device_probe, "start", lambda *_: None)
    data = {"torch_cuda": True, "gpu_total_bytes": 12 * 1024**3, "gpu_free_bytes": 10 * 1024**3}
    monkeypatch.setattr(window._device_probe, "readAllStandardOutput", lambda: json.dumps(data).encode())
    monkeypatch.setattr(window._device_probe, "readAllStandardError", lambda: b"")
    monkeypatch.setattr(window.controller, "_launch", lambda command: launched.append(command))
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    try:
        window.output_edit.setText(str(tmp_path / "out"))
        window.work_edit.setText(str(tmp_path / "work"))
        window.add_paths([video])
        task = window.tasks[0]
        task.status, task.gpu_interrupted, task.error = TaskStatus.FAILED, True, "OOM"
        window._continue_after_gpu_pause()
        assert window._start_after_probe and window.cancel_button.isEnabled()
        assert not window.acceptDrops() and not window.reset_settings_action.isEnabled()
        for widget in (window.output_edit, window.model_manager_button, window.vram_combo,
                       window.add_files_button, window.retry_button, window.clear_button):
            assert not widget.isEnabled()
        window._open_model_manager()
        window._clear_tasks()
        window._remove_single_row(0)
        assert window.add_paths([other]) == window._retry_failed() == 0
        assert window.tasks == [task]
        if outcome == "cancel":
            window.cancel_button.click()
        elif outcome == "collision":
            # Simulate a late conflict even if the GUI is locked.
            window.tasks.append(GuiTask(other))
        window._device_probe_finished(1 if outcome == "failed" else 0, QProcess.ExitStatus.NormalExit)
        assert bool(launched) == (outcome == "success")
        assert bool(warnings) == (outcome in ("failed", "collision"))
        if outcome == "collision":
            assert "collision" in warnings[0]
        if outcome == "success":
            assert window.controller.is_running and not window.model_manager_button.isEnabled()
            assert not window.acceptDrops() and "--resume" in launched[0]
            window.controller._finish_queue()
        else:
            assert task.status == TaskStatus.FAILED and task.gpu_interrupted and task.error == "OOM"
        assert window.acceptDrops() and window.model_manager_button.isEnabled()
        assert window.reset_settings_action.isEnabled() and not window.cancel_button.isEnabled()
    finally:
        if window.controller.is_running:
            window.controller._finish_queue()
        window.close()


@pytest.mark.parametrize("profile,total,free,starts", [
    (12, 8, 7, False), (12, 12, 6, False), (12, 12, 9, True),
    (4, 4, 3, True), (4, 4, 2, False), (4, 3, 3, False),
])
def test_start_checks_fresh_gpu_capacity_and_free_memory(tmp_path, monkeypatch, profile, total, free, starts):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    settings.setValue("vram_profile", profile)
    window = MainWindow(settings=settings)
    video = tmp_path / "dialogue.mp4"
    video.touch()
    window.add_paths([video])
    window.output_edit.setText(str(tmp_path / "out"))
    window.work_edit.setText(str(tmp_path / "work"))
    probes, launched, warnings = [], [], []
    monkeypatch.setattr(window_module, "missing_model_files", lambda _config: [])
    monkeypatch.setattr(window, "_start_device_probe", lambda *, memory_only: probes.append(memory_only))
    monkeypatch.setattr(window.controller, "start", lambda *_: launched.append(True))
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    try:
        window._start()
        assert probes == [True] and not launched
        window._last_device_data = {
            "torch_cuda": True, "gpu_total_bytes": total * 1024**3, "gpu_free_bytes": free * 1024**3,
        }
        window._start_after_probe = False
        window._start(check_memory=True)
        assert bool(launched) is starts
        assert bool(warnings) is not starts
        assert window.vram_combo.currentData() == profile
        if profile == 4 and free == 2:
            assert "3072 MiB" in warnings[0] and "降低档位" not in warnings[0]
        if total == 3:
            assert "4 GiB" in warnings[0]
    finally:
        window.close()


def test_auto_select_four_gib_and_block_unsupported_gpu(tmp_path, monkeypatch):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    data = {"torch_cuda": True, "gpu_total_bytes": 4000 * 1024**2, "gpu_free_bytes": 3072 * 1024**2}
    monkeypatch.setattr(window._device_probe, "readAllStandardOutput", lambda: json.dumps(data).encode())
    try:
        window._device_probe_finished(0, QProcess.ExitStatus.NormalExit)
        assert window.vram_combo.currentData() == 4 and window.vram_combo.currentText() == "4 GiB"
        assert "CPU + GPU" in window.vram_note.text() and window.start_button.isEnabled()
        assert not window.vram_combo.model().item(window.vram_combo.findData(6)).isEnabled()
        window._set_combo_value(window.target_language_combo, "ja")
        assert "CPU + GPU" not in window.vram_note.text()
        window._memory_probe_only = True
        data.update(torch_cuda=False, unsupported_sm=61, minimum_sm=75, gpu_free_bytes=None)
        window._device_probe_finished(0, QProcess.ExitStatus.NormalExit)
        assert not window.start_button.isEnabled()
        assert "sm_61" in window.vram_note.text() and "sm_75" in window.vram_note.text()
    finally:
        window.close()


@pytest.mark.parametrize("profile", [8, 4])
def test_profile_disables_incompatible_choices_without_switching_selections(tmp_path, profile):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    try:
        set_value = window._set_combo_value
        set_value(window.asr_combo, "qwen")
        set_value(window.translator_combo, "sakura")
        set_value(window.vram_combo, profile)
        assert window.asr_combo.currentData() == "qwen"
        assert window.translator_combo.currentData() == "sakura"
        for combo, item in ((window.asr_combo, "qwen"), (window.translator_combo, "sakura"),
                            (window.target_language_combo, TargetLanguage.ENGLISH.value)):
            row = combo.findData(item)
            assert not combo.model().item(row).isEnabled()
            assert "12 GiB" in combo.itemText(row)
        assert not window.start_button.isEnabled()
        set_value(window.asr_combo, "anime")
        set_value(window.target_language_combo, "ja")
        assert window.start_button.isEnabled() and not window.translator_combo.isEnabled()
        set_value(window.target_language_combo, TargetLanguage.SIMPLIFIED_CHINESE.value)
        assert window.translator_combo.currentData() == "sakura" and not window.start_button.isEnabled()
        set_value(window.translator_combo, "galtransl")
        window._last_device_data = {
            "torch_cuda": True, "gpu_total_bytes": 8 * 1024**3, "gpu_free_bytes": 2 * 1024**3,
        }
        window._update_vram_note()
        assert window.start_button.isEnabled()
        assert not window.vram_combo.model().item(window.vram_combo.findData(12)).isEnabled()
        assert "#a56500" in window.vram_note.styleSheet()
    finally:
        window.close()


def test_output_summary_follows_mode_and_ass_controls_speaker_model(tmp_path):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        window.speaker_check.setChecked(True)
        window.japanese_check.setChecked(True)
        assert window._config_from_ui().uses_speaker_colours
        assert window.guidance_label.text().splitlines()[0].endswith(".zh-s.srt, .zh-s.ass, .ja.srt")
        assert window.guidance_label.text().splitlines()[1].endswith(".zh-s.ass, .ja.srt")
        window.bilingual_check.setChecked(False)
        assert not window.speaker_check.isEnabled()
        assert not window._config_from_ui().uses_speaker_colours
        assert window.guidance_label.text().splitlines()[1].endswith(".zh-s.srt, .ja.srt")
        window._set_combo_value(window.target_language_combo, "ja")
        assert window.guidance_label.text().splitlines()[0].endswith(" · .ja.srt")
        window.copy_check.setChecked(False)
        assert len(window.guidance_label.text().splitlines()) == 2
        assert ".ja.srt" not in window.guidance_label.text().splitlines()[1]
    finally:
        window.close()


def test_completed_task_can_be_requeued_without_touching_its_output(tmp_path):
    from jp2zh_gui.models import TaskStatus

    application()
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        video = tmp_path / "clip.mp4"
        video.touch()
        window.add_paths([video])
        existing = tmp_path / "clip.ja.srt"
        existing.write_bytes(b"subtitle")
        window.tasks[0].status = TaskStatus.COMPLETED
        window.tasks[0].outputs["ja_srt"] = existing
        window._retry_single_row(0, completed=True)
        assert window.tasks[0].status == TaskStatus.WAITING
        assert existing.read_bytes() == b"subtitle"
    finally:
        window.close()


def test_continue_gpu_pause_checks_memory_and_only_retries_interrupted_failure(tmp_path, monkeypatch):
    from jp2zh_gui.models import TaskStatus

    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    try:
        for filename in ("interrupted.mp4", "unrelated.mp4", "pending.mp4", "completed.mp4"):
            video = tmp_path / filename
            video.touch()
            window.add_paths([video])
        interrupted, unrelated, pending, completed = window.tasks
        interrupted.status = unrelated.status = TaskStatus.FAILED
        completed.status = TaskStatus.COMPLETED
        window.controller._gpu_memory_failed = True
        window.controller._interrupted_task_ids.add(interrupted.task_id)
        interrupted.gpu_interrupted = True
        window._last_device_data = {
            "torch_cuda": True, "gpu_total_bytes": 16 * 1024**3, "gpu_free_bytes": 3 * 1024**3,
        }
        started, probes, warnings = [], [], []
        monkeypatch.setattr(window_module, "missing_model_files", lambda _config: [])
        monkeypatch.setattr(window, "_start_device_probe", lambda **kwargs: probes.append(kwargs))
        monkeypatch.setattr(window.controller, "start", lambda tasks, config: started.append((tasks, config)))
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: warnings.append(True))
        window.output_edit.setText(str(tmp_path / "out"))
        window.work_edit.setText(str(tmp_path / "work"))
        window._update_start_actions()
        assert not window.continue_button.isHidden() and window.continue_button.isEnabled()
        window.continue_button.click()
        assert probes == [{"memory_only": True}] and window._continue_gpu_after_probe
        window._start_after_probe = False
        window._start(check_memory=True, continue_gpu=True)
        assert warnings and not started and interrupted.status == TaskStatus.FAILED
        window._last_device_data["gpu_free_bytes"] = 12 * 1024**3
        window._start(check_memory=True, continue_gpu=True)
        assert started[-1][1].resume and not window.resume_check.isChecked()
        assert [task.status for task in (interrupted, unrelated, pending, completed)] == [
            TaskStatus.WAITING, TaskStatus.FAILED, TaskStatus.WAITING, TaskStatus.COMPLETED,
        ]
    finally:
        window.close()


def test_gpu_continue_is_available_after_reopening(tmp_path, monkeypatch):
    from jp2zh_gui.models import TaskStatus

    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    try:
        video = tmp_path / "clip.mp4"
        video.touch()
        window.add_paths([video])
        task = window.tasks[0]
        task.status = TaskStatus.FAILED
        window.controller._gpu_memory_failed = True
        window.controller._interrupted_task_ids.add(task.task_id)
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: None)
        window._queue_finished()
        assert not window.continue_button.isHidden()
    finally:
        window.close()
    reopened = MainWindow(settings=settings)
    try:
        assert reopened.tasks[0].gpu_interrupted
        assert not reopened.continue_button.isHidden()
    finally:
        reopened.close()


def test_settings_actions_open_config_and_local_guide(tmp_path, monkeypatch):
    application()
    opened: list[QUrl] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    settings = window_settings(tmp_path)
    window = MainWindow(settings=settings)
    try:
        window._open_config_folder()
        assert Path(opened[-1].toLocalFile()) == Path(settings.fileName()).resolve().parent
        window._open_user_guide()
        assert Path(opened[-1].toLocalFile()).name == "README.md"
    finally:
        window.close()


def test_top_directory_buttons_open_configured_folders(tmp_path, monkeypatch):
    application()
    opened: list[QUrl] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    window = MainWindow(settings=window_settings(tmp_path))
    try:
        output_dir = tmp_path / "output"
        work_dir = tmp_path / "work"
        window.output_edit.setText(str(output_dir))
        window.work_edit.setText(str(work_dir))
        window.open_work_button.click()
        window.open_output_button.click()
        assert [Path(url.toLocalFile()) for url in opened] == [work_dir.resolve(), output_dir.resolve()]
        assert window.menuBar().cornerWidget(Qt.Corner.TopRightCorner) is window.top_actions
    finally:
        window.close()


def test_queue_finish_can_open_output_folder(tmp_path, monkeypatch):
    application()
    window = MainWindow(settings=window_settings(tmp_path))
    opened = []
    monkeypatch.setattr(window, "_open_output", lambda: opened.append(True))
    try:
        window.open_output_on_finish_action.setChecked(True)
        window._queue_finished()
        assert opened == [True]
    finally:
        window.close()


@pytest.mark.parametrize("capacity", [4, 6, 8, 10])
def test_restore_defaults_reapplies_known_gpu_capacity(tmp_path, monkeypatch, capacity):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    settings.setValue("vram_profile", 4)
    window = MainWindow(settings=settings)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    try:
        window._last_device_data = {"torch_cuda": True, "gpu_total_bytes": capacity * 1024**3}
        window._restore_all_defaults()
        assert window._auto_vram_profile and window.vram_combo.currentData() == capacity
        assert window.start_button.isEnabled()
        assert window._device_probe.state() == QProcess.ProcessState.NotRunning
    finally:
        window.close()


def test_restore_all_defaults_resets_settings_and_language(tmp_path, monkeypatch):
    app = application()
    settings = window_settings(tmp_path)
    window = MainWindow(settings=settings)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )
    try:
        window.output_edit.setText(str(tmp_path / "custom-output"))
        window.quality_check.setChecked(True)
        window.probe_on_startup_action.setChecked(False)
        window.open_output_on_finish_action.setChecked(True)
        window.language_manager.set_language("en")
        window.show()
        window.resize(1440, 900)
        app.processEvents()
        window.log_splitter.setSizes([window.content_panel.minimumHeight(), window.log_splitter.height()])
        window.log_toggle.setChecked(False)
        window._save_settings()

        window._restore_all_defaults()
        app.processEvents()

        assert window.output_edit.text() == str(window_module.GuiConfig().output_dir)
        assert not window.quality_check.isChecked()
        assert window.probe_on_startup_action.isChecked()
        assert not window.open_output_on_finish_action.isChecked()
        assert window.language_manager.requested_code == "system"
        assert settings.value("ui_language") == "system"
        assert window.size().toTuple() == (1280, 720)
        assert window.log_toggle.isChecked()
        assert window.log_edit.isVisible()
        assert abs(window.log_edit.height() - window.DEFAULT_LOG_HEIGHT) <= 1
    finally:
        window.close()


def test_empty_output_folder_blocks_start_and_wrap_zero_disables_spin(tmp_path, monkeypatch):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("wrap", 0)
    window = MainWindow(settings=settings)
    try:
        assert not window.wrap_spin.isEnabled()
        video = tmp_path / "input.mp4"
        video.touch()
        window.add_paths([video])
        window.output_edit.setText("  ")
        warnings = []
        monkeypatch.setattr(QMessageBox, "warning", lambda _, title, message: warnings.append(message))
        monkeypatch.setattr(window.controller, "start", lambda *_: pytest.fail("Queue should not start"))
        window._start()
        assert warnings == ["请选择输出目录和工作目录。"]
    finally:
        window.close()


def test_removing_whisperseg_refreshes_device_status(tmp_path, monkeypatch):
    from PySide6.QtCore import QObject, Signal

    class ModelManager(QObject):
        models_changed = Signal()

        def exec(self):
            model_path.unlink()
            self.models_changed.emit()

    application()
    spec = window_module.MODEL_SPEC_BY_KEY["whisperseg"]
    model_path = spec.required_paths(tmp_path)[0]
    model_path.parent.mkdir(parents=True)
    model_path.touch()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    probes = []
    monkeypatch.setattr(window_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(window_module, "ModelDownloadDialog", lambda *args, **kwargs: ModelManager())
    monkeypatch.setattr(window, "_start_device_probe", lambda: probes.append(True))
    try:
        window._device_probe_state = "ready"
        window._open_model_manager()
        assert probes == [True]
    finally:
        window.close()


def test_retry_failed_resets_selected_or_all_failed_and_cancelled_tasks(tmp_path):
    from jp2zh_gui.models import TaskStatus

    application()
    settings = window_settings(tmp_path)
    window = MainWindow(settings=settings)
    try:
        assert not window.retry_button.isEnabled()
        v1 = tmp_path / "a.mp4"
        v2 = tmp_path / "b.mp4"
        v3 = tmp_path / "c.mp4"
        for p in (v1, v2, v3):
            p.touch()
        window.add_paths([v1, v2, v3])
        window.tasks[0].status = TaskStatus.FAILED
        window.tasks[0].error = "oom"
        window.tasks[1].status = TaskStatus.CANCELLED
        window.tasks[2].status = TaskStatus.COMPLETED
        for task in window.tasks:
            window._update_task_row(task)
        assert window.retry_button.isEnabled()

        # Selecting only row 0 resets only that failed task.
        window.task_table.selectRow(0)
        window._retry_failed()
        assert window.tasks[0].status == TaskStatus.WAITING
        assert window.tasks[0].error == ""
        assert window.tasks[1].status == TaskStatus.CANCELLED
        assert window.tasks[2].status == TaskStatus.COMPLETED
        assert window.retry_button.isEnabled()

        # With no retryable row selected (row 2 is COMPLETED), resets all remaining retryable tasks.
        window.task_table.selectRow(2)
        window._retry_failed()
        assert window.tasks[1].status == TaskStatus.WAITING
        assert window.tasks[2].status == TaskStatus.COMPLETED
        assert not window.retry_button.isEnabled()
    finally:
        window.close()


def test_advanced_dialog_opencc_and_glossary_controls_and_persistence(tmp_path):
    application()
    glossary = tmp_path / "terms.txt"
    glossary.write_text("契約->约定\n", encoding="utf-8")
    settings = window_settings(tmp_path)
    window = MainWindow(settings=settings)
    try:
        # Default zh-Hans disables OpenCC profile selector, keeps glossary enabled.
        assert not window.advanced_dialog.opencc_combo.isEnabled()
        assert window.advanced_dialog.glossary_edit.isEnabled()

        # Switching to zh-Hant enables OpenCC profile selector.
        hant_idx = window.target_language_combo.findData(TargetLanguage.TRADITIONAL_CHINESE.value)
        window.target_language_combo.setCurrentIndex(hant_idx)
        assert window.advanced_dialog.opencc_combo.isEnabled()

        s2twp_idx = window.advanced_dialog.opencc_combo.findData("s2twp")
        window.advanced_dialog.opencc_combo.setCurrentIndex(s2twp_idx)
        window.advanced_dialog.glossary_edit.setText(str(glossary))
        cfg = window._config_from_ui()
        assert cfg.opencc_config == "s2twp"
        assert cfg.glossary_path == glossary
        window._save_settings()

        # Switching to English (Sugoi) disables both OpenCC and glossary.
        en_idx = window.target_language_combo.findData(TargetLanguage.ENGLISH.value)
        window.target_language_combo.setCurrentIndex(en_idx)
        assert not window.advanced_dialog.opencc_combo.isEnabled()
        assert not window.advanced_dialog.glossary_edit.isEnabled()
    finally:
        window.close()

    reloaded = MainWindow(settings=settings)
    try:
        assert reloaded.advanced_dialog.opencc_combo.currentData() == "s2twp"
        assert reloaded.advanced_dialog.glossary_edit.text() == str(glossary)
    finally:
        reloaded.close()


def test_task_report_dialog_loads_review_and_terms_reports(tmp_path):
    import json

    application()
    review = tmp_path / "sample.zh-s.review.json"
    terms = tmp_path / "sample.zh-s.terms.txt"
    review.write_text(
        json.dumps({
            "review_count": 1,
            "cues": [{
                "id": "12",
                "time": "00:01:02,000 --> 00:01:04,000",
                "source": "ミクに会った。",
                "output": "见到了ミク。",
                "issues": ["kana_residue"],
                "action": "retained_candidate",
            }],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    terms.write_text("Terminology review report\n[1] 契約->合同\n", encoding="utf-8")

    dialog = window_module.TaskReportDialog("sample.mp4", review, terms)
    try:
        assert dialog.review_table.rowCount() == 1
        assert dialog.review_table.item(0, 0).text() == "12"
        assert dialog.review_table.item(0, 2).text() == "ミクに会った。"
        assert dialog.review_table.item(0, 3).text() == "见到了ミク。"
        assert "kana_residue" in dialog.review_table.item(0, 4).text()
        assert "契約->合同" in dialog.terms_edit.toPlainText()
        assert dialog.open_folder_button.isEnabled()
    finally:
        dialog.close()


@pytest.mark.parametrize("review_contents", [b'{"review_count":null,"cues":[]}', b"\xff\xfe"])
def test_report_dialog_displays_errors_for_malformed_reports(tmp_path, review_contents):
    application()
    review = tmp_path / "test.review.json"
    terms = tmp_path / "test.terms.txt"
    review.write_bytes(review_contents)
    terms.write_bytes(b"\xff\xfe")
    dialog = window_module.TaskReportDialog("test.mp4", review, terms)
    try:
        assert dialog.review_summary.text().startswith(dialog.tr("Could not read review report: {error}").split("{error}")[0])
        assert dialog.terms_edit.toPlainText().startswith(dialog.tr("Could not read terminology report: {error}").split("{error}")[0])
        assert dialog.review_table.rowCount() == 0
    finally:
        dialog.close()


def test_pending_queue_persists_across_window_restart(tmp_path):
    from jp2zh_gui.models import TaskStatus

    application()
    settings = window_settings(tmp_path)
    v1 = tmp_path / "waiting.mp4"
    v2 = tmp_path / "failed.mp4"
    v3 = tmp_path / "done.mp4"
    for p in (v1, v2, v3):
        p.touch()

    first = MainWindow(settings=settings)
    try:
        first.add_paths([v1, v2, v3])
        first.tasks[1].status = TaskStatus.FAILED
        first.tasks[1].error = "bad"
        first.tasks[2].status = TaskStatus.COMPLETED
        first._update_task_row(first.tasks[1])
        first._update_task_row(first.tasks[2])
        first._save_settings()
    finally:
        first.close()

    second = MainWindow(settings=settings)
    try:
        assert [(t.video, t.status, t.error) for t in second.tasks] == [
            (v1.resolve(), TaskStatus.WAITING, ""),
            (v2.resolve(), TaskStatus.FAILED, "bad"),
        ]
        assert second.task_table.rowCount() == 2
        assert second.retry_button.isEnabled()
    finally:
        second.close()


def test_pending_queue_survives_temporary_source_unavailability(tmp_path):
    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    video = tmp_path / "waiting.mp4"
    video.touch()
    first = MainWindow(settings=settings)
    assert first.add_paths([video]) == 1
    first.close()
    video.unlink()

    second = MainWindow(settings=settings)
    try:
        assert len(second.tasks) == 1
        assert second.task_table.item(0, 1).text() == second.tr("Source video unavailable")
    finally:
        second.close()

    video.touch()
    third = MainWindow(settings=settings)
    try:
        assert [task.video for task in third.tasks] == [video.resolve()]
        assert third.task_table.item(0, 1).text() == third.tr("Waiting")
    finally:
        third.close()


@pytest.mark.parametrize("staged", [False, True])
def test_gui_real_operation_timer_and_private_diagnostics(tmp_path, staged, monkeypatch):
    from jp2zh_gui.models import GuiTask, TaskStatus

    application()
    settings = window_settings(tmp_path)
    settings.setValue("probe_device_on_startup", False)
    window = MainWindow(settings=settings)
    try:
        task = GuiTask(tmp_path / "private.mp4", status=TaskStatus.RUNNING, stage="quality",
                       detail_key="quality_metrics", detail="private dialogue", log_path=tmp_path / "pipeline.log")
        task.track_operation(restart=True, advanced=False)
        window.controller.config.staged_queue = staged
        window.tasks.append(task)
        window._append_task_row(task)
        window._track_queue_time(True)
        assert window._elapsed_timer.isActive()
        window._update_task_row(task)
        if staged:
            window._update_staged_progress("quality", 0, 1)
            assert "0/1" in window.current_label.text()
        assert "正在保存质量统计" in window.current_label.text()
        task.operation_started -= 31
        task.last_advance -= 31
        window._refresh_elapsed()
        assert "31" in window.current_label.text() and "任务日志" in window.current_label.text()
        assert window.current_label.styleSheet()
        first_message = window.log_edit.toPlainText()
        window._refresh_elapsed()
        assert window.log_edit.toPlainText() == first_message
        task.detail_key = "copy_ass"
        task.last_advance -= 100
        window._refresh_elapsed()
        assert "占用字幕" in window.current_label.text()
        window.language_manager.set_language("zh_TW")
        assert "正在複製雙語字幕" in window.current_label.text()
        window.language_manager.set_language("en")
        assert "Copying bilingual subtitles" in window.current_label.text()
        task.outputs = {"srt": tmp_path / "private.srt"}
        task.error = "private traceback"
        task.error_code = "winerror=32"
        assert "permissions" in window._task_error_text(task)
        window._last_device_data = {"gpu_name": "RTX", "gpu_free_bytes": 7 * 1024**2, "secret": "private"}
        diagnostics = window._task_diagnostics(task)
        assert "private" not in diagnostics and str(tmp_path) not in diagnostics
        info = json.loads(diagnostics)
        assert info["gpu_free_mib"] == 7 and info["code"] == "winerror=32"
        assert info["step"] == "copy_ass" and info["version"] == APP_VERSION
        actions = {}
        opened = []
        class TestMenu(window_module.QMenu):
            def exec(self, *_):
                actions.update({action.text(): action for action in self.actions()})

        monkeypatch.setattr(window_module, "QMenu", TestMenu)
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
        window._show_task_context_menu(window.task_table.visualItemRect(window.task_table.item(0, 0)).center())
        actions["Copy diagnostics"].trigger()
        assert application().clipboard().text() == diagnostics
        actions["Open task log"].trigger()
        assert opened == [str(task.log_path)]
        window._track_queue_time(False)
        assert not window._elapsed_timer.isActive() and not window.current_label.styleSheet()
    finally:
        window.close()
