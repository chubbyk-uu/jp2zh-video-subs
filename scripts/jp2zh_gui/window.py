"""PySide6 main window for batch subtitle generation."""
from __future__ import annotations

from pathlib import Path

import json
import os
import re
import sys
from dataclasses import replace

from PySide6.QtCore import QCoreApplication, QPoint, QProcess, QSettings, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QActionGroup, QColor, QCloseEvent, QDesktopServices, QDragEnterEvent, QDropEvent, QFont, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFontComboBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QSplitterHandle,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from app_version import APP_BUILD, APP_VERSION
from portable_runtime import portable_config_path, rebase_portable_path
from model_catalog import MODEL_SPEC_BY_KEY, ModelInstallState, required_model_keys
from target_languages import (
    DEFAULT_TRANSLATOR_BY_TARGET,
    DEFAULT_BATCH_SIZE_BY_TRANSLATOR,
    DEFAULT_OPENCC_CONFIG,
    DEFAULT_WRAP_CHARS_BY_TARGET,
    OPENCC_CONFIGS,
)
from vram_profiles import (
    DEFAULT_VRAM_PROFILE, MIB, VRAM_PROFILES, minimum_free_mib,
    profile_fits_capacity, profile_supports_models,
)
from .controller import PipelineController
from .i18n import LanguageManager
from .model_download import ModelDownloadDialog
from .models import (
    AsrPreset,
    CleanupPolicy,
    GuiConfig,
    GuiTask,
    PROJECT_ROOT,
    TaskStatus,
    TranslatorPreset,
    TargetLanguage,
    deserialize_pending_queue,
    discover_dropped_videos,
    missing_model_files,
    queue_percent,
    serialize_pending_queue,
    task_report_paths,
    unavailable_model_states,
)
from .process_utils import hide_windows_console


def format_device_status(data: dict[str, object]) -> tuple[str, str]:
    torch_cuda = bool(data.get("torch_cuda"))
    onnx_cuda = bool(data.get("onnx_cuda"))
    llama_cuda = bool(data.get("llama_cuda"))
    onnx_status = str(data.get("onnx_status") or ("cuda" if onnx_cuda else "cpu"))
    vad_label = {
        "cuda": "✓",
        "cpu": "CPU",
        "missing_model": QCoreApplication.translate("DeviceStatus", "Not detected (model missing)"),
        "unavailable": QCoreApplication.translate("DeviceStatus", "Probe failed"),
    }.get(onnx_status, QCoreApplication.translate("DeviceStatus", "Unknown"))
    parts = [
        f"ASR {'✓' if torch_cuda else '✗'}",
        QCoreApplication.translate("DeviceStatus", "VAD {state}").format(state=vad_label),
        QCoreApplication.translate("DeviceStatus", "Translation {state}").format(state="✓" if llama_cuda else "CPU"),
    ]
    gpu_name = str(data.get("gpu_name") or "CUDA GPU")
    display_gpu_name = gpu_name.removeprefix("NVIDIA GeForce ")
    if data.get("memory_only") and torch_cuda:
        return QCoreApplication.translate("DeviceStatus", "Device: CUDA · {gpu}").format(gpu=display_gpu_name), "#18864b"
    if torch_cuda and onnx_cuda and llama_cuda:
        return QCoreApplication.translate("DeviceStatus", "Device: CUDA · {gpu} (ASR ✓ / VAD ✓ / Translation ✓)").format(gpu=display_gpu_name), "#18864b"
    if torch_cuda:
        return QCoreApplication.translate("DeviceStatus", "Device: partial CUDA · {gpu} ({parts})").format(gpu=display_gpu_name, parts=" / ".join(parts)), "#a56500"
    return QCoreApplication.translate("DeviceStatus", "Device: CUDA unavailable; ASR cannot start ({parts})").format(parts=" / ".join(parts)), "#c0392b"


def format_device_tooltip(data: dict[str, object]) -> str:
    """Return a compact, translated two-line summary instead of raw provider diagnostics."""
    torch_cuda = bool(data.get("torch_cuda"))
    llama_cuda = bool(data.get("llama_cuda"))
    onnx_status = str(data.get("onnx_status") or ("cuda" if data.get("onnx_cuda") else "cpu"))
    state_labels = {
        "cuda": "CUDA",
        "cpu": "CPU",
        "missing_model": QCoreApplication.translate("DeviceStatus", "Not detected (model missing)"),
        "unavailable": QCoreApplication.translate("DeviceStatus", "Probe failed"),
    }
    gpu_name = str(data.get("gpu_name") or "").removeprefix("NVIDIA GeForce ")
    if not gpu_name:
        gpu_name = QCoreApplication.translate("DeviceStatus", "Not detected")
    gpu_line = QCoreApplication.translate("DeviceStatus", "GPU: {gpu}").format(gpu=gpu_name)
    if data.get("memory_only"):
        return gpu_line
    states_line = QCoreApplication.translate(
        "DeviceStatus",
        "ASR: {asr} · VAD: {vad} · Translation: {translation}",
    ).format(
        asr="CUDA" if torch_cuda else QCoreApplication.translate("DeviceStatus", "Unavailable"),
        vad=state_labels.get(
            onnx_status,
            QCoreApplication.translate("DeviceStatus", "Unknown"),
        ),
        translation="CUDA" if llama_cuda else "CPU",
    )
    return f"{gpu_line}\n{states_line}"


class LogSplitterHandle(QSplitterHandle):
    """Visible grip for resizing the log panel."""

    def __init__(self, orientation: Qt.Orientation, parent: QSplitter) -> None:
        super().__init__(orientation, parent)
        self.setCursor(Qt.CursorShape.SizeVerCursor)

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt virtual method
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt virtual method
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt virtual method
        del event
        painter = QPainter(self)
        hovered = self.underMouse()
        painter.fillRect(self.rect(), QColor("#dbeafe" if hovered else "#edf0f3"))
        painter.setPen(QColor("#2563a8" if hovered else "#7b8794"))
        centre_x = self.rect().center().x()
        centre_y = self.rect().center().y()
        for offset in (-3, 0, 3):
            painter.drawLine(centre_x - 18, centre_y + offset, centre_x + 18, centre_y + offset)


class LogSplitter(QSplitter):
    def createHandle(self) -> QSplitterHandle:  # noqa: N802 - Qt virtual method
        return LogSplitterHandle(self.orientation(), self)


