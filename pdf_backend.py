import os
import re
import stat
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from math import ceil, isfinite
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory, gettempdir

import pymupdf

OCR_DPI = 300
MAX_OCR_PIXELS = 40_000_000
MAX_OCR_SIDE = 32_767
OCR_CELL_THRESHOLD = bytes(0 if gray < 175 else 255 for gray in range(256))


@dataclass
class ExtractionResult:
    columns: list[str]
    rows: list[list[str]]
    warnings: list[str]


def _open_pdf(path: str | Path) -> pymupdf.Document:
    try:
        if not stat.S_ISREG(Path(path).stat().st_mode):
            raise ValueError("일반 PDF 파일을 선택하세요.")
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
    if not re.fullmatch(r"[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+)*", languages):
        raise ValueError("OCR 언어를 kor+eng와 같은 형식으로 입력하세요.")
    tessdata = tessdata or os.environ.get("TESSDATA_PREFIX")
    if tessdata:
        missing = [language for language in languages.split("+")
                   if not (Path(tessdata) / f"{language}.traineddata").is_file()]
        if missing:
            raise ValueError(f"OCR 데이터 폴더에 다음 언어 파일이 없습니다. {', '.join(missing)}")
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


def _table_data(page: pymupdf.Page, *, scanned=False) -> Iterator[tuple[int, list[str], list[list[str]]]]:
    tables = [] if scanned else page.find_tables().tables
    if not tables:
        tables = page.find_tables(
            strategy="text", min_words_horizontal=2, min_words_vertical=2 if scanned else 3,
        ).tables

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


def _check_ocr_size(page: pymupdf.Page) -> None:
    scale = OCR_DPI / 72
    width, height = page.rect.width * scale, page.rect.height * scale
    if (not all(isfinite(side) and 0 < side <= MAX_OCR_SIDE for side in (width, height))
            or ceil(width) * ceil(height) > MAX_OCR_PIXELS):
        raise ValueError("OCR 이미지 크기 제한을 초과했습니다.")


