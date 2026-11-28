import csv
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass
class ExportTable:
    name: str
    headers: Sequence[str]
    rows: Iterable[Sequence[object]]


def save_results(path: str | Path, datasets: Iterable[ExportTable]) -> Path:
    target = Path(path)
    extension = target.suffix.lower()
    if extension not in {".xlsx", ".csv", ".txt"}:
        raise ValueError("저장 형식은 XLSX, CSV, TXT 중 하나여야 합니다.")

    tables = list(datasets)
    if not tables:
        raise ValueError("저장할 추출 결과가 없습니다.")

    with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as temporary:
        temporary_path = Path(temporary.name)

    try:
        if extension == ".xlsx":
            _save_workbook(temporary_path, tables)
        else:
            _save_text(temporary_path, tables, extension)
        temporary_path.replace(target)
    finally:
        temporary_path.unlink(missing_ok=True)

    return target


def _save_workbook(path: Path, tables: list[ExportTable]) -> None:
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font

    book = Workbook()
    book.remove(book.active)
    header_font = Font(bold=True)
    used_titles = set()
    for table in tables:
        title = re.sub(r'[\[\]:*?/\\\x00-\x1f]', "_", table.name).strip(" '")
        title = title[:31].rstrip("'") or "추출 결과"
        unique_title = title
        count = 2
        while unique_title.casefold() in used_titles:
            suffix = f" ({count})"
            unique_title = title[: 31 - len(suffix)] + suffix
            count += 1
        used_titles.add(unique_title.casefold())

        sheet = book.create_sheet(unique_title)
        sheet.freeze_panes = "A2"
        for row_number, values in enumerate(_table_rows(table), start=1):
            for column_number, value in enumerate(values, start=1):
                cell = sheet.cell(row=row_number, column=column_number)
                if isinstance(value, str):
                    if len(value) > 32767 or ILLEGAL_CHARACTERS_RE.search(value):
                        raise ValueError("엑셀 셀에 넣을 수 없는 텍스트가 있습니다. CSV 또는 TXT로 저장하세요.")
                    cell.value = value
                    cell.data_type = "s"
                else:
                    cell.value = value
                if row_number == 1:
                    cell.font = header_font
    book.save(path)


_SIGNED_NUMBER = re.compile(r"[+-](?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
_SPREADSHEET_PREFIX = re.compile(r"^[\s\x00-\x1f\ufeff]*[=+\-@＝＋－＠]")


def _spreadsheet_text_value(value: object) -> object:
    if isinstance(value, str):
        if value.startswith(("\t", "\r", "\n")) or (
            _SPREADSHEET_PREFIX.match(value) and not _SIGNED_NUMBER.fullmatch(value)
        ):
            return "'" + value
    return value


def _save_text(path: Path, tables: list[ExportTable], extension: str) -> None:
    is_csv = extension == ".csv"
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter="," if is_csv else "\t")
        for index, table in enumerate(tables):
            if len(tables) > 1:
                if index:
                    writer.writerow([])
                writer.writerow([_spreadsheet_text_value(table.name)])
            for row in _table_rows(table):
                writer.writerow(map(_spreadsheet_text_value, row))


def _table_rows(table: ExportTable) -> Iterable[Sequence[object]]:
    if table.headers:
        yield table.headers
    yield from table.rows