class FontComboBox(QFontComboBox):
    """Scrollable font dropdown backed by a QMenu-owned list."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._popup_menu: QMenu | None = None

    def showPopup(self) -> None:
        if self._popup_menu is not None:
            self._popup_menu.close()
        menu = QMenu(self)
        picker = QListWidget(menu)
        picker.setMinimumWidth(max(self.width(), 320))
        picker.setMaximumHeight(360)
        current_family = self.currentFont().family()
        current_row = 0
        for index in range(self.count()):
            family = self.itemText(index)
            item = QListWidgetItem(family)
            item.setFont(QFont(family, 11))
            picker.addItem(item)
            if family.casefold() == current_family.casefold():
                current_row = index
        picker.setCurrentRow(current_row)
        picker.scrollToItem(picker.currentItem())
        picker.itemClicked.connect(lambda item: self._select_font(item.text()))
        action = QWidgetAction(menu)
        action.setDefaultWidget(picker)
        menu.addAction(action)
        menu.aboutToHide.connect(self._font_menu_hidden)
        self._popup_menu = menu
        menu.popup(self.mapToGlobal(QPoint(0, self.height())))

    def hidePopup(self) -> None:
        if self._popup_menu is not None:
            self._popup_menu.close()

    def _select_font(self, family: str) -> None:
        self.setCurrentFont(QFont(family))
        if self._popup_menu is not None:
            self._popup_menu.close()

    def _font_menu_hidden(self) -> None:
        menu = self._popup_menu
        self._popup_menu = None
        if menu is not None:
            menu.deleteLater()


class AdvancedSettingsDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.target_language = TargetLanguage.SIMPLIFIED_CHINESE
        self.setMinimumSize(560, 480)
        self.resize(640, 480)
        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        self.tabs = tabs

        translation_tab = QWidget()
        translation_form = QFormLayout(translation_tab)
        translation_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.context_spin = QSpinBox()
        self.context_spin.setRange(0, 64)
        self.batch_spin = QSpinBox()
        self.batch_spin.setRange(0, 64)
        self.context_label = QLabel()
        self.batch_label = QLabel()
        self.opencc_combo = QComboBox()
        for profile in OPENCC_CONFIGS:
            self.opencc_combo.addItem("", profile)
        self.opencc_label = QLabel()
        self.glossary_edit = QLineEdit()
        self.glossary_edit.setReadOnly(False)
        self.glossary_browse = QPushButton()
        self.glossary_clear = QPushButton()
        self.glossary_browse.clicked.connect(self._choose_glossary)
        self.glossary_clear.clicked.connect(self.glossary_edit.clear)
        glossary_row = QWidget()
        glossary_layout = QHBoxLayout(glossary_row)
        glossary_layout.setContentsMargins(0, 0, 0, 0)
        glossary_layout.addWidget(self.glossary_edit, 1)
        glossary_layout.addWidget(self.glossary_browse)
        glossary_layout.addWidget(self.glossary_clear)
        self.glossary_label = QLabel()
        self.translation_note = QLabel()
        self.translation_note.setWordWrap(True)
        translation_form.addRow(self.context_label, self.context_spin)
        translation_form.addRow(self.batch_label, self.batch_spin)
        translation_form.addRow(self.opencc_label, self.opencc_combo)
        translation_form.addRow(self.glossary_label, glossary_row)
        translation_form.addRow(self.translation_note)
        tabs.addTab(translation_tab, "")

        style_tab = QWidget()
        style_form = QFormLayout(style_tab)
        style_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.wrap_check = QCheckBox()
        self.wrap_spin = QSpinBox()
        self.wrap_spin.setRange(1, 200)
        self.wrap_spin.setEnabled(self.wrap_check.isChecked())
        self.wrap_check.toggled.connect(self.wrap_spin.setEnabled)
        self.wrap_limit_label = QLabel()
        style_form.addRow(self.wrap_check)
        style_form.addRow(self.wrap_limit_label, self.wrap_spin)
        self.font_combo = FontComboBox()
        self.font_combo.setMaxVisibleItems(18)
        self.font_label = QLabel()
        style_form.addRow(self.font_label, self.font_combo)
        self.ja_font_combo = FontComboBox()
        self.ja_font_combo.setMaxVisibleItems(18)
        self.ja_font_label = QLabel()
        style_form.addRow(self.ja_font_label, self.ja_font_combo)
        self.zh_size_spin = QSpinBox()
        self.zh_size_spin.setRange(1, 200)
        self.ja_size_spin = QSpinBox()
        self.ja_size_spin.setRange(1, 200)
        self.zh_size_label = QLabel()
        self.ja_size_label = QLabel()
        style_form.addRow(self.zh_size_label, self.zh_size_spin)
        style_form.addRow(self.ja_size_label, self.ja_size_spin)

        self.colour_edits: dict[str, QLineEdit] = {}
        self.colour_buttons: dict[str, QPushButton] = {}
        self.colour_labels: dict[str, QLabel] = {}
        for key in ("zh", "ja", "male", "female"):
            edit = QLineEdit()
            edit.hide()
            button = QPushButton()
            button.setMinimumHeight(30)
            button.clicked.connect(lambda _checked=False, e=edit, b=button: self._choose_colour(e, b))
            self.colour_edits[key] = edit
            self.colour_buttons[key] = button
            label = QLabel()
            self.colour_labels[key] = label
            style_form.addRow(label, button)
        tabs.addTab(style_tab, "")
        layout.addWidget(tabs)

        self.restore_button = QPushButton()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons = buttons
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(self.restore_button)
        bottom.addStretch()
        bottom.addWidget(buttons)
        layout.addLayout(bottom)
        self.restore_button.clicked.connect(self.restore_defaults)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.tr("Advanced subtitle and translation settings"))
        self.context_spin.setToolTip(self.tr("Number of preceding lines supplied to the translation model; 0 translates each line independently."))
        self.batch_spin.setToolTip(self.tr("Maximum number of consecutive subtitles translated together; this is not GPU parallelism."))
        self.context_label.setText(self.tr("Translation context"))
        self.batch_label.setText(self.tr("Translation batch size"))
        self.opencc_label.setText(self.tr("Traditional Chinese profile"))
        self.opencc_combo.setToolTip(self.tr("OpenCC conversion profile used only for Traditional Chinese output."))
        opencc_labels = {
            "s2t": self.tr("Generic Traditional (s2t)"),
            "s2tw": self.tr("Taiwan standard (s2tw)"),
            "s2twp": self.tr("Taiwan standard + phrases (s2twp)"),
            "s2hk": self.tr("Hong Kong standard (s2hk)"),
        }
        current_opencc = self.opencc_combo.currentData()
        for index in range(self.opencc_combo.count()):
            profile = self.opencc_combo.itemData(index)
            if profile in opencc_labels:
                self.opencc_combo.setItemText(index, opencc_labels[profile])
        if current_opencc is not None:
            restored = self.opencc_combo.findData(current_opencc)
            if restored >= 0:
                self.opencc_combo.setCurrentIndex(restored)
        self.glossary_label.setText(self.tr("Glossary file"))
        self.glossary_edit.setPlaceholderText(self.tr("Optional: src->dst #note or JSON"))
        self.glossary_edit.setToolTip(self.tr("Custom glossary merged over built-in Chinese terms (GalTransl/Sakura only)."))
        self.glossary_browse.setText(self.tr("Browse…"))
        self.glossary_clear.setText(self.tr("Clear"))
        self.translation_note.setText(self.tr("These settings affect translation context and grouping, not GPU parallelism."))
        self.tabs.setTabText(0, self.tr("Translation"))
        self.wrap_check.setText(self.tr("Wrap long subtitles"))
        self.wrap_check.setToolTip(self.tr("Wrap long Chinese text near punctuation and English text at a word boundary"))
        self.wrap_spin.setSuffix(self.tr(" chars"))
        self.wrap_spin.setToolTip(self.tr("Cue count and timing stay unchanged; English uses a separately evaluated default."))
        self.wrap_limit_label.setText(self.tr("Preferred line length"))
        self.font_label.setText(self.tr("Target subtitle font"))
        self.ja_font_label.setText(self.tr("Japanese subtitle font"))
        self.zh_size_label.setText(self.tr("Target font size"))
        self.ja_size_label.setText(self.tr("Japanese font size"))
        colour_names = {
            "zh": self.tr("Target colour"),
            "ja": self.tr("Japanese colour"),
            "male": self.tr("Male speaker colour"),
            "female": self.tr("Female speaker colour"),
        }
        for key, label in self.colour_labels.items():
            label.setText(colour_names[key])
            if self.colour_edits[key].text():
                self._refresh_colour_button(self.colour_edits[key], self.colour_buttons[key])
        self.tabs.setTabText(1, self.tr("Subtitle style"))
        self.restore_button.setText(self.tr("Restore defaults"))
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(self.tr("OK"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(self.tr("Cancel"))

    def set_translator(self, translator: str) -> None:
        """Enable translator-specific controls without discarding saved values."""
        context_supported = translator != TranslatorPreset.SUGOI.value
        batch_supported = translator in (TranslatorPreset.GALTRANSL.value, TranslatorPreset.SUGOI.value)
        self.context_label.setEnabled(context_supported)
        self.context_spin.setEnabled(context_supported)
        self.batch_label.setEnabled(batch_supported)
        self.batch_spin.setEnabled(batch_supported)
        self.glossary_label.setEnabled(context_supported)
        self.glossary_edit.setEnabled(context_supported)
        self.glossary_browse.setEnabled(context_supported)
        self.glossary_clear.setEnabled(context_supported)

    def set_target_language(self, target_language: TargetLanguage) -> None:
        self.target_language = target_language
        traditional = target_language == TargetLanguage.TRADITIONAL_CHINESE
        self.opencc_label.setEnabled(traditional)
        self.opencc_combo.setEnabled(traditional)

    def _choose_glossary(self) -> None:
        name, _ = QFileDialog.getOpenFileName(
            self,
            self.tr("Select glossary file"),
            self.glossary_edit.text(),
            self.tr("Glossary files (*.txt *.tsv *.json);;All files (*)"),
        )
        if name:
            self.glossary_edit.setText(name)
            self.glossary_edit.setCursorPosition(0)

    @staticmethod
    def _ass_colour_parts(value: str) -> tuple[int, int, int, str]:
        raw = value.removeprefix("&H").upper().zfill(8)
        return int(raw[6:8], 16), int(raw[4:6], 16), int(raw[2:4], 16), raw[:2]

    def _refresh_colour_button(self, edit: QLineEdit, button: QPushButton) -> None:
        red, green, blue, _alpha = self._ass_colour_parts(edit.text())
        rgb = f"#{red:02X}{green:02X}{blue:02X}"
        brightness = red * 299 + green * 587 + blue * 114
        foreground = "#000000" if brightness >= 128000 else "#ffffff"
        button.setText(rgb)
        button.setStyleSheet(f"background-color: {rgb}; color: {foreground};")
        button.setToolTip(self.tr("{value} (click to choose a colour)").format(value=edit.text()))

    def _choose_colour(self, edit: QLineEdit, button: QPushButton) -> None:
        red, green, blue, alpha = self._ass_colour_parts(edit.text())
        colour = QColorDialog.getColor(QColor(red, green, blue), self, self.tr("Choose subtitle colour"))
        if not colour.isValid():
            return
        edit.setText(f"&H{alpha}{colour.blue():02X}{colour.green():02X}{colour.red():02X}")
        self._refresh_colour_button(edit, button)

    def restore_defaults(self) -> None:
        defaults = GuiConfig()
        self.context_spin.setValue(defaults.context_size)
        english = self.target_language == TargetLanguage.ENGLISH
        self.batch_spin.setValue(
            DEFAULT_BATCH_SIZE_BY_TRANSLATOR["sugoi"] if english else defaults.translate_batch_size
        )
        opencc_index = self.opencc_combo.findData(defaults.opencc_config)
        if opencc_index >= 0:
            self.opencc_combo.setCurrentIndex(opencc_index)
        self.glossary_edit.clear()
        self.wrap_check.setChecked(defaults.display_wrap_max_chars > 0)
        self.wrap_spin.setValue(
            DEFAULT_WRAP_CHARS_BY_TARGET[TargetLanguage.ENGLISH]
            if english
            else (defaults.display_wrap_max_chars or DEFAULT_WRAP_CHARS_BY_TARGET[TargetLanguage.SIMPLIFIED_CHINESE])
        )
        self.font_combo.setCurrentFont(QFont("Arial" if english else defaults.bilingual_font))
        self.ja_font_combo.setCurrentFont(QFont(defaults.bilingual_ja_font))
        self.zh_size_spin.setValue(defaults.bilingual_zh_font_size)
        self.ja_size_spin.setValue(defaults.bilingual_ja_font_size)
        for key, value in (
            ("zh", defaults.bilingual_zh_colour), ("ja", defaults.bilingual_ja_colour),
            ("male", defaults.bilingual_male_colour), ("female", defaults.bilingual_female_colour),
        ):
            self.colour_edits[key].setText(value)
            self._refresh_colour_button(self.colour_edits[key], self.colour_buttons[key])

    def snapshot(self) -> dict[str, object]:
        return {
            "context": self.context_spin.value(), "batch": self.batch_spin.value(),
            "opencc_config": str(self.opencc_combo.currentData() or DEFAULT_OPENCC_CONFIG),
            "glossary_path": self.glossary_edit.text(),
            "wrap_enabled": self.wrap_check.isChecked(), "wrap": self.wrap_spin.value(),
            "font": self.font_combo.currentFont().family(),
            "ja_font": self.ja_font_combo.currentFont().family(), "zh_size": self.zh_size_spin.value(),
            "ja_size": self.ja_size_spin.value(),
            **{f"{key}_colour": edit.text() for key, edit in self.colour_edits.items()},
        }

    def restore_snapshot(self, values: dict[str, object]) -> None:
        self.context_spin.setValue(int(values["context"]))
        self.batch_spin.setValue(int(values["batch"]))
        opencc_index = self.opencc_combo.findData(str(values.get("opencc_config", DEFAULT_OPENCC_CONFIG)))
        if opencc_index >= 0:
            self.opencc_combo.setCurrentIndex(opencc_index)
        self.glossary_edit.setText(str(values.get("glossary_path", "")))
        self.wrap_check.setChecked(bool(values["wrap_enabled"]))
        self.wrap_spin.setValue(int(values["wrap"]))
        self.font_combo.setCurrentFont(QFont(str(values["font"])))
        self.ja_font_combo.setCurrentFont(QFont(str(values["ja_font"])))
        self.zh_size_spin.setValue(int(values["zh_size"]))
        self.ja_size_spin.setValue(int(values["ja_size"]))
        for key in self.colour_edits:
            self.colour_edits[key].setText(str(values[f"{key}_colour"]))
            self._refresh_colour_button(self.colour_edits[key], self.colour_buttons[key])


class TaskReportDialog(QDialog):
    """Modal viewer for a task's translation review (.review.json) and terminology report (.terms.txt)."""

    def __init__(
        self,
        video_name: str,
        review_path: Path | None,
        terms_path: Path | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.review_path = review_path
        self.terms_path = terms_path
        self.setMinimumSize(760, 460)
        self.resize(860, 540)
        self.setWindowTitle(self.tr("Subtitle reports — {video}").format(video=video_name))

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        layout.addWidget(self.tabs, 1)

        # Tab 1: translation review
        review_page = QWidget(self)
        review_layout = QVBoxLayout(review_page)
        self.review_summary = QLabel(review_page)
        self.review_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.review_summary.setWordWrap(True)
        review_layout.addWidget(self.review_summary)
        self.review_table = QTableWidget(0, 5, review_page)
        self.review_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.review_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.review_table.horizontalHeader().setStretchLastSection(True)
        self.review_table.setHorizontalHeaderLabels([
            self.tr("#"),
            self.tr("Time"),
            self.tr("Japanese"),
            self.tr("Output"),
            self.tr("Issues"),
        ])
        review_layout.addWidget(self.review_table, 1)
        self.tabs.addTab(review_page, self.tr("Translation review"))

        # Tab 2: terminology report
        terms_page = QWidget(self)
        terms_layout = QVBoxLayout(terms_page)
        self.terms_path_label = QLabel(terms_page)
        self.terms_path_label.setTextFormat(Qt.TextFormat.PlainText)
        self.terms_path_label.setWordWrap(True)
        terms_layout.addWidget(self.terms_path_label)
        self.terms_edit = QPlainTextEdit(terms_page)
        self.terms_edit.setReadOnly(True)
        terms_layout.addWidget(self.terms_edit, 1)
        self.tabs.addTab(terms_page, self.tr("Terminology report"))

        # Buttons
        buttons = QHBoxLayout()
        self.open_folder_button = QPushButton(self.tr("Open report folder"), self)
        self.open_folder_button.clicked.connect(self._open_report_folder)
        self.close_button = QPushButton(self.tr("Close"), self)
        self.close_button.clicked.connect(self.accept)
        buttons.addWidget(self.open_folder_button)
        buttons.addStretch()
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

        self._load_reports()
        if self.review_path is None and self.terms_path is not None:
            self.tabs.setCurrentIndex(1)

    def _load_reports(self) -> None:
        if self.review_path is not None and self.review_path.is_file():
            try:
                data = json.loads(self.review_path.read_text(encoding="utf-8-sig"))
                cues = data.get("cues", []) if isinstance(data, dict) else None
                if not isinstance(cues, list) or any(not isinstance(cue, dict) for cue in cues):
                    raise ValueError(self.tr("Invalid review report format."))
                count = data.get("review_count", len(cues))
                if type(count) is not int or count < 0:
                    raise ValueError(self.tr("Invalid review report format."))
            except (OSError, ValueError) as exc:
                self.review_summary.setText(
                    self.tr("Could not read review report: {error}").format(error=exc)
                )
            else:
                if count:
                    self.review_summary.setText(
                        self.tr("{count} cues flagged for review — {path}").format(
                            count=count, path=self.review_path
                        )
                    )
                else:
                    self.review_summary.setText(
                        self.tr("No cues flagged for review — {path}").format(path=self.review_path)
                    )
                self.review_table.setRowCount(len(cues))
                for row, cue in enumerate(cues):
                    issues = cue.get("issues") or []
                    issue_text = ", ".join(str(x) for x in issues) if isinstance(issues, list) else str(issues)
                    action = str(cue.get("action") or "")
                    reason = f"{issue_text} ({action})" if issue_text and action else (issue_text or action)
                    values = (
                        str(cue.get("id") or ""),
                        str(cue.get("time") or ""),
                        str(cue.get("source") or ""),
                        str(cue.get("output") if cue.get("output") is not None else cue.get("candidate") or ""),
                        reason,
                    )
                    for col, text in enumerate(values):
                        item = QTableWidgetItem(text)
                        item.setToolTip(text)
                        self.review_table.setItem(row, col, item)
                self.review_table.resizeColumnsToContents()
        else:
            self.review_summary.setText(self.tr("No translation review report available for this task."))

        if self.terms_path is not None and self.terms_path.is_file():
            self.terms_path_label.setText(str(self.terms_path))
            try:
                self.terms_edit.setPlainText(self.terms_path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError) as exc:
                self.terms_edit.setPlainText(
                    self.tr("Could not read terminology report: {error}").format(error=exc)
                )
        else:
            self.terms_path_label.setText(self.tr("No terminology report available for this task."))
            self.terms_edit.setPlainText("")

        self.open_folder_button.setEnabled(self._active_report_folder() is not None)

    def _active_report_folder(self) -> Path | None:
        preferred = self.review_path if self.tabs.currentIndex() == 0 else self.terms_path
        fallback = self.terms_path if self.tabs.currentIndex() == 0 else self.review_path
        target = preferred or fallback
        return target.parent if target is not None and target.parent.exists() else None

    def _open_report_folder(self) -> None:
        folder = self._active_report_folder()
        if folder is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


class MainWindow(QMainWindow):
    UI_SETTINGS_VERSION = 3
    DEFAULT_WINDOW_WIDTH = 1280
    DEFAULT_WINDOW_HEIGHT = 720
    DEFAULT_LOG_HEIGHT = 140

    def __init__(
        self,
        controller: PipelineController | None = None,
        settings: QSettings | None = None,
        language_manager: LanguageManager | None = None,
    ) -> None:
        super().__init__()
        self.controller = controller or PipelineController(self)
        self.tasks: list[GuiTask] = []
        self._rows_by_id: dict[str, int] = {}
        self.settings = settings or QSettings("jp2zh-video-subs", "jp2zh-video-subs")
        application = QApplication.instance()
        if application is None:
            raise RuntimeError("QApplication must be created before MainWindow")
        self.language_manager = language_manager or LanguageManager(application, self.settings)
        if language_manager is None:
            self.language_manager.start()
        self._close_when_finished = False
        self._device_probe = QProcess(self)
        self._device_probe_refresh_pending = False
        self._memory_probe_only = False
        self._start_after_probe = False
        self._continue_gpu_after_probe = False
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._refresh_elapsed)
        self._stage_counts: dict[str, tuple[int, int]] = {}
        self._probe_timeout = QTimer(self)
        self._probe_timeout.setSingleShot(True)
        self._probe_timeout.timeout.connect(self._device_probe.kill)
        self._auto_vram_profile = True
        self._last_device_data: dict[str, object] | None = None
        self._device_probe_state = "idle"
        self._log_splitter_initialised = False
        self._target_change_guard = False
        self._active_target = TargetLanguage.SIMPLIFIED_CHINESE
        self._last_chinese_translator = TranslatorPreset.GALTRANSL
        self._last_chinese_batch_size = DEFAULT_BATCH_SIZE_BY_TRANSLATOR["galtransl"]
        self._last_chinese_wrap = DEFAULT_WRAP_CHARS_BY_TARGET[TargetLanguage.SIMPLIFIED_CHINESE]
        self._last_chinese_font = "Microsoft YaHei"
        self._last_english_batch_size = DEFAULT_BATCH_SIZE_BY_TRANSLATOR["sugoi"]
        self._last_english_wrap = DEFAULT_WRAP_CHARS_BY_TARGET[TargetLanguage.ENGLISH]
        self._last_english_font = "Arial"
        hide_windows_console(self._device_probe)
        self.setMinimumSize(self.DEFAULT_WINDOW_WIDTH, self.DEFAULT_WINDOW_HEIGHT)
        self.resize(self.DEFAULT_WINDOW_WIDTH, self.DEFAULT_WINDOW_HEIGHT)
        self.setAcceptDrops(True)
        self._apply_visual_style()
        self._build_ui()
        self._connect_signals()
        self._restore_settings()
        self.retranslate_ui()
        self._update_model_status()
        if self.probe_on_startup_action.isChecked():
            self._start_device_probe()
        else:
            self._device_probe_state = "disabled"
            self._refresh_device_status_text()

    def _apply_visual_style(self) -> None:
        self.setStyleSheet("""
            QWidget { font-size: 10pt; }
            QLineEdit, QComboBox, QSpinBox { min-height: 30px; }
            QPushButton { min-height: 30px; padding: 2px 10px; }
            QPushButton#primaryButton {
                min-height: 32px; min-width: 112px; font-weight: 600;
                color: white; background: #2563a8; border: 1px solid #1f5797; border-radius: 3px;
            }
            QPushButton#primaryButton:hover { background: #2f74bd; }
            QPushButton#primaryButton:disabled { background: #9aabba; border-color: #8d9aa5; }
            QGroupBox { font-weight: 600; margin-top: 9px; }
            QGroupBox::title { subcontrol-origin: margin; left: 9px; padding: 0 4px; }
            QTableWidget { gridline-color: #d5d5d5; }
        """)

    def _build_ui(self) -> None:
        central = QWidget(self)
        outer = QVBoxLayout(central)

        input_group = QGroupBox()
        self.input_group = input_group
        input_layout = QVBoxLayout(input_group)
        self.task_table = QTableWidget(0, 4)
        self.task_table.horizontalHeader().setStretchLastSection(True)
        self.task_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.task_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.task_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.task_table.verticalHeader().setDefaultSectionSize(31)
        input_layout.addWidget(self.task_table)
        queue_buttons = QHBoxLayout()
        self.add_files_button = QPushButton()
        self.add_folder_button = QPushButton()
        self.retry_button = QPushButton()
        self.retry_button.setEnabled(False)
        self.remove_button = QPushButton()
        self.clear_button = QPushButton()
        for button in (
            self.add_files_button,
            self.add_folder_button,
            self.retry_button,
            self.remove_button,
            self.clear_button,
        ):
            queue_buttons.addWidget(button)
        queue_buttons.addStretch()
        input_layout.addLayout(queue_buttons)

        settings_group = QGroupBox()
        self.settings_group = settings_group
        settings_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        settings_layout = QVBoxLayout(settings_group)
        settings_layout.setSpacing(5)
        model_layout = QGridLayout()
        self.model_layout = model_layout
        model_layout.setHorizontalSpacing(8)
        model_layout.setVerticalSpacing(2)
        self.asr_combo = QComboBox()
        self.asr_combo.setMinimumWidth(150)
        for preset in AsrPreset:
            self.asr_combo.addItem("", preset.value)
        self.translator_combo = QComboBox()
        self.translator_combo.setMinimumWidth(180)
        for preset in (TranslatorPreset.GALTRANSL, TranslatorPreset.SAKURA):
            self.translator_combo.addItem("", preset.value)
        self.target_language_combo = QComboBox()
        self.target_language_combo.setMinimumWidth(150)
        for language in TargetLanguage:
            self.target_language_combo.addItem("", language.value)
        self.target_language_combo.addItem("", "ja")
        self.cleanup_combo = QComboBox()
        for policy in CleanupPolicy:
            self.cleanup_combo.addItem("", policy.value)
        self.model_status_label = QLabel()
        self.device_status_label = QLabel()
        self.device_status_label.setWordWrap(False)
        self.device_status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self.refresh_device_button = QPushButton()
        self.refresh_device_button.setMinimumWidth(90)
        self.model_manager_button = QPushButton()
        self.model_manager_button.setMinimumWidth(90)
        self.output_edit = QLineEdit()
        self.output_browse = QPushButton()
        self.work_edit = QLineEdit()
        self.work_browse = QPushButton()
        self.asr_label = QLabel()
        self.translator_label = QLabel()
        self.target_language_label = QLabel()
        model_layout.addWidget(self.asr_label, 0, 0)
        model_layout.addWidget(self.target_language_label, 0, 1)
        model_layout.addWidget(self.translator_label, 0, 2)
        model_layout.addWidget(self.asr_combo, 1, 0)
        model_layout.addWidget(self.target_language_combo, 1, 1)
        model_layout.addWidget(self.translator_combo, 1, 2)
        model_layout.setColumnStretch(0, 3)
        model_layout.setColumnStretch(1, 3)
        model_layout.setColumnStretch(2, 4)
        settings_layout.addLayout(model_layout)
        status_row = QHBoxLayout()
        status_text = QVBoxLayout()
        status_text.setSpacing(2)
        status_text.addWidget(self.model_status_label)
        status_text.addWidget(self.device_status_label)
        status_row.addLayout(status_text, 1)
        status_row.addWidget(self.model_manager_button)
        status_row.addWidget(self.refresh_device_button)
        settings_layout.addLayout(status_row)
        path_layout = QGridLayout()
        self.path_layout = path_layout
        path_layout.setHorizontalSpacing(8)
        path_layout.setVerticalSpacing(1)
        self.output_label = QLabel()
        self.work_label = QLabel()
        self.cleanup_label = QLabel()
        for label in (self.output_label, self.work_label, self.cleanup_label):
            label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            label.setContentsMargins(0, 2, 0, 0)
        path_layout.addWidget(self.output_label, 0, 0)
        path_layout.addWidget(self.output_edit, 0, 1)
        path_layout.addWidget(self.output_browse, 0, 2)
        path_layout.addWidget(self.work_label, 1, 0)
        path_layout.addWidget(self.work_edit, 1, 1)
        path_layout.addWidget(self.work_browse, 1, 2)
        path_layout.addWidget(self.cleanup_label, 2, 0)
        path_layout.addWidget(self.cleanup_combo, 2, 1, 1, 2)
        path_layout.setColumnStretch(1, 1)
        settings_layout.addLayout(path_layout)

        common_group = QGroupBox()
        self.common_group = common_group
        common_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        common_layout = QGridLayout(common_group)
        common_layout.setContentsMargins(9, 7, 9, 7)
        common_layout.setVerticalSpacing(2)
        self.recursive_check = QCheckBox()
        self.bilingual_check = QCheckBox()
        self.japanese_check = QCheckBox()
        self.quality_check = QCheckBox()
        self.resume_check = QCheckBox()
        self.copy_check = QCheckBox()
        self.speaker_check = QCheckBox()
        self.vram_combo = QComboBox()
        self.vram_combo.setMinimumWidth(150)
        for value in VRAM_PROFILES:
            self.vram_combo.addItem("", value)
        self.advanced_dialog = AdvancedSettingsDialog(self)
        self.context_spin = self.advanced_dialog.context_spin
        self.batch_spin = self.advanced_dialog.batch_spin
        self.opencc_combo = self.advanced_dialog.opencc_combo
        self.glossary_edit = self.advanced_dialog.glossary_edit
        self.wrap_spin = self.advanced_dialog.wrap_spin
        self.font_combo = self.advanced_dialog.font_combo
        self.ja_font_combo = self.advanced_dialog.ja_font_combo
        self.zh_size_spin = self.advanced_dialog.zh_size_spin
        self.ja_size_spin = self.advanced_dialog.ja_size_spin
        self.zh_colour_edit = self.advanced_dialog.colour_edits["zh"]
        self.ja_colour_edit = self.advanced_dialog.colour_edits["ja"]
        self.male_colour_edit = self.advanced_dialog.colour_edits["male"]
        self.female_colour_edit = self.advanced_dialog.colour_edits["female"]
        self.colour_buttons = self.advanced_dialog.colour_buttons
        common_layout.addWidget(self.recursive_check, 0, 0)
        common_layout.addWidget(self.bilingual_check, 0, 1)
        common_layout.addWidget(self.quality_check, 0, 2)
        common_layout.addWidget(self.resume_check, 1, 0)
        common_layout.addWidget(self.copy_check, 1, 1)
        common_layout.addWidget(self.speaker_check, 1, 2)
        common_layout.addWidget(self.japanese_check, 2, 0)
        performance_row = QHBoxLayout()
        self.vram_label = QLabel()
        performance_row.addWidget(self.vram_label)
        performance_row.addWidget(self.vram_combo)
        performance_row.addSpacing(8)
        self.vram_note = QLabel()
        self.vram_note.setMinimumWidth(0)
        self.vram_note.setWordWrap(True)
        performance_row.addWidget(self.vram_note, 1)
        common_layout.addLayout(performance_row, 2, 1, 1, 2)

        queue_row = QHBoxLayout()
        self.queue_mode_label = QLabel()
        self.queue_mode_combo = QComboBox()
        self.queue_mode_combo.addItem("", "video")
        self.queue_mode_combo.addItem("", "staged")
        self.extraction_combo = QComboBox()
        self.extraction_combo.addItem("", 1)
        self.extraction_combo.addItem("", 2)
        self.extraction_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.extraction_combo.setEnabled(False)
        self.queue_mode_combo.currentIndexChanged.connect(
            lambda: self.extraction_combo.setEnabled(self.queue_mode_combo.currentData() == "staged")
        )
        queue_row.addWidget(self.queue_mode_label)
        queue_row.addWidget(self.queue_mode_combo, 1)
        queue_row.addWidget(self.extraction_combo)
        self.advanced_button = QPushButton()
        queue_row.addWidget(self.advanced_button)
        common_layout.addLayout(queue_row, 3, 0, 1, 3)

        guidance_group = QGroupBox()
        self.guidance_group = guidance_group
        guidance_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        guidance_layout = QVBoxLayout(guidance_group)
        guidance_layout.setContentsMargins(9, 6, 9, 6)
        self.guidance_label = QLabel()
        self.guidance_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.guidance_label.setWordWrap(True)
        self.guidance_label.setStyleSheet("color: #666;")
        guidance_layout.addWidget(self.guidance_label, 1)

        settings_container = QWidget()
        settings_container_layout = QVBoxLayout(settings_container)
        settings_container_layout.setContentsMargins(0, 0, 0, 0)
        settings_container_layout.addWidget(settings_group)
        settings_container_layout.addWidget(common_group)
        settings_container_layout.addWidget(guidance_group, 1)

        content_splitter = QSplitter(Qt.Orientation.Horizontal)
        content_splitter.addWidget(input_group)
        content_splitter.addWidget(settings_container)
        content_splitter.setStretchFactor(0, 1)
        content_splitter.setStretchFactor(1, 1)
        content_splitter.setSizes([600, 650])

        progress_row = QHBoxLayout()
        self.current_label = QLabel()
        self.current_label.setTextFormat(Qt.TextFormat.PlainText)
        self.current_label.setWordWrap(True)
        self.current_label.setMaximumWidth(620)
        self.overall_progress = QProgressBar()
        self.overall_progress.setRange(0, 100)
        self.log_toggle = QCheckBox()
        self.log_toggle.setChecked(True)
        progress_row.addWidget(self.current_label)
        progress_row.addWidget(self.overall_progress, 1)
        progress_row.addWidget(self.log_toggle)

        content_panel = QWidget()
        self.content_panel = content_panel
        content_panel_layout = QVBoxLayout(content_panel)
        content_panel_layout.setContentsMargins(0, 0, 0, 0)
        content_panel_layout.addWidget(content_splitter, 1)
        content_panel_layout.addLayout(progress_row)

        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMaximumBlockCount(5000)
        self.log_edit.setMinimumHeight(100)

        log_splitter = LogSplitter(Qt.Orientation.Vertical)
        self.log_splitter = log_splitter
        log_splitter.setChildrenCollapsible(False)
        log_splitter.setHandleWidth(10)
        log_splitter.addWidget(content_panel)
        log_splitter.addWidget(self.log_edit)
        self.log_splitter_handle = log_splitter.handle(1)
        log_splitter.setStretchFactor(0, 0)
        log_splitter.setStretchFactor(1, 1)
        log_splitter.setSizes([500, self.DEFAULT_LOG_HEIGHT])
        outer.addWidget(log_splitter, 1)

        self.start_button = QPushButton()
        self.start_button.setObjectName("primaryButton")
        self.continue_button = QPushButton()
        self.continue_button.hide()
        self.cancel_button = QPushButton()
        self.cancel_button.setEnabled(False)
        self.open_work_button = QPushButton()
        self.open_output_button = QPushButton()
        self.top_actions = QWidget()
        top_actions_layout = QHBoxLayout(self.top_actions)
        top_actions_layout.setContentsMargins(0, 1, 4, 1)
        top_actions_layout.setSpacing(6)
        for button in (self.start_button, self.continue_button, self.cancel_button, self.open_work_button, self.open_output_button):
            top_actions_layout.addWidget(button)
        self.setCentralWidget(central)
        for control in (
            self.output_edit,
            self.output_browse,
            self.work_edit,
            self.work_browse,
            self.cleanup_combo,
        ):
            # Native Windows styles add borders/padding to stylesheet min-height;
            # clear that content minimum before fixing the total widget height.
            control.setStyleSheet("min-height: 0px;")
            control.ensurePolished()
            control.setFixedHeight(32)
        self._build_language_menu()
        self.menuBar().setCornerWidget(self.top_actions, Qt.Corner.TopRightCorner)

    def _build_language_menu(self) -> None:
        self.settings_menu = self.menuBar().addMenu("")
        self.language_menu = self.settings_menu.addMenu("")
        self.language_actions: dict[str, QAction] = {}
        group = QActionGroup(self)
        group.setExclusive(True)
        for code in ("system", "zh_CN", "zh_TW", "en"):
            action = QAction(self)
            action.setCheckable(True)
            action.setData(code)
            action.triggered.connect(lambda _checked=False, value=code: self.language_manager.set_language(value))
            group.addAction(action)
            self.language_menu.addAction(action)
            self.language_actions[code] = action
        self.settings_menu.addSeparator()
        self.behaviour_menu = self.settings_menu.addMenu("")
        self.probe_on_startup_action = QAction(self)
        self.probe_on_startup_action.setCheckable(True)
        self.probe_on_startup_action.setChecked(True)
        self.open_output_on_finish_action = QAction(self)
        self.open_output_on_finish_action.setCheckable(True)
        self.behaviour_menu.addAction(self.probe_on_startup_action)
        self.behaviour_menu.addAction(self.open_output_on_finish_action)
        self.settings_menu.addSeparator()
        self.open_config_action = self.settings_menu.addAction("")
        self.reset_settings_action = self.settings_menu.addAction("")

        self.help_menu = self.menuBar().addMenu("")
        self.user_guide_action = self.help_menu.addAction("")
        self.help_menu.addSeparator()
        self.about_action = self.help_menu.addAction("")

    @staticmethod
    def _replace_combo_labels(combo: QComboBox, labels: dict[str | int, str]) -> None:
        current = combo.currentData()
        for index in range(combo.count()):
            value = combo.itemData(index)
            if value in labels:
                combo.setItemData(index, labels[value], Qt.ItemDataRole.UserRole + 1)
                combo.setItemText(index, labels[value])
        restored = combo.findData(current)
        if restored >= 0:
            combo.setCurrentIndex(restored)

    def _align_settings_form_columns(self) -> None:
        label_width = max(
            label.sizeHint().width()
            for label in (self.output_label, self.work_label, self.cleanup_label)
        )
        self.path_layout.setColumnMinimumWidth(0, label_width)
        self.path_layout.invalidate()
        self.model_layout.invalidate()

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.tr("Japanese Video Subtitle Tool"))
        self.input_group.setTitle(self.tr("Input tasks (drop videos or folders here)"))
        self.task_table.setHorizontalHeaderLabels([
            self.tr("Video"), self.tr("Status"), self.tr("Progress"), self.tr("Output")
        ])
        self.add_files_button.setText(self.tr("Add videos"))
        self.add_folder_button.setText(self.tr("Add folder"))
        self.retry_button.setText(self.tr("Retry failed"))
        self.retry_button.setToolTip(self.tr("Reset selected failed or cancelled tasks (or all of them) back to Waiting."))
        self.remove_button.setText(self.tr("Remove selected"))
        self.clear_button.setText(self.tr("Clear"))
        self.settings_group.setTitle(self.tr("Models and common settings"))
        self.asr_label.setText(self.tr("ASR model"))
        self.translator_label.setText(self.tr("Translation model"))
        self.target_language_label.setText(self.tr("Subtitle language"))
        self._replace_combo_labels(self.asr_combo, {
            AsrPreset.ANIME.value: self.tr("Anime (recommended)"),
            AsrPreset.QWEN.value: "Qwen",
        })
        self._replace_combo_labels(self.translator_combo, {
            TranslatorPreset.GALTRANSL.value: self.tr("GalTransl 7B (recommended)"),
            TranslatorPreset.SAKURA.value: "Sakura 14B",
            TranslatorPreset.SUGOI.value: "Sugoi 14B Ultra",
        })
        self._replace_combo_labels(self.target_language_combo, {
            TargetLanguage.SIMPLIFIED_CHINESE.value: self.tr("Simplified Chinese"),
            TargetLanguage.TRADITIONAL_CHINESE.value: self.tr("Traditional Chinese"),
            TargetLanguage.ENGLISH.value: self.tr("English (Experimental)"),
            "ja": self.tr("Japanese SRT only"),
        })
        self.target_language_combo.setToolTip(self.tr(
            "Japanese SRT only runs speech recognition and timing. No translation model is needed."
        ))
        self.refresh_device_button.setText(self.tr("Probing…") if self._device_probe_state == "running" else self.tr("Refresh"))
        self.model_manager_button.setText(self.tr("Manage models…"))
        self.output_label.setText(self.tr("Output folder"))
        self.work_label.setText(self.tr("Work folder"))
        self.cleanup_label.setText(self.tr("After success"))
        self.output_browse.setText(self.tr("Browse…"))
        self.work_browse.setText(self.tr("Browse…"))
        self._replace_combo_labels(self.cleanup_combo, {
            CleanupPolicy.KEEP_ALL.value: self.tr("Keep all intermediate files"),
            CleanupPolicy.DELETE_AUDIO.value: self.tr("Delete WAV after success"),
            CleanupPolicy.FINAL_ONLY.value: self.tr("Keep only final subtitles, QC report, and logs"),
        })
        self.common_group.setTitle(self.tr("Output and performance"))
        self.recursive_check.setText(self.tr("Scan subfolders"))
        self.bilingual_check.setText(self.tr("Generate bilingual ASS"))
        self.japanese_check.setText(self.tr("Also save Japanese SRT"))
        self.japanese_check.setToolTip(self.tr("Save a separate Japanese SRT alongside the translation."))
        self.quality_check.setText(self.tr("Generate quality report"))
        self.quality_check.setToolTip(self.tr("Flags subtitle structure and possible risks; without an audio-verified reference, it does not measure recognition accuracy."))
        self.resume_check.setText(self.tr("Resume completed stages"))
        self.resume_check.setToolTip(self.tr("Reuse complete WAV, Japanese SRT, and translated subtitle files; disable this after changing models or key settings."))
        self.copy_check.setText(self.tr("Copy subtitles beside video"))
        self.speaker_check.setText(self.tr("Colour by speaker gender"))
        self.queue_mode_label.setText(self.tr("Queue mode"))
        self._replace_combo_labels(self.queue_mode_combo, {
            "video": self.tr("Finish each video"),
            "staged": self.tr("Process queue by stage"),
        })
        self.queue_mode_combo.setToolTip(self.tr(
            "Stage mode extracts all audio, then transcribes all videos, then translates. It uses more temporary disk space."
        ))
        self._replace_combo_labels(self.extraction_combo, {
            1: self.tr("1 extraction worker"),
            2: self.tr("2 extraction workers"),
        })
        self.vram_label.setText(self.tr("GPU memory profile:"))
        self._replace_combo_labels(self.vram_combo, {
            12: self.tr("12 GiB and above"),
            10: "10 GiB",
            8: "8 GiB",
            6: "6 GiB",
            4: "4 GiB",
        })
        self._update_vram_profile_tooltip()
        self._update_vram_note()
        self.advanced_button.setText(self.tr("Advanced settings…"))
        self.advanced_button.setToolTip(self.tr("Advanced subtitle and translation settings…"))
        self.guidance_group.setTitle(self.tr("Subtitle output"))
        self._update_output_summary()
        self.log_toggle.setText(self.tr("Show logs"))
        resize_log_text = self.tr("Drag to resize the log panel")
        self.log_splitter_handle.setToolTip(resize_log_text)
        self.log_splitter_handle.setAccessibleName(resize_log_text)
        self.start_button.setText(self.tr("Start"))
        self.continue_button.setText(self.tr("Continue unfinished tasks"))
        self.cancel_button.setText(self.tr("Cancel"))
        self.open_work_button.setText(self.tr("Open work folder"))
        self.open_output_button.setText(self.tr("Open output folder"))
        self.settings_menu.setTitle(self.tr("Settings"))
        self.language_menu.setTitle(self.tr("Language"))
        self.language_actions["system"].setText(self.tr("System language"))
        for code in ("zh_CN", "zh_TW", "en"):
            self.language_actions[code].setText(self.language_manager.specs[code].name)
        self.language_actions[self.language_manager.requested_code].setChecked(True)
        self.behaviour_menu.setTitle(self.tr("Startup and behaviour"))
        self.probe_on_startup_action.setText(self.tr("Probe device at startup"))
        self.open_output_on_finish_action.setText(self.tr("Open output folder when queue finishes"))
        self.open_config_action.setText(self.tr("Open configuration folder"))
        self.reset_settings_action.setText(self.tr("Restore all defaults…"))
        self.help_menu.setTitle(self.tr("Help"))
        self.user_guide_action.setText(self.tr("User guide"))
        self.about_action.setText(self.tr("About"))
        self.advanced_dialog.retranslate_ui()
        self.advanced_dialog.set_target_language(self._active_target)
        self.advanced_dialog.set_translator(str(self.translator_combo.currentData()))
        self._align_settings_form_columns()
        self._update_model_status()
        self._refresh_device_status_text()
        self._rerender_tasks()
        if any(task.gpu_interrupted for task in self.tasks):
            self.current_label.setText(self.tr("Queue paused for GPU memory"))
        elif not self.tasks:
            self.current_label.setText(self.tr("Waiting for tasks"))

    def _connect_signals(self) -> None:
        self.add_files_button.clicked.connect(self._choose_files)
        self.add_folder_button.clicked.connect(self._choose_folder)
        self.retry_button.clicked.connect(self._retry_failed)
        self.remove_button.clicked.connect(self._remove_selected)
        self.clear_button.clicked.connect(self._clear_tasks)
        self.task_table.customContextMenuRequested.connect(self._show_task_context_menu)
        self.task_table.cellDoubleClicked.connect(self._task_row_double_clicked)
        self.output_browse.clicked.connect(lambda: self._choose_directory(self.output_edit))
        self.work_browse.clicked.connect(lambda: self._choose_directory(self.work_edit))
        self.start_button.clicked.connect(self._start)
        self.continue_button.clicked.connect(self._continue_after_gpu_pause)
        self.cancel_button.clicked.connect(self._cancel_queue)
        self.open_work_button.clicked.connect(self._open_work)
        self.open_output_button.clicked.connect(self._open_output)
        self.asr_combo.currentIndexChanged.connect(self._update_model_status)
        self.vram_combo.currentIndexChanged.connect(self._update_vram_note)
        self.vram_combo.activated.connect(self._vram_profile_selected)
        self.translator_combo.currentIndexChanged.connect(self._translator_changed)
        self.target_language_combo.currentIndexChanged.connect(self._target_language_changed)
        self.bilingual_check.toggled.connect(self._bilingual_changed)
        self.copy_check.toggled.connect(self._update_output_summary)
        self.japanese_check.toggled.connect(self._update_output_summary)
        self.speaker_check.toggled.connect(self._update_model_status)
        self.advanced_button.clicked.connect(self._show_advanced_settings)
        self.refresh_device_button.clicked.connect(self._start_device_probe)
        self.model_manager_button.clicked.connect(self._open_model_manager)
        self.log_toggle.toggled.connect(self.log_edit.setVisible)
        for edit in (self.output_edit, self.work_edit):
            edit.textChanged.connect(edit.setToolTip)
        self._device_probe.finished.connect(self._device_probe_finished)
        self._device_probe.errorOccurred.connect(self._device_probe_error)
        self.controller.task_updated.connect(self._update_task_row)
        self.controller.log_received.connect(self._append_log)
        self.controller.overall_progress_changed.connect(self.overall_progress.setValue)
        self.controller.running_changed.connect(self._update_queue_controls)
        self.controller.running_changed.connect(self._track_queue_time)
        self.controller.staged_progress.connect(self._update_staged_progress)
        self.controller.queue_finished.connect(self._queue_finished)
        self.language_manager.language_changed.connect(lambda _code: self.retranslate_ui())
        self.probe_on_startup_action.toggled.connect(
            lambda checked: self.settings.setValue("probe_device_on_startup", checked)
        )
        self.open_output_on_finish_action.toggled.connect(
            lambda checked: self.settings.setValue("open_output_on_finish", checked)
        )
        self.open_config_action.triggered.connect(self._open_config_folder)
        self.reset_settings_action.triggered.connect(self._restore_all_defaults)
        self.user_guide_action.triggered.connect(self._open_user_guide)
        self.about_action.triggered.connect(self._show_about)

    def _translator_changed(self) -> None:
        if self._target_change_guard:
            return
        if self._active_target != TargetLanguage.ENGLISH and self.translator_combo.currentData():
            self._last_chinese_translator = TranslatorPreset(self.translator_combo.currentData())
        self.advanced_dialog.set_translator(str(self.translator_combo.currentData()))
        self._update_model_status()

    def _update_translation_controls(self) -> None:
        translate = self.target_language_combo.currentData() != "ja"
        for widget in (
            self.translator_label, self.bilingual_check, self.japanese_check, self.advanced_button,
        ):
            widget.setEnabled(translate)
        self.translator_combo.setEnabled(translate and self.translator_combo.count() > 1)
        self.speaker_check.setEnabled(translate and self.bilingual_check.isChecked())
        self._update_vram_profile_tooltip()

    def _bilingual_changed(self) -> None:
        self._update_translation_controls()
        self._update_model_status()
        self._update_output_summary()

    def _update_output_summary(self) -> None:
        from video_to_zh_srt import job_output_language, output_path_for, subtitle_copy_paths, subtitle_output_paths

        config = self._config_from_ui()
        source = Path("video.mp4")
        output = output_path_for(source, source, Path("output"), False, job_output_language(config))
        subtitles = subtitle_output_paths(output, config)
        copies = subtitle_copy_paths(source, subtitles, config) if config.copy_to_video_dir else {}
        names = ", ".join(path.name.removeprefix("video") for path in subtitles.values())
        copied = ", ".join(path.name.removeprefix("video") for _, path in copies.values())
        self.guidance_label.setText(
            self.tr("Output folder · {files}").format(files=names) + "\n"
            + (self.tr("Beside each video · {files}").format(files=copied)
               if copied else self.tr("Copy beside video is off"))
        )
        self._update_start_actions()

    def _update_vram_profile_tooltip(self) -> None:
        text = (
            self.tr("Qwen ASR requires the 12 GiB profile or above.")
            if self.target_language_combo.currentData() == "ja"
            else self.tr("Profiles below 12 GiB require Anime Whisper and GalTransl 7B.")
        )
        self.vram_combo.setToolTip(text)

    def _populate_translator_combo(self, target: TargetLanguage, selected: TranslatorPreset) -> None:
        allowed = (
            (TranslatorPreset.SUGOI,)
            if target == TargetLanguage.ENGLISH
            else (TranslatorPreset.GALTRANSL, TranslatorPreset.SAKURA)
        )
        self.translator_combo.clear()
        for preset in allowed:
            self.translator_combo.addItem("", preset.value)
        wanted = selected if selected in allowed else allowed[0]
        self.translator_combo.setCurrentIndex(self.translator_combo.findData(wanted.value))
        self._update_translation_controls()
        self._replace_combo_labels(self.translator_combo, {
            TranslatorPreset.GALTRANSL.value: self.tr("GalTransl 7B (recommended)"),
            TranslatorPreset.SAKURA.value: "Sakura 14B",
            TranslatorPreset.SUGOI.value: "Sugoi 14B Ultra",
        })

    def _target_language_changed(self) -> None:
        if self._target_change_guard or self.target_language_combo.currentData() is None:
            return
        selected = self.target_language_combo.currentData()
        self._update_translation_controls()
        if selected == "ja":
            self._update_model_status()
            self._update_output_summary()
            return
        new_target = TargetLanguage(selected)
        old_target = self._active_target
        if old_target == new_target:
            self._update_model_status()
            self._update_output_summary()
            return
        current_wrap = self.wrap_spin.value() if self.advanced_dialog.wrap_check.isChecked() else 0
        if old_target == TargetLanguage.ENGLISH:
            self._last_english_batch_size = self.batch_spin.value()
            self._last_english_wrap = current_wrap
            self._last_english_font = self.font_combo.currentFont().family()
        else:
            self._last_chinese_batch_size = self.batch_spin.value()
            self._last_chinese_wrap = current_wrap
            self._last_chinese_font = self.font_combo.currentFont().family()

        self._target_change_guard = True
        try:
            if new_target == TargetLanguage.ENGLISH:
                self._populate_translator_combo(new_target, TranslatorPreset.SUGOI)
                batch, wrap = self._last_english_batch_size, self._last_english_wrap
                target_font = self._last_english_font
            else:
                # A temporary fallback must not replace the user's last explicit choice.
                preferred = self._last_chinese_translator
                if not profile_supports_models(self.vram_combo.currentData(), "anime", preferred):
                    preferred = TranslatorPreset.GALTRANSL
                self._populate_translator_combo(new_target, preferred)
                batch, wrap = self._last_chinese_batch_size, self._last_chinese_wrap
                target_font = self._last_chinese_font
            self.batch_spin.setValue(batch)
            self.advanced_dialog.wrap_check.setChecked(wrap > 0)
            self.wrap_spin.setValue(wrap or DEFAULT_WRAP_CHARS_BY_TARGET[new_target])
            self.font_combo.setCurrentFont(QFont(target_font))
            self._active_target = new_target
        finally:
            self._target_change_guard = False
        self.advanced_dialog.set_target_language(new_target)
        self.advanced_dialog.set_translator(str(self.translator_combo.currentData()))
        self._update_model_status()
        self._update_output_summary()

    def _update_log_splitter_floor(self) -> int | None:
        if not hasattr(self, "log_splitter"):
            return None
        extra_height = max(0, self.height() - self.DEFAULT_WINDOW_HEIGHT)
        content_floor = (
            self.log_splitter.height()
            - self.log_splitter.handleWidth()
            - self.DEFAULT_LOG_HEIGHT
            - extra_height
        )
        if content_floor > 0:
            self.content_panel.setMinimumHeight(content_floor)
            return content_floor
        return None

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt virtual method
        super().resizeEvent(event)
        self._update_log_splitter_floor()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt virtual method
        super().showEvent(event)
        content_floor = self._update_log_splitter_floor()
        if not self._log_splitter_initialised and content_floor is not None:
            available_height = self.log_splitter.height() - self.log_splitter.handleWidth()
            self.log_splitter.setSizes([
                content_floor,
                max(self.log_edit.minimumHeight(), available_height - content_floor),
            ])
            self._log_splitter_initialised = True

    @property
    def _queue_locked(self) -> bool:
        return self._start_after_probe or self.controller.is_running

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._queue_locked:
            return
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        if self._queue_locked:
            return
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        self.add_paths(paths)
        event.acceptProposedAction()

    def add_paths(self, paths: list[Path]) -> int:
        if self._queue_locked:
            return 0
        videos = discover_dropped_videos(paths, self.recursive_check.isChecked())
        existing = {os.path.normcase(task.video) for task in self.tasks}
        added = 0
        for video in videos:
            if os.path.normcase(video) in existing:
                continue
            task = GuiTask(video)
            self.tasks.append(task)
            existing.add(os.path.normcase(video))
            self._append_task_row(task)
            added += 1
        if added:
            self._save_queue_state()
        return added

    def _task_status_text(self, task: GuiTask) -> str:
        if task.status == TaskStatus.COMPLETED and task.no_japanese_cues:
            return self.tr("Completed (no subtitle cues)")
        if task.status == TaskStatus.COMPLETED and task.review_count:
            return self.tr("Completed ({count} cues need review)").format(count=task.review_count)
        if task.status == TaskStatus.FAILED and task.outputs:
            return self.tr("Failed during {step} · check existing subtitles").format(step=self._operation_text(task))
        if task.status in (TaskStatus.WAITING, TaskStatus.FAILED, TaskStatus.CANCELLED) and not task.source_available:
            return self.tr("Source video unavailable")
        if task.status == TaskStatus.RUNNING:
            label = self._operation_text(task)
            if task.operation_started is not None and task.operation_seconds >= 10:
                label = self.tr("{step} · {seconds}s elapsed").format(step=label, seconds=task.operation_seconds)
            return label
        statuses = {
            TaskStatus.WAITING: self.tr("Waiting"),
            TaskStatus.RUNNING: self.tr("Processing"),
            TaskStatus.COMPLETED: self.tr("Completed"),
            TaskStatus.FAILED: self.tr("Failed"),
            TaskStatus.CANCELLED: self.tr("Cancelled"),
        }
        return statuses[task.status]

    def _operation_text(self, task: GuiTask) -> str:
        details = {
            "waiting_next": self.tr("Waiting for next step"),
            "prepare_ass": self.tr("Checking ASS inputs"),
            "prepare_quality": self.tr("Checking quality report inputs"),
            "quality_structure": self.tr("Checking subtitle structure"),
            "quality_vad": self.tr("Reanalysing speech in audio"),
            "quality_coverage": self.tr("Checking speech coverage"),
            "quality_gaps": self.tr("Analysing subtitle gaps"),
            "quality_translation": self.tr("Checking translated subtitles"),
            "quality_write": self.tr("Writing quality report"),
            "quality_metrics": self.tr("Saving quality statistics"),
            "export_ja": self.tr("Exporting Japanese subtitles"),
            "copy_srt": self.tr("Copying translated subtitles"),
            "copy_ass": self.tr("Copying bilingual subtitles"),
            "copy_ja": self.tr("Copying Japanese subtitles"),
            "verify_outputs": self.tr("Verifying output files"),
            "save_results": self.tr("Saving completion record"),
            "waiting_exit": self.tr("Waiting for worker to exit"),
            "prepare_asr": self.tr("Preparing Japanese ASR"),
            "load_translation": self.tr("Loading translation model"),
            "generate_ass": self.tr("Generating bilingual ASS"),
            "generate_quality": self.tr("Generating quality report"),
            "anime_loading": self.tr("Loading Anime model"),
            "anime_recognising": self.tr("Running Anime recognition ({current}/{total})"),
            "forced_alignment": self.tr("Running forced alignment ({current}/{total})"),
            "qwen_recognising": self.tr("Running Qwen recognition ({current}/{total})"),
            "semantic_scenes": self.tr("Analysing semantic scenes"),
            "speech_segments": self.tr("Analysing speech segments"),
            "qwen_running": self.tr("Running Qwen Japanese ASR"),
            "asr_finalising": self.tr("Finalising Japanese subtitles"),
            "translating": self.tr("Translating subtitles ({current}/{total})"),
        }
        if task.detail_key == "quality_vad" and task.detail_args.get("total"):
            return self.tr("Reanalysing speech in audio ({current}/{total})").format(**task.detail_args)
        if task.detail_key in details:
            return details[task.detail_key].format(**task.detail_args)
        if task.detail:
            return task.detail
        stages = {
            "extract": self.tr("Extracting audio"),
            "asr": self.tr("Japanese ASR"),
            "translate": self.tr("Translation"),
            "ass": self.tr("Generating ASS"),
            "quality": self.tr("Quality check"),
            "cleanup": self.tr("Cleaning intermediate files"),
        }
        return stages.get(task.stage, task.stage or self.tr("Processing"))

    def _track_queue_time(self, running: bool) -> None:
        self._stage_counts.clear()
        self.current_label.setStyleSheet("")
        self.current_label.setToolTip("")
        if running:
            self._elapsed_timer.start()
        else:
            self._elapsed_timer.stop()

    def _slow_hint(self, task: GuiTask) -> str:
        if not task.warning_level:
            return ""
        if task.warning_level == 1:
            return self.tr("No recent progress. Check the task log.")
        if task.detail_key == "quality_vad":
            return self.tr("Audio analysis may take longer on long videos. Check the task log.")
        if task.detail_key == "waiting_exit":
            return self.tr("Outputs were recorded. The worker is still shutting down.")
        if task.detail_key.startswith("copy_"):
            return self.tr("Check the video drive and close any program locking the subtitle.")
        return self.tr("Check free space, write access and file locks in the work and output folders.")

    def _refresh_elapsed(self) -> None:
        # Do not stat videos, rebuild settings, or persist the queue from a timer.
        for task in self.tasks:
            if task.status != TaskStatus.RUNNING or task.operation_started is None:
                continue
            previous = task.warning_level
            task.update_elapsed()
            if task.warning_level > previous:
                self._append_log(f"\n{self._task_status_text(task)} · {self._slow_hint(task)}\n")
            if task.operation_seconds >= 10 and task.task_id in self._rows_by_id:
                self._display_operation(task, self._task_status_text(task))

    def _display_operation(self, task: GuiTask, label: str) -> None:
        hint = self._slow_hint(task)
        cell = self.task_table.item(self._rows_by_id[task.task_id], 1)
        cell.setText(label)
        cell.setToolTip(f"{label}\n{hint}" if hint else label)
        cell.setForeground(QColor("#b35b00") if hint else self.task_table.palette().text())
        if task.status != TaskStatus.RUNNING:
            return
        if self.controller.config.staged_queue:
            if task.operation_started is None:
                return
            if task.detail_key != "waiting_exit":
                stage = task.detail_key.removeprefix("prepare_") if task.detail_key.startswith("prepare_") else task.stage
                counts = self._stage_counts.get(stage) if (
                    task.detail_key.startswith(("prepare_", "quality_", "generate_")) or task.detail_key == "cleanup"
                ) else None
                if counts is None:
                    counts = (sum(item.status == TaskStatus.COMPLETED for item in self.tasks), len(self.tasks))
                label = f"{label} · {counts[0]}/{counts[1]}"
        else:
            label = self.tr("{video} — {status}").format(video=task.video.name[:60], status=label)
        self.current_label.setStyleSheet("color: #b35b00;" if hint else "")
        self.current_label.setToolTip(hint)
        self.current_label.setText(f"{label} · {hint}" if hint else label)

    def _task_error_text(self, task: GuiTask) -> str:
        if task.error:
            if task.outputs and task.detail_key.startswith("copy_") and task.error_code in (
                "winerror=5", "winerror=32", "winerror=33", "errno=13", "errno=16",
            ):
                return self.tr("Check video folder permissions and close any program using the subtitle. {error}").format(
                    error=task.error,
                )
            return task.error
        errors = {
            "incomplete": self.tr("Worker exited without confirming completion"),
            "stage_failed": self.tr("Pipeline stage failed"),
            "job_failed": self.tr("Task failed"),
            "process_crashed": self.tr("Pipeline process crashed"),
            "exit_code": self.tr("Pipeline exit code: {code}"),
            "failed_to_start": self.tr("Could not start the pipeline process"),
        }
        if task.error_key in errors:
            return errors[task.error_key].format(**task.error_args)
        return ""

    def _rerender_tasks(self) -> None:
        for task in self.tasks:
            self._update_task_row(task)

    def _append_task_row(self, task: GuiTask) -> None:
        row = self.task_table.rowCount()
        self.task_table.insertRow(row)
        self._rows_by_id[task.task_id] = row
        video_item = QTableWidgetItem(str(task.video))
        video_item.setToolTip(str(task.video))
        task_text = self._task_status_text(task)
        status_item = QTableWidgetItem(task_text)
        status_item.setToolTip(task_text)
        self.task_table.setItem(row, 0, video_item)
        self.task_table.setItem(row, 1, status_item)
        self.task_table.setItem(row, 2, QTableWidgetItem(f"{task.progress_percent}%"))
        self.task_table.setItem(row, 3, QTableWidgetItem(""))
        self._update_retry_button()
        self._update_start_actions()

    def _update_task_row(self, task: GuiTask) -> None:
        row = self._rows_by_id.get(task.task_id)
        if row is None:
            return
        task_text = self._task_status_text(task)
        error_text = self._task_error_text(task)
        status_text = task_text if not error_text else self.tr("{status}: {error}").format(status=task_text, error=error_text)
        self._display_operation(task, status_text)
        self.task_table.item(row, 2).setText(f"{task.progress_percent}%")
        output = task.outputs.get("ass") or task.outputs.get("srt") or task.outputs.get("ja_srt")
        output_text = str(output) if output else ""
        self.task_table.item(row, 3).setText(output_text)
        japanese_output = task.outputs.get("ja_srt")
        self.task_table.item(row, 3).setToolTip("\n".join(
            str(path) for path in (output, japanese_output if japanese_output != output else None) if path is not None
        ))
        if task.status == TaskStatus.FAILED:
            self.log_toggle.setChecked(True)
        if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
            self._save_queue_state()
        self._update_retry_button()
        self._update_start_actions()

    def _choose_files(self) -> None:
        names, _ = QFileDialog.getOpenFileNames(self, self.tr("Select videos"), "", self.tr("Video files (*.mp4 *.mkv *.mov *.avi *.wmv *.flv *.webm *.m4v *.ts)"))
        self.add_paths([Path(name) for name in names])

    def _choose_folder(self) -> None:
        name = QFileDialog.getExistingDirectory(self, self.tr("Select video folder"))
        if name:
            self.add_paths([Path(name)])

    def _choose_directory(self, target: QLineEdit) -> None:
        name = QFileDialog.getExistingDirectory(self, self.tr("Select folder"), target.text())
        if name:
            target.setText(name)
            target.setCursorPosition(0)

    def _show_advanced_settings(self) -> None:
        if self._queue_locked:
            return
        snapshot = self.advanced_dialog.snapshot()
        if self.advanced_dialog.exec() != QDialog.DialogCode.Accepted:
            self.advanced_dialog.restore_snapshot(snapshot)

    def _start_device_probe(self, *, memory_only: bool = False) -> None:
        if self._device_probe.state() != QProcess.ProcessState.NotRunning:
            return
        self._memory_probe_only = memory_only
        self._device_probe_state = "running"
        self.device_status_label.setText(self.tr("Device: probing CUDA…"))
        self.device_status_label.setStyleSheet("color: #555;")
        self.refresh_device_button.setText(self.tr("Probing…"))
        probe_script = Path(__file__).with_name("device_probe.py")
        arguments = [str(probe_script)]
        if memory_only:
            arguments.append("--memory-only")
        self._probe_timeout.start(30000 if memory_only else 90000)
        self._device_probe.start(sys.executable, arguments)

    def _device_probe_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._device_probe_finished(-1, QProcess.ExitStatus.CrashExit)
            self.device_status_label.setToolTip(self._device_probe.errorString())

    def _device_probe_finished(self, exit_code: int, _status: QProcess.ExitStatus) -> None:
        self._probe_timeout.stop()
        previous = self._last_device_data
        output = bytes(self._device_probe.readAllStandardOutput())
        detail = bytes(self._device_probe.readAllStandardError()).decode("utf-8", errors="replace").strip()
        data = None
        if exit_code == 0:
            for line in reversed(output.splitlines()):
                try:
                    payload = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(payload, dict) and "torch_cuda" in payload:
                    data = payload
                    break
        if self._device_probe_refresh_pending and not self._start_after_probe:
            self._device_probe_refresh_pending = False
            self._start_device_probe()
            return
        self._device_probe_refresh_pending = False
        self.refresh_device_button.setText(self.tr("Refresh"))
        if data is None:
            self._last_device_data = None
            self._device_probe_state = "failed" if exit_code != 0 else "invalid"
            self.device_status_label.setToolTip(detail)
        else:
            self._device_probe_state = "ready"
            if self._memory_probe_only and previous is not None and not previous.get("memory_only"):
                data = {**previous, **{k: data[k] for k in ("torch_cuda", "gpu_name", "gpu_total_bytes",
                                                            "gpu_free_bytes", "unsupported_sm", "minimum_sm")
                                       if k in data}}
            elif self._memory_probe_only:
                data["memory_only"] = True
            self._last_device_data = data
            self._apply_auto_vram_profile()
        self._refresh_device_status_text()
        self._update_vram_note()
        if self._start_after_probe:
            if not self._memory_probe_only:
                self._start_device_probe(memory_only=True)
                return
            self._start_after_probe = False
            continuing = self._continue_gpu_after_probe
            self._continue_gpu_after_probe = False
            try:
                self._start(check_memory=True, continue_gpu=continuing)
            finally:
                self._update_queue_controls()

    def _apply_auto_vram_profile(self) -> None:
        total = (self._last_device_data or {}).get("gpu_total_bytes")
        if not self._auto_vram_profile or type(total) is not int:
            return
        recommended = next((p for p in VRAM_PROFILES if profile_fits_capacity(p, total)), min(VRAM_PROFILES))
        config = self._config_from_ui()
        if profile_supports_models(recommended, config.asr, config.active_translator):
            self._set_combo_value(self.vram_combo, recommended)

    def _vram_profile_selected(self, _index: int) -> None:
        self._auto_vram_profile = False

    @staticmethod
    def _set_item_availability(combo: QComboBox, index: int, reason: str) -> None:
        item = combo.model().item(index)
        item.setEnabled(not reason)
        item.setToolTip(reason)

    def _update_vram_choices(self, config: GuiConfig) -> None:
        profile = config.vram_profile
        if profile is None:
            return
        needs_high = self.tr("Requires the 12 GiB profile or above.")
        for combo, available in (
            (self.asr_combo, lambda name: profile_supports_models(profile, name, None)),
            (self.translator_combo, lambda name: profile_supports_models(profile, "anime", name)),
            (self.target_language_combo, lambda name: name == "ja" or profile_supports_models(
                profile, "anime", DEFAULT_TRANSLATOR_BY_TARGET[TargetLanguage(name)],
            )),
        ):
            for index in range(combo.count()):
                allowed = available(combo.itemData(index))
                item = combo.model().item(index)
                base_text = item.data(Qt.ItemDataRole.UserRole + 1)
                if base_text is None:
                    base_text = item.text()
                    item.setData(base_text, Qt.ItemDataRole.UserRole + 1)
                text = base_text if allowed else self.tr("{option} · 12 GiB+").format(option=base_text)
                if item.text() != text:
                    item.setText(text)
                self._set_item_availability(combo, index, "" if allowed else needs_high)

        total = (self._last_device_data or {}).get("gpu_total_bytes")
        for index in range(self.vram_combo.count()):
            candidate = self.vram_combo.itemData(index)
            ok = type(total) is not int or profile_fits_capacity(candidate, total)
            self._set_item_availability(
                self.vram_combo, index, "" if ok else self.tr("This profile exceeds the detected GPU capacity."),
            )

    def _vram_compatibility_issue(self, config: GuiConfig) -> str:
        profile = config.vram_profile
        if profile is None:
            return ""
        data = self._last_device_data or {}
        if data.get("unsupported_sm"):
            return self.tr("GPU sm_{actual} is unsupported. This build requires sm_{minimum} or newer.").format(
                actual=data["unsupported_sm"], minimum=data["minimum_sm"],
            )
        if not profile_supports_models(profile, config.asr, config.active_translator):
            return self._vram_model_requirement(config)
        total = data.get("gpu_total_bytes")
        if type(total) is int and not profile_fits_capacity(profile, total):
            if not profile_fits_capacity(min(VRAM_PROFILES), total):
                return self.tr("This GPU has {total:.1f} GiB. The lowest profile needs a {minimum} GiB card.").format(
                    total=total / MIB / 1024, minimum=min(VRAM_PROFILES),
                )
            return self.tr("This GPU has {total:.1f} GiB. Select a supported lower profile.").format(total=total / MIB / 1024)
        return ""

    def _vram_issue(self, config: GuiConfig, *, check_free: bool) -> str:
        issue = self._vram_compatibility_issue(config)
        profile = config.vram_profile
        if issue or profile is None:
            return issue
        data = self._last_device_data or {}
        total = data.get("gpu_total_bytes")
        free = data.get("gpu_free_bytes")
        if type(total) is int and type(free) is int and 0 <= free <= total and data.get("torch_cuda"):
            required = minimum_free_mib(profile, config.asr, config.active_translator)
            if free < required * MIB:
                if profile == min(VRAM_PROFILES):
                    return self.tr("Only {free} MiB free. Close GPU apps to free at least {required} MiB.").format(
                        free=free // MIB, required=required,
                    )
                return self.tr("Only {free:.1f} GiB is free. This profile needs {required:.2f} GiB. Close GPU apps or choose a lower profile.").format(
                    free=free / MIB / 1024, required=required / 1024,
                )
        elif check_free:
            return self.tr("Could not verify CUDA memory. Refresh the device status before starting.")
        return ""

    def _vram_model_requirement(self, config: GuiConfig) -> str:
        if config.japanese_only:
            return self.tr("Qwen ASR needs 12 GiB or above. Select Anime or raise the profile.")
        if config.target_language == TargetLanguage.ENGLISH:
            return self.tr("English subtitles need 12 GiB or above. Select Chinese or Japanese, or raise the profile.")
        return self.tr("This profile needs Anime and GalTransl 7B. Change models or raise the profile.")

    def _update_vram_note(self) -> None:
        config = self._config_from_ui()
        self._update_vram_choices(config)
        compatibility_issue = self._vram_compatibility_issue(config)
        issue = self._vram_issue(config, check_free=False)
        data = self._last_device_data or {}
        total, free = data.get("gpu_total_bytes"), data.get("gpu_free_bytes")
        colour = "#c0392b" if compatibility_issue else "#a56500" if issue else "#666"
        self.vram_note.setStyleSheet(f"color: {colour};")
        note = (
            self.tr("{free:.1f} of {total:.1f} GiB free").format(free=free / MIB / 1024, total=total / MIB / 1024)
            if type(total) is int and type(free) is int
            else self.tr("Checked before starting")
        )
        if config.vram_profile == 4 and not config.japanese_only:
            note += " · " + self.tr("CPU + GPU translation (slower)")
        self.vram_note.setText(issue or note)
        self._update_start_actions(compatibility_issue)

    def _update_start_actions(self, compatibility_issue: str | None = None) -> None:
        if compatibility_issue is None:
            compatibility_issue = self._vram_compatibility_issue(self._config_from_ui())
        idle = not self._queue_locked
        enabled = idle and not compatibility_issue
        self.start_button.setEnabled(enabled)
        self.start_button.setToolTip(compatibility_issue or self.guidance_label.text())
        has_interrupted = any(task.gpu_interrupted and task.status in (TaskStatus.WAITING, TaskStatus.FAILED)
                              for task in self.tasks)
        self.continue_button.setVisible(idle and has_interrupted)
        self.continue_button.setEnabled(enabled)
        self.continue_button.setToolTip(compatibility_issue or self.tr("Reuse verified stages with the current settings."))

    def _refresh_device_status_text(self) -> None:
        if self._device_probe_state == "running":
            self.device_status_label.setText(self.tr("Device: probing CUDA…"))
        elif self._device_probe_state == "disabled":
            self.device_status_label.setText(self.tr("Device: automatic startup probe disabled"))
            self.device_status_label.setStyleSheet("color: #555;")
        elif self._device_probe_state == "failed":
            self.device_status_label.setText(self.tr("Device: probe failed"))
        elif self._device_probe_state == "invalid":
            self.device_status_label.setText(self.tr("Device: could not parse probe result"))
        elif self._last_device_data is not None:
            text, colour = format_device_status(self._last_device_data)
            self.device_status_label.setText(text)
            self.device_status_label.setStyleSheet(f"color: {colour};")
            self.device_status_label.setToolTip(format_device_tooltip(self._last_device_data))

    def _update_retry_button(self) -> None:
        has_retryable = any(
            task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED)
            for task in self.tasks
        )
        self.retry_button.setEnabled(not self._queue_locked and has_retryable)

    def _retry_failed(self) -> int:
        if self._queue_locked:
            return 0
        retryable = (TaskStatus.FAILED, TaskStatus.CANCELLED)
        selected_rows = sorted({index.row() for index in self.task_table.selectedIndexes()})
        selected_targets = [
            self.tasks[row]
            for row in selected_rows
            if 0 <= row < len(self.tasks) and self.tasks[row].status in retryable
        ]
        targets = selected_targets or [task for task in self.tasks if task.status in retryable]
        if not targets:
            return 0
        for task in targets:
            task.reset_for_retry()
            self._update_task_row(task)
        if self.tasks:
            self.overall_progress.setValue(queue_percent(self.tasks))
        self._save_queue_state()
        self._update_retry_button()
        return len(targets)

    def _open_task_report(self, row: int) -> bool:
        if not (0 <= row < len(self.tasks)):
            return False
        task = self.tasks[row]
        review_path, terms_path = task_report_paths(task)
        if review_path is None and terms_path is None:
            return False
        dialog = TaskReportDialog(task.video.name, review_path, terms_path, self)
        dialog.exec()
        return True

    def _task_row_double_clicked(self, row: int, _column: int) -> None:
        self._open_task_report(row)

    def _task_diagnostics(self, task: GuiTask) -> str:
        # Never include command lines, paths, subtitle content, raw errors or log excerpts.
        device = self._last_device_data or {}
        info = {
            "version": APP_VERSION, "build": APP_BUILD, **task.diagnostics,
            "gpu": device.get("gpu_name"),
            "status": task.status.value, "progress": task.progress_percent,
            "step": task.detail_key or task.stage, "elapsed_s": task.operation_seconds,
            "idle_warning": task.warning_level, "review_count": task.review_count,
            "error": task.error_key or None, "code": task.error_code or task.error_args.get("code"),
        }
        for key in ("gpu_total_bytes", "gpu_free_bytes"):
            if isinstance(value := device.get(key), int):
                info[key.replace("_bytes", "_mib")] = value // MIB
        return json.dumps(info, ensure_ascii=False, indent=2)

    def _show_task_context_menu(self, pos: QPoint) -> None:
        item = self.task_table.itemAt(pos)
        if item is None:
            return
        row = item.row()
        if not (0 <= row < len(self.tasks)):
            return
        task = self.tasks[row]
        review_path, terms_path = (None, None) if task.status == TaskStatus.RUNNING else task_report_paths(task)
        output = task.outputs.get("ass") or task.outputs.get("srt") or task.outputs.get("ja_srt")

        menu = QMenu(self)
        report_action = menu.addAction(self.tr("View review / terms report…"))
        report_action.setEnabled(review_path is not None or terms_path is not None)
        report_action.triggered.connect(lambda _checked=False, r=row: self._open_task_report(r))

        open_output_action = menu.addAction(self.tr("Open task output folder"))
        open_output_action.setEnabled(output is not None)
        open_output_action.triggered.connect(
            lambda _checked=False, folder=(output.parent if output is not None else None): (
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))) if folder is not None else None
            )
        )

        log_action = menu.addAction(self.tr("Open task log"))
        log_action.setEnabled(task.log_path is not None)
        log_action.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(task.log_path)))
        )
        diagnostics_action = menu.addAction(self.tr("Copy diagnostics"))
        diagnostics_action.triggered.connect(lambda: QApplication.clipboard().setText(self._task_diagnostics(task)))

        menu.addSeparator()
        retry_action = menu.addAction(self.tr("Retry task"))
        retry_action.setEnabled(
            not self._queue_locked and task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED)
        )
        retry_action.triggered.connect(lambda _checked=False, r=row: self._retry_single_row(r))

        if task.status == TaskStatus.COMPLETED:
            reprocess_action = menu.addAction(self.tr("Reprocess with current settings"))
            reprocess_action.setEnabled(not self._queue_locked)
            reprocess_action.triggered.connect(lambda _checked=False, r=row: self._retry_single_row(r, completed=True))

        remove_action = menu.addAction(self.tr("Remove from list"))
        remove_action.setEnabled(not self._queue_locked)
        remove_action.triggered.connect(lambda _checked=False, r=row: self._remove_single_row(r))

        menu.exec(self.task_table.viewport().mapToGlobal(pos))

    def _retry_single_row(self, row: int, *, completed: bool = False) -> None:
        if self._queue_locked or not (0 <= row < len(self.tasks)):
            return
        task = self.tasks[row]
        eligible = (TaskStatus.COMPLETED,) if completed else (TaskStatus.FAILED, TaskStatus.CANCELLED)
        if task.status not in eligible:
            return
        task.reset_for_retry()
        self._update_task_row(task)
        if self.tasks:
            self.overall_progress.setValue(queue_percent(self.tasks))
        self._save_queue_state()
        self._update_retry_button()
        if completed:
            self.current_label.setText(self.tr("Task queued. Start to apply the current settings."))

    def _remove_single_row(self, row: int) -> None:
        if self._queue_locked or not (0 <= row < len(self.tasks)):
            return
        task = self.tasks.pop(row)
        self.task_table.removeRow(row)
        self._rows_by_id.pop(task.task_id, None)
        self._rebuild_row_map()
        self._save_queue_state()
        self._update_retry_button()
        self._update_start_actions()

    def _remove_selected(self) -> None:
        if self._queue_locked:
            return
        rows = sorted({index.row() for index in self.task_table.selectedIndexes()}, reverse=True)
        for row in rows:
            task = self.tasks.pop(row)
            self.task_table.removeRow(row)
            self._rows_by_id.pop(task.task_id, None)
        self._rebuild_row_map()
        self._save_queue_state()
        self._update_retry_button()
        self._update_start_actions()

    def _clear_tasks(self) -> None:
        if self._queue_locked:
            return
        self.tasks.clear()
        self._rows_by_id.clear()
        self.task_table.setRowCount(0)
        self.overall_progress.setValue(0)
        self._save_queue_state()
        self._update_retry_button()
        self._update_start_actions()

    def _rebuild_row_map(self) -> None:
        self._rows_by_id = {task.task_id: row for row, task in enumerate(self.tasks)}

    def _config_from_ui(self) -> GuiConfig:
        return GuiConfig(
            output_dir=Path(self.output_edit.text()).expanduser(),
            work_dir=Path(self.work_edit.text()).expanduser(),
            recursive=self.recursive_check.isChecked(),
            asr=AsrPreset(self.asr_combo.currentData()),
            translator=TranslatorPreset(self.translator_combo.currentData()),
            target_language=self._active_target,
            bilingual=self.bilingual_check.isChecked(),
            output_japanese=self.japanese_check.isChecked(),
            japanese_only=self.target_language_combo.currentData() == "ja",
            quality_report=self.quality_check.isChecked(),
            resume=self.resume_check.isChecked(),
            staged_queue=self.queue_mode_combo.currentData() == "staged",
            extraction_workers=int(self.extraction_combo.currentData()),
            copy_to_video_dir=self.copy_check.isChecked(),
            cleanup_policy=CleanupPolicy(self.cleanup_combo.currentData()),
            vram_profile=int(self.vram_combo.currentData()),
            context_size=self.context_spin.value(),
            translate_batch_size=self.batch_spin.value(),
            display_wrap_max_chars=self.wrap_spin.value() if self.advanced_dialog.wrap_check.isChecked() else 0,
            bilingual_font=self.font_combo.currentFont().family(),
            bilingual_ja_font=self.ja_font_combo.currentFont().family(),
            bilingual_zh_font_size=self.zh_size_spin.value(),
            bilingual_ja_font_size=self.ja_size_spin.value(),
            bilingual_zh_colour=self.zh_colour_edit.text().strip(),
            bilingual_ja_colour=self.ja_colour_edit.text().strip(),
            bilingual_male_colour=self.male_colour_edit.text().strip(),
            bilingual_female_colour=self.female_colour_edit.text().strip(),
            colour_by_speaker=self.speaker_check.isChecked(),
            opencc_config=str(self.opencc_combo.currentData() or DEFAULT_OPENCC_CONFIG),
            glossary_path=(
                Path(self.glossary_edit.text().strip()).expanduser().resolve()
                if self.glossary_edit.text().strip()
                else None
            ),
        )

    def _continue_after_gpu_pause(self) -> None:
        if any(task.gpu_interrupted for task in self.tasks):
            self._start(continue_gpu=True)

    def _start(self, *, check_memory: bool = False, continue_gpu: bool = False) -> None:
        if self._queue_locked:
            return
        waiting = [task for task in self.tasks if task.status == TaskStatus.WAITING or (
            continue_gpu and task.status == TaskStatus.FAILED and task.gpu_interrupted
        )]
        if not waiting:
            QMessageBox.information(self, self.tr("No tasks"), self.tr("Add a video task first."))
            return
        for task in waiting:
            self._update_task_row(task)
        if not any(task.source_available for task in waiting):
            QMessageBox.information(self, self.tr("No tasks"), self.tr("Source video unavailable"))
            return
        if not self.output_edit.text().strip() or not self.work_edit.text().strip():
            QMessageBox.warning(self, self.tr("Invalid settings"),
                                self.tr("Select an output directory and a work directory."))
            return
        config = self._config_from_ui()
        if continue_gpu:
            config = replace(config, resume=True)
        compatibility_issue = self._vram_compatibility_issue(config)
        if compatibility_issue:
            QMessageBox.warning(self, self.tr("GPU memory profile"), compatibility_issue)
            return
        errors = config.validate()
        if errors:
            messages = {
                "asr_batch_positive": self.tr("ASR batch size must be greater than 0."),
                "vram_profile_models": self._vram_model_requirement(config),
                "context_nonnegative": self.tr("Translation context cannot be negative."),
                "translate_batch_nonnegative": self.tr("Translation batch size cannot be negative."),
                "wrap_nonnegative": self.tr("Maximum characters per line cannot be negative."),
                "subtitle_size_positive": self.tr("Subtitle font sizes must be greater than 0."),
                "subtitle_font_required": self.tr("Subtitle font cannot be empty."),
                "translator_target_incompatible": self.tr("The selected translation model does not support this subtitle language."),
                "opencc_config_invalid": self.tr("The selected Traditional Chinese OpenCC profile is not supported."),
                "glossary_missing": self.tr("The selected glossary file could not be found."),
            }
            colour_names = {
                "zh": self.tr("Chinese colour"), "ja": self.tr("Japanese colour"),
                "male": self.tr("Male speaker colour"), "female": self.tr("Female speaker colour"),
            }
            rendered = []
            for issue in errors:
                if issue.code == "ass_colour_format":
                    rendered.append(self.tr("{field} must use ASS &HAABBGGRR format.").format(field=colour_names[str(issue.params["field"])]))
                else:
                    rendered.append(messages.get(issue.code, issue.code))
            QMessageBox.warning(self, self.tr("Invalid settings"), "\n".join(rendered))
            return
        missing = missing_model_files(config)
        if missing:
            preview = "\n".join(str(path) for path in missing[:8])
            QMessageBox.warning(self, self.tr("Models incomplete"), self.tr("The selected models are missing files:\n{files}").format(files=preview))
            return
        # Revalidate before reset_for_retry() clears the interrupted tasks' errors.
        try:
            config.validate_queue_paths(self.tasks)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, self.tr("Invalid settings"), str(exc))
            return
        if not check_memory:
            self._start_after_probe = True
            self._continue_gpu_after_probe = continue_gpu
            self._update_queue_controls()
            self._start_device_probe(memory_only=True)
            return
        issue = self._vram_issue(config, check_free=True)
        if issue:
            QMessageBox.warning(self, self.tr("GPU memory profile"), issue)
            return
        for task in waiting:
            if task.status == TaskStatus.FAILED and task.source_available:
                task.reset_for_retry()
                self._update_task_row(task)
        self._save_settings()
        try:
            self.controller.start(self.tasks, config)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, self.tr("Invalid settings"), str(exc))
        else:
            if self.controller.is_running:
                for task in waiting:
                    if task.source_available:
                        task.gpu_interrupted = False
                self._save_queue_state()

    def _open_output(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.output_edit.text()).expanduser().resolve())))

    def _open_work(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.work_edit.text()).expanduser().resolve())))

    def _open_config_folder(self) -> None:
        config_folder = Path(self.settings.fileName()).expanduser().resolve().parent
        config_folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(config_folder)))

    def _open_model_manager(self) -> None:
        if self._queue_locked:
            return
        config = self._config_from_ui()
        keys = required_model_keys(
            config.asr.value,
            config.active_translator,
            colour_by_speaker=config.uses_speaker_colours,
        )
        dialog = ModelDownloadDialog(
            self,
            current_model_keys=keys,
            settings=self.settings,
        )
        whisperseg = MODEL_SPEC_BY_KEY["whisperseg"].required_paths(PROJECT_ROOT)[0]
        whisperseg_installed = whisperseg.is_file()

        def refresh_probe() -> None:
            if self._device_probe.state() == QProcess.ProcessState.NotRunning:
                self._start_device_probe()
            else:
                self._device_probe_refresh_pending = True

        def refresh_models() -> None:
            nonlocal whisperseg_installed
            self._update_model_status()
            installed = whisperseg.is_file()
            removed = whisperseg_installed and not installed
            whisperseg_installed = installed
            if removed and self._device_probe_state != "disabled":
                refresh_probe()

        dialog.models_changed.connect(refresh_models)
        if self.probe_on_startup_action.isChecked():
            dialog.controller.finished.connect(lambda success, _cancelled: refresh_probe() if success else None)
        dialog.exec()
        self._update_model_status()

    def _open_user_guide(self) -> None:
        filename = "README.md" if self.language_manager.current_code.startswith("zh") else "README-EN.md"
        candidates = (PROJECT_ROOT / filename, PROJECT_ROOT / "app" / filename)
        guide = next((path for path in candidates if path.is_file()), None)
        if guide is None:
            QMessageBox.warning(
                self,
                self.tr("User guide unavailable"),
                self.tr("The local user guide could not be found."),
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(guide.resolve())))

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            self.tr("About jp2zh Subtitle Tool"),
            self.tr(
                "<b>jp2zh Subtitle Tool</b><br><br>"
                "Version: {version}<br>"
                "Build: {build}<br><br>"
                "Generate Chinese or experimental English subtitles from Japanese videos with local models.<br><br>"
                '<a href="https://github.com/chubbyk-uu/jp2zh-video-subs">Project on GitHub</a>'
            ).format(version=APP_VERSION, build=APP_BUILD),
        )

    def _restore_all_defaults(self) -> None:
        if self._queue_locked:
            return
        answer = QMessageBox.question(
            self,
            self.tr("Restore all defaults"),
            self.tr("Reset all GUI settings, including window layout, paths, models, appearance, and language?"),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.settings.clear()
        self.language_manager.set_language("system")
        self._restore_settings()
        self.retranslate_ui()
        self._update_model_status()
        self.showNormal()
        self.resize(self.DEFAULT_WINDOW_WIDTH, self.DEFAULT_WINDOW_HEIGHT)
        self.centralWidget().layout().activate()
        available_height = self.log_splitter.height() - self.log_splitter.handleWidth()
        self.log_splitter.setSizes([
            max(0, available_height - self.DEFAULT_LOG_HEIGHT),
            self.DEFAULT_LOG_HEIGHT,
        ])
        if sys.platform == "win32":
            self._centre_on_primary_screen()

    def _update_model_status(self) -> None:
        config = self._config_from_ui()
        self._update_vram_note()
        unavailable = unavailable_model_states(config)
        missing = missing_model_files(config)
        if unavailable:
            if ModelInstallState.PARTIAL in unavailable.values():
                message = self.tr("{count} models missing or incomplete")
            else:
                message = self.tr("{count} models missing")
            self.model_status_label.setText(message.format(count=len(unavailable)))
            self.model_status_label.setStyleSheet("color: #c0392b;")
            details = [
                MODEL_SPEC_BY_KEY[key].name
                for key in unavailable
            ]
            details.extend(str(path) for path in missing)
            self.model_status_label.setToolTip("\n".join(details))
        else:
            self.model_status_label.setText(
                self.tr("ASR models ready · No translation needed")
                if config.japanese_only else self.tr("Selected model files are complete")
            )
            self.model_status_label.setStyleSheet("color: #18864b;")
            self.model_status_label.setToolTip("")

    def _append_log(self, text: str) -> None:
        cursor = self.log_edit.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(text)
        self.log_edit.setTextCursor(cursor)
        self.log_edit.ensureCursorVisible()

    def _cancel_queue(self) -> None:
        if self._start_after_probe:
            # A startup probe can also be serving a normal device refresh.
            self._start_after_probe = False
            self._continue_gpu_after_probe = False
            self._update_queue_controls()
        else:
            self.controller.cancel()

    def _update_queue_controls(self) -> None:
        locked = self._queue_locked
        self.cancel_button.setEnabled(locked)
        self.setAcceptDrops(not locked)
        for widget in (
            self.add_files_button, self.add_folder_button, self.remove_button, self.clear_button,
            self.settings_group, self.common_group,
        ):
            widget.setEnabled(not locked)
        self._update_retry_button()
        self.reset_settings_action.setEnabled(not locked)
        self._update_start_actions()

    def _restore_settings(self) -> None:
        defaults = GuiConfig()
        previous_version = self.settings.value("ui_settings_version", 0, int)
        migrate_common_defaults = previous_version < self.UI_SETTINGS_VERSION
        output_dir = self.settings.value("output_dir", str(defaults.output_dir), str)
        work_dir = self.settings.value("work_dir", str(defaults.work_dir), str)
        if portable_config_path() is not None:
            current_root = defaults.output_dir.parent
            previous_root = self.settings.value("portable_root", "", str)
            if previous_root:
                output_dir = str(rebase_portable_path(output_dir, previous_root, current_root))
                work_dir = str(rebase_portable_path(work_dir, previous_root, current_root))
            else:
                output_path = Path(output_dir)
                work_path = Path(work_dir)
                if (
                    output_path.parent == work_path.parent
                    and output_path.name == "outputs"
                    and work_path.name == "work"
                ):
                    output_dir = str(defaults.output_dir)
                    work_dir = str(defaults.work_dir)
        self.output_edit.setText(output_dir)
        self.work_edit.setText(work_dir)
        self._set_combo_value(self.asr_combo, self.settings.value("asr", defaults.asr.value, str))
        self._last_chinese_font = self.settings.value("last_chinese_font", defaults.bilingual_font, str)
        self._last_english_font = self.settings.value("last_english_font", "Arial", str)
        self._last_chinese_batch_size = self.settings.value(
            "last_chinese_batch", defaults.translate_batch_size, int
        )
        self._last_chinese_wrap = self.settings.value(
            "last_chinese_wrap", defaults.display_wrap_max_chars, int
        )
        self._last_english_batch_size = self.settings.value(
            "last_english_batch", DEFAULT_BATCH_SIZE_BY_TRANSLATOR["sugoi"], int
        )
        self._last_english_wrap = self.settings.value(
            "last_english_wrap", DEFAULT_WRAP_CHARS_BY_TARGET[TargetLanguage.ENGLISH], int
        )
        try:
            restored_target = TargetLanguage(
                self.settings.value("target_language", defaults.target_language.value, str)
            )
        except ValueError:
            restored_target = defaults.target_language
        try:
            restored_translator = TranslatorPreset(
                self.settings.value("translator", defaults.translator.value, str)
            )
        except ValueError:
            restored_translator = defaults.translator
        previous = restored_translator if restored_target != TargetLanguage.ENGLISH else defaults.translator
        try:
            self._last_chinese_translator = TranslatorPreset(
                self.settings.value("last_chinese_translator", previous.value, str)
            )
        except ValueError:
            self._last_chinese_translator = previous
        self._target_change_guard = True
        try:
            self._set_combo_value(self.target_language_combo, restored_target.value)
            self._active_target = restored_target
            self._populate_translator_combo(restored_target, restored_translator)
        finally:
            self._target_change_guard = False
        self.advanced_dialog.set_target_language(restored_target)
        self._set_combo_value(self.cleanup_combo, self.settings.value("cleanup", defaults.cleanup_policy.value, str))
        self.recursive_check.setChecked(defaults.recursive if migrate_common_defaults else self.settings.value("recursive", defaults.recursive, bool))
        self.bilingual_check.setChecked(defaults.bilingual if migrate_common_defaults else self.settings.value("bilingual", defaults.bilingual, bool))
        self.japanese_check.setChecked(self.settings.value("output_japanese", defaults.output_japanese, bool))
        if self.settings.value("japanese_only", False, bool):
            self._set_combo_value(self.target_language_combo, "ja")
        self.quality_check.setChecked(self.settings.value("quality", defaults.quality_report, bool))
        self.resume_check.setChecked(defaults.resume if migrate_common_defaults else self.settings.value("resume", defaults.resume, bool))
        self.copy_check.setChecked(defaults.copy_to_video_dir if migrate_common_defaults else self.settings.value("copy", defaults.copy_to_video_dir, bool))
        self.speaker_check.setChecked(self.settings.value("speaker", defaults.colour_by_speaker, bool))
        self.log_toggle.setChecked(self.settings.value("show_log", True, bool))
        self.probe_on_startup_action.setChecked(
            self.settings.value("probe_device_on_startup", True, bool)
        )
        self.open_output_on_finish_action.setChecked(
            self.settings.value("open_output_on_finish", False, bool)
        )
        self.queue_mode_combo.setCurrentIndex(int(self.settings.value("staged_queue", False, bool)))
        workers = self.settings.value("extraction_workers", defaults.extraction_workers, int)
        self.extraction_combo.setCurrentIndex(1 if workers == 2 else 0)
        profile = self.settings.value("vram_profile", 0, int)
        self._auto_vram_profile = profile not in VRAM_PROFILES
        self._set_combo_value(self.vram_combo, profile if not self._auto_vram_profile else DEFAULT_VRAM_PROFILE)
        self._apply_auto_vram_profile()
        self.context_spin.setValue(self.settings.value("context", defaults.context_size, int))
        self.batch_spin.setValue(self.settings.value("batch", defaults.translate_batch_size, int))
        opencc_value = self.settings.value("opencc_config", defaults.opencc_config, str)
        self._set_combo_value(
            self.opencc_combo,
            opencc_value if opencc_value in OPENCC_CONFIGS else defaults.opencc_config,
        )
        glossary_value = self.settings.value("glossary_path", "", str)
        if glossary_value and portable_config_path() is not None:
            previous_root = self.settings.value("portable_root", "", str)
            if previous_root:
                glossary_value = str(rebase_portable_path(glossary_value, previous_root, defaults.output_dir.parent))
        self.glossary_edit.setText(glossary_value)
        self.glossary_edit.setCursorPosition(0)
        wrap_value = self.settings.value("wrap", defaults.display_wrap_max_chars, int)
        self.advanced_dialog.wrap_check.setChecked(wrap_value > 0)
        self.wrap_spin.setValue(wrap_value or defaults.display_wrap_max_chars)
        self.font_combo.setCurrentFont(QFont(self.settings.value("font", defaults.bilingual_font, str)))
        self.ja_font_combo.setCurrentFont(QFont(self.settings.value("ja_font", defaults.bilingual_ja_font, str)))
        self.zh_size_spin.setValue(self.settings.value("zh_size", defaults.bilingual_zh_font_size, int))
        self.ja_size_spin.setValue(self.settings.value("ja_size", defaults.bilingual_ja_font_size, int))
        for key, edit in (
            ("zh", self.zh_colour_edit), ("ja", self.ja_colour_edit),
            ("male", self.male_colour_edit), ("female", self.female_colour_edit),
        ):
            default = getattr(defaults, f"bilingual_{key}_colour")
            value = self.settings.value(f"{key}_colour", default, str)
            edit.setText(value if re.fullmatch(r"&H[0-9A-Fa-f]{8}", value or "") else default)
            self.advanced_dialog._refresh_colour_button(edit, self.colour_buttons[key])
        for edit in (self.output_edit, self.work_edit):
            edit.setCursorPosition(0)
            edit.setToolTip(edit.text())
        geometry = self.settings.value("geometry")
        if geometry is not None and self.settings.value("ui_settings_version", 0, int) == self.UI_SETTINGS_VERSION:
            self.restoreGeometry(geometry)
        elif sys.platform == "win32":
            self._centre_on_primary_screen()
        self.log_edit.setVisible(self.settings.value("show_log", True, bool))
        self._restore_queue_state(defaults)

    def _save_queue_state(self) -> None:
        payload = serialize_pending_queue(self.tasks)
        self.settings.setValue("pending_queue", json.dumps(payload, ensure_ascii=False))

    def _restore_queue_state(self, defaults: GuiConfig) -> None:
        raw_text = self.settings.value("pending_queue", "", str)
        if not raw_text:
            return
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return
        rebase_from: str | None = None
        rebase_to: Path | None = None
        if portable_config_path() is not None:
            previous_root = self.settings.value("portable_root", "", str)
            if previous_root:
                rebase_from = previous_root
                rebase_to = defaults.output_dir.parent
        restored = deserialize_pending_queue(parsed, rebase_from=rebase_from, rebase_to=rebase_to)
        self.tasks.extend(restored)
        for task in restored:
            self._append_task_row(task)
            if task.status != TaskStatus.WAITING:
                self._update_task_row(task)
        self._update_start_actions()

    def _centre_on_primary_screen(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        self.move(
            available.x() + max(0, (available.width() - self.width()) // 2),
            available.y() + max(0, (available.height() - self.height()) // 2),
        )

    def _save_settings(self) -> None:
        config = self._config_from_ui()
        if config.target_language != TargetLanguage.ENGLISH:
            self._last_chinese_font = config.bilingual_font
            self._last_chinese_batch_size = config.translate_batch_size
            self._last_chinese_wrap = config.display_wrap_max_chars
        else:
            self._last_english_font = config.bilingual_font
            self._last_english_batch_size = config.translate_batch_size
            self._last_english_wrap = config.display_wrap_max_chars
        values = {
            "output_dir": str(config.output_dir), "work_dir": str(config.work_dir),
            "asr": config.asr.value, "translator": config.translator.value,
            "target_language": config.target_language.value,
            "last_chinese_translator": self._last_chinese_translator.value,
            "last_chinese_font": self._last_chinese_font,
            "last_english_font": self._last_english_font,
            "last_chinese_batch": self._last_chinese_batch_size,
            "last_chinese_wrap": self._last_chinese_wrap,
            "last_english_batch": self._last_english_batch_size,
            "last_english_wrap": self._last_english_wrap,
            "cleanup": config.cleanup_policy.value, "recursive": config.recursive,
            "bilingual": config.bilingual, "quality": config.quality_report,
            "output_japanese": config.output_japanese,
            "japanese_only": config.japanese_only,
            "resume": config.resume, "copy": config.copy_to_video_dir,
            "speaker": config.colour_by_speaker, "context": config.context_size,
            "vram_profile": 0 if self._auto_vram_profile else config.vram_profile,
            "staged_queue": config.staged_queue, "extraction_workers": config.extraction_workers,
            "batch": config.translate_batch_size, "wrap": config.display_wrap_max_chars,
            "opencc_config": config.opencc_config,
            "glossary_path": str(config.glossary_path) if config.glossary_path is not None else "",
            "font": config.bilingual_font, "ja_font": config.bilingual_ja_font,
            "zh_size": config.bilingual_zh_font_size,
            "ja_size": config.bilingual_ja_font_size,
            "zh_colour": config.bilingual_zh_colour, "ja_colour": config.bilingual_ja_colour,
            "male_colour": config.bilingual_male_colour, "female_colour": config.bilingual_female_colour,
            "show_log": self.log_toggle.isChecked(),
            "probe_device_on_startup": self.probe_on_startup_action.isChecked(),
            "open_output_on_finish": self.open_output_on_finish_action.isChecked(),
        }
        for key, value in values.items():
            self.settings.setValue(key, value)
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("ui_settings_version", self.UI_SETTINGS_VERSION)
        if portable_config_path() is not None:
            self.settings.setValue("portable_root", str(GuiConfig().output_dir.parent))
        self._save_queue_state()

    @staticmethod
    def _set_combo_value(combo: QComboBox, value: str | int) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.controller.is_running:
            answer = QMessageBox.question(self, self.tr("Task still running"), self.tr("Cancel the current task and exit?"))
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._close_when_finished = True
            self.controller.cancel()
            event.ignore()
            return
        self._device_probe_refresh_pending = False
        self._start_after_probe = False
        if self._device_probe.state() != QProcess.ProcessState.NotRunning:
            self._device_probe.kill()
            self._device_probe.waitForFinished(1000)
        self._save_settings()
        event.accept()

    def _update_staged_progress(self, stage: str, done: int, total: int) -> None:
        label = {
            "extract": self.tr("Extracting audio"),
            "asr": self.tr("Japanese ASR"),
            "translate": self.tr("Translation"),
            "ass": self.tr("Generating ASS"),
            "quality": self.tr("Quality check"),
            "cleanup": self.tr("Cleaning intermediate files"),
        }.get(stage, stage)
        self._stage_counts[stage] = (done, total)
        if stage in ("ass", "quality", "cleanup"):
            for task in self.tasks:
                if task.stage == stage and task.operation_started is not None and task.task_id in self._rows_by_id:
                    self._display_operation(task, self._task_status_text(task))
                    return
        self.current_label.setStyleSheet("")
        self.current_label.setToolTip("")
        self.current_label.setText(f"{label} {done}/{total}")

    def _queue_finished(self) -> None:
        if self.controller.gpu_memory_failed:
            interrupted = self.controller.interrupted_task_ids
            for task in self.tasks:
                if task.task_id in interrupted or task.status == TaskStatus.WAITING:
                    task.gpu_interrupted = True
        self._save_queue_state()
        self._update_start_actions()
        failed = sum(task.status == TaskStatus.FAILED for task in self.tasks)
        if failed:
            self.current_label.setText(self.tr("Queue finished · {count} failed").format(count=failed))
        elif any(task.status == TaskStatus.CANCELLED for task in self.tasks):
            self.current_label.setText(self.tr("Queue cancelled"))
        else:
            self.current_label.setText(self.tr("Queue finished"))
        if self._close_when_finished:
            self._close_when_finished = False
            self.close()
        elif self.controller.gpu_memory_failed:
            self.current_label.setText(self.tr("Queue paused for GPU memory"))
            QMessageBox.warning(
                self, self.tr("GPU memory profile"),
                self.tr("CUDA memory was insufficient or could not be verified. Free GPU memory, then choose Continue unfinished tasks.")
                if self.vram_combo.currentData() == min(VRAM_PROFILES)
                else self.tr("CUDA memory was insufficient or could not be verified. Free GPU memory or lower the profile, then choose Continue unfinished tasks."),
            )
        elif self.open_output_on_finish_action.isChecked():
            self._open_output()
