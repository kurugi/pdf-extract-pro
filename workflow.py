from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from pdf_backend import ExtractionResult, extract_pdf
from result_export import ExportTable, save_results


@dataclass
class PdfFile:
    path: Path
    page_count: int


@dataclass
class FileOutcome:
    file: PdfFile
    result: ExtractionResult | None = None
    error: str = ""

    @property
    def status(self):
        if self.error:
            return "오류"
        if self.result.rows:
            return "완료"
        return "결과 없음"


class ExtractionJob(QThread):
    file_started = Signal(int, str)
    file_finished = Signal(object)

    def __init__(self, files, options, parent=None):
        super().__init__(parent)
        self.files = files
        self.options = options
        self.outcomes = []

    def run(self):
        for index, file in enumerate(self.files, start=1):
            self.file_started.emit(index, str(file.path))
            try:
                result = extract_pdf(file.path, **self.options)
                outcome = FileOutcome(file, result)
            except Exception as error:
                outcome = FileOutcome(file, error=str(error) or type(error).__name__)
            self.outcomes.append(outcome)
            self.file_finished.emit(outcome)


class SaveJob(QThread):
    def __init__(self, path, table, parent=None):
        super().__init__(parent)
        self.path = path
        self.table = table
        self.error = ""

    def run(self):
        try:
            save_results(self.path, [self.table])
        except Exception as error:
            self.error = str(error) or type(error).__name__


def combine_results(outcomes):
    results = [outcome.result for outcome in outcomes if outcome.result and outcome.result.rows]
    headers = list(dict.fromkeys(header for result in results for header in result.columns))
    column_indexes = {header: index for index, header in enumerate(headers)}
    rows = []
    for result in results:
        target_indexes = [column_indexes[header] for header in result.columns]
        for source_row in result.rows:
            row = [""] * len(headers)
            for index, value in zip(target_indexes, source_row):
                row[index] = value
            rows.append(row)
    return ExportTable("추출 결과", headers, rows)
