import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory, gettempdir

import pymupdf


@dataclass
class ExtractionResult:
    columns: list[str]
    rows: list[list[str]]
    warnings: list[str]


def _open_pdf(path: str | Path) -> pymupdf.Document:
    try:
        document = pymupdf.open(path)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("PDF를 열 수 없습니다. 파일이 있는지, 손상되지 않았는지 확인하세요.") from error

    if not document.is_pdf or document.needs_pass or not document.page_count:
        if not document.is_pdf:
            message = "PDF 형식의 파일을 선택하세요."
        elif document.needs_pass:
            message = "암호로 보호된 PDF입니다. 암호를 해제한 PDF를 선택하세요."
        else:
            message = "PDF에 추출할 페이지가 없습니다."
        document.close()
        raise ValueError(message)
    return document


def inspect_pdf(path: str | Path) -> int:
    with _open_pdf(path) as document:
        return document.page_count


@contextmanager
def _ocr_data_path(tessdata: str | Path | None, languages: str):
    if not tessdata or os.name != "nt" or str(tessdata).isascii():
        yield str(tessdata) if tessdata else None
        return

    # The Tesseract Windows library can fail to open models from non-ASCII paths.
    temporary_root = gettempdir()
    if not temporary_root.isascii():
        raise ValueError("환경설정에서 영문 경로의 OCR 데이터 폴더를 지정하세요.")
    with TemporaryDirectory(prefix="pdf-extract-ocr-", dir=temporary_root) as directory:
        for language in dict.fromkeys(languages.split("+")):
            name = f"{language}.traineddata"
            copyfile(Path(tessdata) / name, Path(directory) / name)
        yield directory


def parse_page_range(value: str | None, page_count: int) -> list[int]:
    """Return unique, one-based page numbers in the user's requested order."""
    if value is None or not value.strip():
        return list(range(1, page_count + 1))

    pages: dict[int, None] = {}
    for part in value.strip().split(","):
        match = re.fullmatch(r"\s*([0-9]+)(?:\s*[-–]\s*([0-9]+))?\s*", part)
        if not match:
            raise ValueError("페이지는 1, 3-5와 같은 형식으로 입력하세요.")
        start = int(match[1])
        end = int(match[2]) if match[2] else start
        if start > end:
            raise ValueError("페이지 범위의 시작 번호는 끝 번호 이하여야 합니다.")
        if start < 1 or end > page_count:
            raise ValueError(f"페이지 범위는 1~{page_count} 사이여야 합니다.")
        for page in range(start, end + 1):
            pages[page] = None
    return list(pages)


def _clean_cell(value: str | None) -> str:
    return "" if value is None else str(value).strip()


def _unique_label(label: str, used: set[str]) -> str:
    candidate = label
    suffix = 2
    while candidate in used:
        candidate = f"{label} ({suffix})"
        suffix += 1
    used.add(candidate)
    return candidate


def _table_data(page: pymupdf.Page) -> Iterator[tuple[int, list[str], list[list[str]]]]:
    tables = page.find_tables().tables
    if not tables:
        tables = page.find_tables(strategy="text", min_words_horizontal=2).tables

    for table_index, table in enumerate(tables, start=1):
        rows = [[_clean_cell(cell) for cell in row] for row in table.extract()]
        if not rows:
            continue
        names = [_clean_cell(name) for name in (table.header.names or ())]
        # Preserve the first row as data if its inferred labels include numbers.
        header_is_data = not table.header.external and any(
            re.fullmatch(r"[₩$€£]?\s*[-+]?\d[\d,.\s]*%?", name)
            for name in names if name
        )
        has_header = bool(any(names)) and not header_is_data
        if has_header and not table.header.external and rows[0] == names:
            rows = rows[1:]

        used = {"파일명", "페이지", "표"}
        headers = []
        kept_columns = []
        for index in range(table.col_count):
            name = names[index] if has_header and index < len(names) else ""
            if name or any(row[index] for row in rows):
                headers.append(_unique_label(name or f"열 {index + 1}", used))
                kept_columns.append(index)

        cells = [[row[index] for index in kept_columns] for row in rows if any(row)]
        yield table_index, headers, cells