def _line_centers(positions: list[int]) -> list[int]:
    runs = []
    for position in positions:
        if not runs or position > runs[-1][-1] + 1:
            runs.append([])
        runs[-1].append(position)
    return [run[len(run) // 2] for run in runs]


def _scanned_grids(page: pymupdf.Page) -> Iterator[list[list[pymupdf.Rect]]]:
    dpi = 120
    image = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    pixels = image.samples
    # Ruled tables have long, straight strokes that share their left and right endpoints.
    horizontal = re.compile(rb"[\x00-\xc8]{100,}")
    groups = {}
    for y in range(image.height):
        for stroke in horizontal.finditer(pixels, y * image.stride, y * image.stride + image.width):
            left, right = stroke.start() % image.stride, stroke.end() - y * image.stride - 1
            bounds = next((key for key in groups if abs(left - key[0]) <= 3 and abs(right - key[1]) <= 3),
                          (left, right))
            groups.setdefault(bounds, []).append(y)

    scale = 72 / dpi
    for (left, right), positions in groups.items():
        ys = _line_centers(sorted(set(positions)))
        if len(ys) < 3 or min(b - a for a, b in zip(ys, ys[1:])) < 14:
            continue
        top, bottom = ys[0], ys[-1]
        # A column divider must remain dark along nearly the entire height of the grid.
        xs = _line_centers([
            x for x in range(max(0, left - 3), min(image.width, right + 4))
            if sum(value <= 200 for value in pixels[top * image.stride + x:bottom * image.stride + x:image.stride])
            >= (bottom - top) * 0.9
        ])
        if (len(xs) < 3 or abs(xs[0] - left) > 3 or abs(xs[-1] - right) > 3
                or min(b - a for a, b in zip(xs, xs[1:])) < 14
                or (len(xs) - 1) * (len(ys) - 1) > 400):
            continue
        yield [
            [pymupdf.Rect((x0 + image.x) * scale + 3, (y0 + image.y) * scale + 3,
                          (x1 + image.x) * scale - 3, (y1 + image.y) * scale - 3)
             for x0, x1 in zip(xs, xs[1:])]
            for y0, y1 in zip(ys, ys[1:])
        ]


def _read_scanned_grids(page: pymupdf.Page, language: str, tessdata: str | None):
    def read_image(image):
        with pymupdf.open("pdf", image.pdfocr_tobytes(language=language, tessdata=tessdata)) as recognized:
            return " ".join(recognized[0].get_text(sort=True).split())

    def read_cell(rect):
        gray = page.get_pixmap(dpi=OCR_DPI, clip=rect, colorspace=pymupdf.csGRAY)
        # Flatten shaded headers and faint scan artifacts before recognizing each cell.
        samples = gray.samples.translate(OCR_CELL_THRESHOLD)
        if b"\x00" in samples:
            binary = pymupdf.Pixmap(pymupdf.csGRAY, gray.width, gray.height, samples, False)
            image = pymupdf.Pixmap(pymupdf.csRGB, binary)
            image.set_dpi(OCR_DPI, OCR_DPI)
            text = read_image(image)
            if text:
                return text
        return read_image(page.get_pixmap(dpi=OCR_DPI, clip=rect, colorspace=pymupdf.csRGB))

    for grid in _scanned_grids(page):
        rows = [[read_cell(rect) for rect in rects] for rects in grid]
        rows = [row for row in rows if any(row)]
        if rows:
            first, last = grid[0][0], grid[-1][-1]
            bounds = pymupdf.Rect(first.x0 - 4, first.y0 - 4, last.x1 + 4, last.y1 + 4) & page.rect
            yield bounds, rows


def _scanned_tables(page: pymupdf.Page, language: str, tessdata: str | None):
    tables = []
    for _, rows in _read_scanned_grids(page, language, tessdata):
        if len(rows) < 2:
            continue
        used = {"파일명", "페이지", "표"}
        first_row = rows[0]
        if any(re.fullmatch(r"[+-]?[0-9][0-9,.]*", value) for value in first_row):
            first_row = [""] * len(first_row)
        else:
            rows = rows[1:]
        headers = [_unique_label(value or f"열 {index}", used) for index, value in enumerate(first_row, 1)]
        tables.append((len(tables) + 1, headers, rows))
    if not tables:
        image = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csRGB)
        with pymupdf.open("pdf", image.pdfocr_tobytes(language=language, tessdata=tessdata)) as recognized:
            tables = [table for table in _table_data(recognized[0], scanned=True) if table[2]]
    return tables


def _scanned_page_text(page: pymupdf.Page, language: str, tessdata: str | None) -> str:
    grids = list(_read_scanned_grids(page, language, tessdata))
    if not grids:
        text_page = page.get_textpage_ocr(language=language, dpi=OCR_DPI, full=True, tessdata=tessdata)
        return page.get_text(textpage=text_page, sort=True).strip()

    # Read prose with the ruled tables masked, then reinsert the recognized cells at their page positions.
    image = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csRGB)
    scale = OCR_DPI / 72
    matrix = pymupdf.Matrix(scale, scale)
    parts = []
    for bounds, rows in grids:
        image.set_rect((bounds * matrix).irect, (255, 255, 255))
        parts.append((bounds.y0, bounds.x0, "\n".join("\t".join(row) for row in rows)))
    with pymupdf.open("pdf", image.pdfocr_tobytes(language=language, tessdata=tessdata)) as recognized:
        flags = pymupdf.TEXTFLAGS_BLOCKS & ~pymupdf.TEXT_PRESERVE_IMAGES
        for x, y, _, _, text, _, _ in recognized[0].get_text("blocks", flags=flags):
            text = re.sub(r"(?<=[A-Z0-9])[ \t]*-[ \t]+(?=[0-9])", "-", text.strip())
            parts.append((y, x, text))
    return "\n\n".join(text for _, _, text in sorted(parts) if text)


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

    name = Path(path).name
    warnings = []
    ocr_language = ocr_language.strip()
    ocr_ready = False
    ocr_setup_error = None
    with _open_pdf(path) as document, ExitStack() as resources:
        pages = parse_page_range(page_range, document.page_count)
        empty_pages = 0
        for page_number in pages:
            page = document[page_number - 1]
            location = [name, str(page_number)]
            if mode == "table":
                tables = [table for table in _table_data(page) if table[2]]
            else:
                content = "" if mode == "ocr" else page.get_text(sort=True).strip()
                values = _fields_on_page(page, content, field_pattern, fields) if mode == "fields" else [content]

            complete = bool(tables) if mode == "table" else all(values)
            if mode == "ocr" or (not complete and page.get_image_info()):
                try:
                    _check_ocr_size(page)
                    if not ocr_ready and ocr_setup_error is None:
                        try:
                            ocr_data_path = resources.enter_context(_ocr_data_path(tessdata, ocr_language))
                            ocr_ready = True
                        except (OSError, ValueError) as error:
                            ocr_setup_error = error
                    if ocr_setup_error is not None:
                        raise ocr_setup_error

                    if mode == "table":
                        tables = _scanned_tables(page, ocr_language, ocr_data_path)
                    else:
                        content = _scanned_page_text(page, ocr_language, ocr_data_path)
                        if mode == "fields":
                            recognized = _fields_on_page(page, content, field_pattern, fields)
                            values = [existing or value for existing, value in zip(values, recognized)]
                        else:
                            values = [content]
                except Exception as error:
                    detail = str(error) if isinstance(error, ValueError) else "OCR 언어 데이터와 PDF 상태를 확인하세요."
                    message = f"{page_number}페이지 OCR 실패 · {detail}"
                    if mode == "ocr":
                        raise ValueError(message) from error
                    warnings.append(message)

            if mode == "table":
                for table_index, headers, cells in tables:
                    columns.extend(header for header in headers if header not in columns)
                    for row in cells:
                        table_rows.append((location + [str(table_index)], dict(zip(headers, row))))
                empty_pages += not tables
            elif any(values):
                rows.append(location + values)
            else:
                empty_pages += 1

    if mode == "table":
        rows = [location + [cells.get(header, "") for header in columns[3:]]
                for location, cells in table_rows]

    if empty_pages:
        missing = {"table": "표 데이터를", "fields": "지정 항목을", "text": "텍스트를", "ocr": "텍스트를"}[mode]
        warnings.append(f"선택한 {len(pages)}페이지 중 {empty_pages}페이지에서 {missing} 찾지 못했습니다.")
    return ExtractionResult(columns, rows, warnings)
