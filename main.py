import json
import os
import sys
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QEvent, QObject, QSettings, Qt, QUrl
from PySide6.QtGui import QBrush, QColor, QDesktopServices
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pdf_backend import inspect_pdf
from workflow import ExtractionJob, PdfFile, SaveJob, combine_results


MODES = ("table", "text", "fields", "ocr")
FORMATS = ("xlsx", "csv", "txt")
PREVIEW_LIMIT = 100
DEFAULT_OCR_LANGUAGE = "kor+eng"


def app_ocr_language(setting: str) -> str:
    languages = dict.fromkeys(value.strip() for value in setting.split("+") if value.strip())
    if not languages or all(value.casefold() == "eng" for value in languages):
        return DEFAULT_OCR_LANGUAGE
    return "+".join(languages)


class ResultModel(QAbstractTableModel):
    def __init__(self, headers, rows, parent=None):
        super().__init__(parent)
        self.headers = headers
        self.rows = rows

    def rowCount(self, parent):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent):
        return 0 if parent.isValid() else len(self.headers)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role == Qt.ItemDataRole.DisplayRole:
            return self.rows[index.row()][index.column()]
        return None

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        return super().headerData(section, orientation, role)


class MainWindowController(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.widget("statusText").setTextFormat(Qt.TextFormat.PlainText)
        self.settings = QSettings("PDF Extract Pro", "PDF Extract Pro")
        self.files = {}
        self.outcomes = {}
        self.job = None
        self.batch = False
        self.result = combine_results([])

        self.file_table = window.findChild(QTableWidget, "fileTable")
        self.results_table = window.findChild(QTableWidget, "resultsTable")
        self.file_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.file_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(1, 90)
        self.file_table.setColumnWidth(2, 100)
        self.results_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.file_table.itemSelectionChanged.connect(self.refresh_controls)

        self.modes = [self.widget(f"type{index}") for index in range(len(MODES))]
        self.formats = [self.widget(f"format{index}") for index in range(len(FORMATS))]
        self.page_range = window.findChild(QLineEdit, "pageRange")
        self.field_names = window.findChild(QLineEdit, "fieldNames")
        for button in self.modes + self.formats + [self.widget("specificPages")]:
            button.toggled.connect(self.refresh_options)

        self.nav_group = QButtonGroup(self)
        for index in range(1, 6):
            self.nav_group.addButton(self.widget(f"nav{index}"), index)
        self.nav_group.idClicked.connect(self.open_workspace)
        self.open_workspace(1)

        actions = {
            "nav0": self.show_dashboard,
            "admin0": self.manage_templates,
            "admin1": self.show_history,
            "admin2": self.show_settings,
            "admin3": self.show_about,
            "addFile": self.add_files,
            "addFolder": self.add_folder,
            "removeFile": self.remove_files,
            "resetFiles": self.reset_files,
            "runExtraction": self.run_extraction,
            "saveExcel": self.save,
            "viewAll": self.show_all,
            "minimizeWindow": window.showMinimized,
            "maximizeWindow": self.toggle_maximized,
            "closeWindow": window.close,
        }
        for name, action in actions.items():
            self.widget(name).clicked.connect(action)

        self.title_bar = self.widget("titleBar")
        for name in ("brand", "edition"):
            self.widget(name).setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.title_bar.installEventFilter(self)
        window.installEventFilter(self)
        self.refresh_file_table()
        self.refresh_results()
        self.refresh_options()

    def widget(self, name):
        return self.window.findChild(QWidget, name)

    def eventFilter(self, watched, event):
        if watched is self.window and event.type() == QEvent.Type.Close and self.job is not None:
            event.ignore()
            QMessageBox.information(self.window, "작업 진행 중", "작업이 끝난 뒤 창을 닫을 수 있습니다.")
            return True
        if watched is self.title_bar and event.type() in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonDblClick,
        ):
            if event.button() == Qt.MouseButton.LeftButton:
                if event.type() == QEvent.Type.MouseButtonDblClick:
                    self.toggle_maximized()
                elif not self.window.isMaximized():
                    self.window.windowHandle().startSystemMove()
                return True
        return False

    def toggle_maximized(self):
        if self.window.isMaximized():
            self.window.showNormal()
        else:
            self.window.showMaximized()

    def open_workspace(self, index):
        titles = ("PDF 데이터 추출", "표 데이터 추출", "지정 항목 추출", "OCR 문자 인식", "일괄 처리")
        descriptions = (
            "PDF 문서의 데이터를 추출하여 원하는 형식으로 저장합니다.",
            "PDF에 포함된 표의 열과 행을 추출합니다.",
            "PDF 본문에서 항목 이름에 해당하는 값을 추출합니다.",
            "스캔한 PDF 페이지를 OCR로 읽어 텍스트를 추출합니다.",
            "여러 PDF에 같은 추출 옵션을 적용해 한 번에 처리합니다.",
        )
        self.batch = index == 5
        self.widget("pageTitle").setText(titles[index - 1])
        self.widget("description").setText(descriptions[index - 1])
        if index in (2, 3, 4):
            self.modes[{2: 0, 3: 2, 4: 3}[index]].setChecked(True)
        self.refresh_options()

    def refresh_options(self):
        self.page_range.setVisible(self.widget("specificPages").isChecked())
        self.field_names.setVisible(self.modes[2].isChecked())
        labels = ("엑셀 저장", "CSV 저장", "TXT 저장")
        for button, label in zip(self.formats, labels):
            if button.isChecked():
                self.widget("saveExcel").setText(label)
                break
        self.widget("runExtraction").setText("일괄 추출 실행" if self.batch else "데이터 추출 실행")

    def refresh_controls(self):
        idle = self.job is None
        for name in ("addFile", "addFolder", "admin0", "admin2", "optionsCard"):
            self.widget(name).setEnabled(idle)
        for button in self.nav_group.buttons():
            button.setEnabled(idle)
        self.widget("removeFile").setEnabled(idle and bool(self.file_table.selectedItems()))
        self.widget("resetFiles").setEnabled(idle and bool(self.files))
        self.widget("runExtraction").setEnabled(idle and bool(self.files))
        self.widget("saveExcel").setEnabled(idle and bool(self.result.rows))
        self.widget("viewAll").setEnabled(idle and bool(self.result.rows))

    def set_status(self, message, icon="●"):
        self.widget("statusText").setText(message)
        self.widget("statusIcon").setText(icon)

    def add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self.window, "PDF 파일 추가", self.settings.value("last_folder", ""), "PDF 파일 (*.pdf)"
        )
        if paths:
            self.settings.setValue("last_folder", str(Path(paths[0]).parent))
            self.register_files(Path(path) for path in paths)

    def add_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self.window, "PDF 폴더 추가", self.settings.value("last_folder", "")
        )
        if not folder:
            return
        directory = Path(folder)
        self.settings.setValue("last_folder", folder)
        try:
            paths = sorted(
                (path for path in directory.iterdir() if path.is_file() and path.suffix.lower() == ".pdf"),
                key=lambda path: path.name.casefold(),
            )
        except OSError as error:
            self.show_messages("폴더 읽기 실패", [str(error)])
            return
        if paths:
            self.register_files(paths)
        else:
            self.set_status("선택한 폴더에 PDF 파일이 없습니다.")

    def register_files(self, paths):
        added = duplicates = 0
        errors = []
        for path in paths:
            try:
                location = path.resolve()
                if location in self.files:
                    duplicates += 1
                    continue
                self.files[location] = PdfFile(location, inspect_pdf(location))
                added += 1
            except (OSError, RuntimeError, ValueError) as error:
                errors.append(f"{path.name} · {error}")
        self.refresh_file_table()
        self.set_status(f"파일 추가 {added}건 · 중복 {duplicates}건 · 오류 {len(errors)}건")
        if errors:
            self.show_messages("일부 PDF를 추가할 수 없습니다.", errors)

    def refresh_file_table(self):
        self.file_table.clearSelection()
        self.file_table.setRowCount(len(self.files))
        for row, file in enumerate(self.files.values()):
            name = QTableWidgetItem(file.path.name)
            name.setToolTip(f"<qt>{escape(str(file.path))}</qt>")
            name.setData(Qt.ItemDataRole.UserRole, str(file.path))
            self.file_table.setItem(row, 0, name)
            self.file_table.setItem(row, 1, QTableWidgetItem(str(file.page_count)))
            self.update_file_status(row, self.outcomes.get(file.path))
        self.refresh_stats()
        self.refresh_controls()

    def update_file_status(self, row, outcome):
        item = QTableWidgetItem(outcome.status if outcome else "대기")
        if outcome and outcome.error:
            item.setForeground(QBrush(QColor("#b91c1c")))
            item.setToolTip(f"<qt>{escape(outcome.error)}</qt>")
        elif outcome:
            messages = outcome.result.warnings
            color = "#15803d" if outcome.result.rows else "#92400e"
            item.setForeground(QBrush(QColor(color)))
            if messages:
                item.setToolTip("<qt>" + "<br>".join(map(escape, messages)) + "</qt>")
        self.file_table.setItem(row, 2, item)

    def refresh_stats(self):
        completed = sum(outcome.status == "완료" for outcome in self.outcomes.values())
        self.widget("statValue0").setText(str(len(self.files)))
        self.widget("statValue1").setText(str(sum(file.page_count for file in self.files.values())))
        self.widget("statValue2").setText(str(completed))

    def remove_files(self):
        selected = self.file_table.selectionModel().selectedRows()
        for index in selected:
            path = Path(self.file_table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole))
            self.files.pop(path)
            self.outcomes.pop(path, None)
        self.refresh_file_table()
        self.refresh_results()
        self.set_status(f"선택한 PDF {len(selected)}건을 삭제했습니다.")

    def reset_files(self):
        self.files.clear()
        self.outcomes.clear()
        self.refresh_file_table()
        self.refresh_results()
        self.set_status("PDF 파일을 추가하세요.")

    def run_extraction(self):
        mode = next(mode for mode, button in zip(MODES, self.modes) if button.isChecked())
        page_range = self.page_range.text().strip() if self.widget("specificPages").isChecked() else ""
        if self.widget("specificPages").isChecked() and not page_range:
            self.page_range.setFocus()
            self.set_status("추출할 페이지 범위를 입력하세요.")
            return
        fields = [name.strip() for name in self.field_names.text().split(",") if name.strip()]
        if mode == "fields" and not fields:
            self.field_names.setFocus()
            self.set_status("추출할 항목 이름을 입력하세요.")
            return

        ocr_language = app_ocr_language(self.settings.value("ocr_language", DEFAULT_OCR_LANGUAGE))
        options = {
            "mode": mode,
            "page_range": page_range,
            "fields": fields,
            "ocr_language": ocr_language,
            "tessdata": self.ocr_data_path(),
        }
        self.job = ExtractionJob(list(self.files.values()), options, self)
        self.job.file_started.connect(self.extraction_started)
        self.job.file_finished.connect(self.extraction_progress)
        self.job.finished.connect(self.extraction_done)
        self.outcomes.clear()
        self.refresh_file_table()
        self.refresh_results()
        self.job.start()

    def ocr_data_path(self):
        configured = self.settings.value("tessdata", "")
        if configured:
            return Path(configured)
        if os.environ.get("TESSDATA_PREFIX"):
            return None
        if getattr(sys, "frozen", False):
            adjacent = Path(sys.executable).parent / "tessdata"
            if adjacent.is_dir():
                return adjacent
        bundled = Path(sys.prefix) / "share" / "tessdata"
        if bundled.is_dir():
            return bundled
        return None

    def extraction_started(self, index, path):
        self.set_status(f"추출 중 ({index}/{len(self.files)}) · {Path(path).name}")
        self.file_table.setItem(index - 1, 2, QTableWidgetItem("처리 중"))

    def extraction_progress(self, outcome):
        self.outcomes[outcome.file.path] = outcome
        self.update_file_status(len(self.outcomes) - 1, outcome)
        self.refresh_stats()

    def extraction_done(self):
        job = self.job
        self.job = None
        self.outcomes = {outcome.file.path: outcome for outcome in job.outcomes}
        mode = job.options["mode"]
        job.deleteLater()
        self.refresh_file_table()
        self.refresh_results()
        errors = sum(bool(outcome.error) for outcome in self.outcomes.values())
        notes = []
        for outcome in self.outcomes.values():
            if outcome.error:
                notes.append(f"{outcome.file.path.name} · {outcome.error}")
            elif outcome.result.warnings:
                notes.extend(f"{outcome.file.path.name} · {warning}" for warning in outcome.result.warnings)
        count = len(self.result.rows)
        self.set_status(f"추출 결과 {count}행 · 오류 {errors}건", "✓" if count and not errors else "!")
        history = self.read_list("history")
        history.insert(0, [
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            self.modes[MODES.index(mode)].text(),
            str(len(self.files)), str(count), str(errors),
        ])
        self.write_list("history", history[:100])
        if notes:
            self.show_messages("추출 작업 세부 정보", notes, warning=bool(errors))

    def refresh_results(self):
        self.result = combine_results(self.outcomes.values())
        table = self.results_table
        table.clearContents()
        headers = self.result.headers
        table.setColumnCount(len(headers) if headers else 1)
        table.setHorizontalHeaderLabels(headers or ["추출 결과"])
        table.horizontalHeader().setMinimumSectionSize(85)
        table.setRowCount(min(PREVIEW_LIMIT, len(self.result.rows)))
        for row_idx, row in enumerate(self.result.rows[:PREVIEW_LIMIT]):
            for column_idx, value in enumerate(row):
                item = QTableWidgetItem(value)
                preview = value[:250] + "…" if len(value) > 250 else value
                item.setToolTip(f"<qt>{escape(preview)}</qt>")
                table.setItem(row_idx, column_idx, item)

        if not self.outcomes:
            summary = "추출 결과가 여기에 표시됩니다."
        else:
            errors = sum(bool(outcome.error) for outcome in self.outcomes.values())
            count = len(self.result.rows)
            summary = f"추출 결과 {count}행 · 오류 {errors}건"
            if count > PREVIEW_LIMIT:
                summary += f" · 처음 {PREVIEW_LIMIT}행 표시"
        self.widget("resultSummary").setText(summary)
        self.refresh_controls()

    def save(self):
        if not self.result.rows:
            return
        format_name = next(fmt for fmt, button in zip(FORMATS, self.formats) if button.isChecked())
        extensions = {"xlsx": "Excel 통합 문서", "csv": "CSV 문서", "txt": "텍스트 문서"}
        dialog = QFileDialog(self.window, "추출 결과 저장", self.settings.value("last_export_folder", ""))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setNameFilter(f"{extensions[format_name]} (*.{format_name})")
        dialog.setDefaultSuffix(format_name)
        dialog.selectFile(f"추출_결과.{format_name}")
        if not dialog.exec():
            return
        path = Path(dialog.selectedFiles()[0])
        if path.suffix.lower() != f".{format_name}":
            QMessageBox.warning(self.window, "저장 형식 확인", f"파일 확장자를 .{format_name}로 지정하세요.")
            return
        self.job = SaveJob(path, self.result, self)
        self.job.finished.connect(self.save_done)
        self.refresh_controls()
        self.set_status("추출 결과를 저장하는 중입니다.")
        self.job.start()

    def save_done(self):
        job = self.job
        self.job = None
        job.deleteLater()
        self.refresh_controls()
        if job.error:
            self.set_status("추출 결과 저장에 실패했습니다.", "!")
            self.show_messages("저장 실패", [job.error])
            return
        self.settings.setValue("last_export_folder", str(job.path.parent))
        self.set_status(f"저장 완료 · {job.path.name}", "✓")
        if job.path.suffix.lower() == ".xlsx":
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(job.path.absolute()))):
                self.show_messages(
                    "엑셀 파일 열기 실패",
                    [f"파일은 저장되었습니다. 다음 경로에서 직접 열어 주세요.\n{job.path}"],
                )

    def show_all(self):
        self.show_table("전체 추출 결과", self.result.headers, self.result.rows, show_cell=True)

    def show_history(self):
        self.show_table("작업 이력", ["일시", "추출 유형", "파일", "결과 행", "오류"], self.read_list("history"))

    def show_table(self, title, headers, rows, show_cell=False):
        dialog = QDialog(self.window)
        dialog.setWindowTitle(title)
        dialog.resize(850, 520)
        layout = QVBoxLayout(dialog)
        table = QTableView(dialog)
        table.setModel(ResultModel(headers, rows, table))
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.horizontalHeader().setDefaultSectionSize(150)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().setVisible(False)
        if show_cell:
            details = QPlainTextEdit(dialog)
            details.setReadOnly(True)
            details.setPlaceholderText("선택한 셀의 전체 내용")
            table.selectionModel().currentChanged.connect(
                lambda current, _previous: details.setPlainText(
                    str(current.data()) if current.isValid() else ""
                )
            )
            splitter = QSplitter(Qt.Orientation.Vertical, dialog)
            splitter.addWidget(table)
            splitter.addWidget(details)
            splitter.setStretchFactor(0, 2)
            splitter.setStretchFactor(1, 1)
            layout.addWidget(splitter)
        else:
            layout.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("닫기")
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def show_messages(self, title, messages, warning=True):
        box = QMessageBox(self.window)
        box.setWindowTitle(title)
        box.setIcon(QMessageBox.Icon.Warning if warning else QMessageBox.Icon.Information)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText("\n".join(messages[:4]))
        if len(messages) > 4:
            box.setDetailedText("\n".join(messages))
        box.exec()

    def read_list(self, name):
        try:
            entries = json.loads(self.settings.value(name, "[]"))
        except (TypeError, ValueError):
            return []
        return entries if isinstance(entries, list) else []

    def write_list(self, name, entries):
        self.settings.setValue(name, json.dumps(entries, ensure_ascii=False))

    def show_dashboard(self):
        completed = sum(outcome.status == "완료" for outcome in self.outcomes.values())
        summary = (
            f"등록된 PDF: {len(self.files)}건\n"
            f"전체 페이지: {sum(file.page_count for file in self.files.values())}페이지\n"
            f"추출 완료: {completed}건\n"
            f"추출 결과: {len(self.result.rows)}행"
        )
        QMessageBox.information(self.window, "대시보드", summary)

    def manage_templates(self):
        templates = dict(self.read_list("templates"))
        actions = ["현재 지정 항목 저장"]
        if templates:
            actions.extend(["저장한 양식 적용", "저장한 양식 삭제"])
        action, accepted = QInputDialog.getItem(self.window, "추출 양식 관리", "작업", actions, editable=False)
        if not accepted:
            return
        if action == actions[0]:
            fields = self.field_names.text().strip()
            if not any(field.strip() for field in fields.split(",")):
                QMessageBox.information(self.window, "추출 양식", "지정 항목 추출 화면에 항목 이름을 입력하세요.")
                return
            name, accepted = QInputDialog.getText(self.window, "추출 양식 저장", "양식 이름")
            name = name.strip()
            if not accepted or not name:
                return
            if name in templates:
                choice = QMessageBox.question(self.window, "추출 양식 저장", "같은 이름의 양식을 바꾸시겠습니까?")
                if choice != QMessageBox.StandardButton.Yes:
                    return
            templates[name] = fields
            self.write_list("templates", list(templates.items()))
            self.set_status(f"추출 양식 저장 · {name}", "✓")
        else:
            name, accepted = QInputDialog.getItem(
                self.window, "추출 양식 관리", "양식 이름", list(templates), editable=False
            )
            if not accepted:
                return
            if action == actions[1]:
                self.widget("nav3").click()
                self.field_names.setText(templates[name])
                self.set_status(f"추출 양식 적용 · {name}", "✓")
            else:
                del templates[name]
                self.write_list("templates", list(templates.items()))
                self.set_status(f"추출 양식 삭제 · {name}")

    def show_settings(self):
        dialog = QDialog(self.window)
        dialog.setWindowTitle("환경설정")
        form = QFormLayout(dialog)
        language = QLineEdit(app_ocr_language(self.settings.value("ocr_language", DEFAULT_OCR_LANGUAGE)), dialog)
        language.setToolTip("eng를 단독 입력하면 한국어와 영어를 함께 인식합니다.")
        folder = QLineEdit(self.settings.value("tessdata", ""), dialog)
        folder.setPlaceholderText("비워 두면 기본 OCR 데이터 사용")
        choose = QPushButton("찾아보기", dialog)

        def choose_folder():
            path = QFileDialog.getExistingDirectory(dialog, "tessdata 폴더 선택", folder.text())
            if path:
                folder.setText(path)

        choose.clicked.connect(choose_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(folder, 1)
        folder_row.addWidget(choose)
        form.addRow("OCR 언어 (예: kor+eng)", language)
        form.addRow("OCR 언어 데이터 폴더", folder_row)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("저장")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        dialog.resize(500, 150)
        if dialog.exec():
            self.settings.setValue("ocr_language", app_ocr_language(language.text()))
            self.settings.setValue("tessdata", folder.text().strip().strip('"'))
            self.set_status("환경설정을 저장했습니다.", "✓")

    def show_about(self):
        QMessageBox.information(
            self.window, "프로그램 정보",
            "PDF Extract Pro v1.0\n\nPDF 표, 텍스트, 지정 항목 및 OCR 추출\nXLSX, CSV, TXT 저장",
        )


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("PDF Extract Pro")
    ui_path = Path(__file__).resolve().parent / "ui" / "mainwindow.ui"
    loader = QUiLoader()
    window = loader.load(str(ui_path))
    if not window:
        raise RuntimeError(loader.errorString())
    window.setWindowFlag(Qt.WindowType.FramelessWindowHint)
    controller = MainWindowController(window)
    available = app.primaryScreen().availableGeometry()
    window.resize(min(window.width(), available.width()), min(window.height(), available.height()))
    window.move(available.center() - window.rect().center())
    window.show()
    exit_code = app.exec()
    window.removeEventFilter(controller)
    controller.title_bar.removeEventFilter(controller)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