def _fields_on_page(
    page: pymupdf.Page, text: str, pattern: re.Pattern[str], fields: Sequence[str]
) -> list[str]:
    def key(value: str) -> str:
        return " ".join(value.split()).casefold()

    values = {}
    for widget in page.widgets() or ():
        value = _clean_cell(widget.field_value)
        if widget.field_name and value:
            values[key(widget.field_name)] = value

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        matches = list(pattern.finditer(line))
        for match_index, match in enumerate(matches):
            end = matches[match_index + 1].start() if match_index + 1 < len(matches) else len(line)
            value = line[match.end():end].strip()
            if not value and end == len(line) and index + 1 < len(lines):
                next_line = lines[index + 1]
                if not pattern.match(next_line):
                    value = next_line
            if value:
                values.setdefault(key(match["label"]), value)
    return [values.get(key(field), "") for field in fields]


def extract_pdf(
    path: str | Path,
    mode: str,
    page_range: str | None = "",
    fields: Sequence[str] = (),
    ocr_language: str = "kor+eng",
    tessdata: str | Path | None = None,
) -> ExtractionResult:
    if mode not in {"table", "text", "fields", "ocr"}:
        raise ValueError("올바른 추출 유형을 선택하세요.")

    columns = ["파일명", "페이지"]
    rows = []
    table_rows = []
    if mode == "table":
        columns.append("표")
    elif mode == "fields":
        fields = [field.strip() for field in fields if field.strip()]
        if not fields:
            raise ValueError("추출할 항목명을 하나 이상 입력하세요.")
        used = set(columns)
        columns.extend(_unique_label(field, used) for field in fields)
        labels = "|".join(
            r"[ \t]+".join(re.escape(word) for word in field.split())
            for field in sorted(fields, key=len, reverse=True)
        )
        field_pattern = re.compile(
            rf"(?:^|(?<=[ \t])(?=(?:{labels})[ \t]*[:：=]))"
            rf"(?P<label>{labels})(?=$|[ \t:：=])(?:[ \t]*[:：=][ \t]*)?",
            re.IGNORECASE,
        )
    else:
        columns.append("텍스트")

    if mode == "ocr":
        ocr_language = ocr_language.strip()
        if not re.fullmatch(r"[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+)*", ocr_language):
            raise ValueError("OCR 언어를 kor+eng와 같은 형식으로 입력하세요.")
        tessdata = tessdata or os.environ.get("TESSDATA_PREFIX")
        if tessdata:
            folder = Path(tessdata)
            missing = [language for language in ocr_language.split("+")
                       if not (folder / f"{language}.traineddata").is_file()]
            if missing:
                raise ValueError(f"OCR 데이터 폴더에 다음 언어 파일이 없습니다. {', '.join(missing)}")

    name = Path(path).name
    ocr_data = _ocr_data_path(tessdata, ocr_language) if mode == "ocr" else nullcontext(None)
    with _open_pdf(path) as document, ocr_data as ocr_data_path:
        pages = parse_page_range(page_range, document.page_count)
        empty_pages = 0
        for page_number in pages:
            page = document[page_number - 1]
            location = [name, str(page_number)]
            if mode == "table":
                row_count = len(table_rows)
                for table_index, headers, cells in _table_data(page):
                    if not cells:
                        continue
                    columns.extend(header for header in headers if header not in columns)
                    for row in cells:
                        table_rows.append((location + [str(table_index)], dict(zip(headers, row))))
                empty_pages += len(table_rows) == row_count
                continue

            if mode == "ocr":
                try:
                    ocr_page = page.get_textpage_ocr(
                        language=ocr_language, dpi=300, full=True,
                        tessdata=ocr_data_path,
                    )
                except Exception as error:
                    raise ValueError(
                        f"{page_number}페이지 OCR을 실행할 수 없습니다. "
                        f"OCR 데이터 폴더 또는 TESSDATA_PREFIX에 {ocr_language} 언어 파일이 있는지 확인하세요."
                    ) from error
                content = page.get_text(textpage=ocr_page, sort=True).strip()
            else:
                content = page.get_text(sort=True).strip()
            values = _fields_on_page(page, content, field_pattern, fields) if mode == "fields" else [content]
            if any(values):
                rows.append(location + values)
            else:
                empty_pages += 1

    if mode == "table":
        rows = [location + [cells.get(header, "") for header in columns[3:]]
                for location, cells in table_rows]

    warnings = []
    if empty_pages:
        missing = {"table": "표 데이터를", "fields": "지정 항목을", "text": "텍스트를", "ocr": "텍스트를"}[mode]
        warnings.append(f"선택한 {len(pages)}페이지 중 {empty_pages}페이지에서 {missing} 찾지 못했습니다.")
    return ExtractionResult(columns, rows, warnings)
