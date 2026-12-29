"""Structured document parsing and LLM-planned chunking for the knowledge base."""

from __future__ import annotations

import io
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import docx
import openpyxl
import pypdf
from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.secret_codec import redact_secret_text

SUPPORTED_EXTENSIONS = {"pdf", "docx", "xlsx", "md", "markdown", "txt"}
TABLE_ONLY_EXTENSIONS = {"xlsx"}
MIXED_TABLE_EXTENSIONS = {"docx"}
PAGE_EXTENSIONS = {"pdf"}
TEXT_EXTENSIONS = {"md", "markdown", "txt"}

PLAN_VERSION = 3

STRATEGY_FIXED = "fixed"
STRATEGY_PAGE = "page"
STRATEGY_PARAGRAPH = "paragraph"
STRATEGY_SECTION = "section"
STRATEGY_TABLE_ROWS = "table_rows"
STRATEGY_TABLE_ROW = "table_row"
STRATEGY_TABLE_RECORD = "table_record"
STRATEGIES = (
    STRATEGY_FIXED,
    STRATEGY_PAGE,
    STRATEGY_PARAGRAPH,
    STRATEGY_SECTION,
    STRATEGY_TABLE_ROWS,
    STRATEGY_TABLE_ROW,
    STRATEGY_TABLE_RECORD,
)
TABLE_STRATEGIES = (STRATEGY_TABLE_ROWS, STRATEGY_TABLE_ROW, STRATEGY_TABLE_RECORD)

HEADER_KEYWORDS = (
    "序号",
    "编号",
    "分类",
    "主题",
    "角度",
    "问题",
    "答案",
    "名称",
    "类型",
    "状态",
    "说明",
    "配置",
    "接口",
    "角色",
    "难度",
    "任务",
    "标题",
    "数量",
    "条数",
    "id",
    "no",
    "name",
    "type",
    "status",
    "question",
    "answer",
    "category",
    "topic",
    "description",
    "role",
    "level",
    "count",
)
QUESTION_HEADER_HINTS = ("问题", "提问", "question", "faq", "q&a")
KEY_HEADER_HINTS = ("序号", "编号", "id", "名称", "分类", "任务", "主题", "类型")

MONOSPACE_FONTS = (
    "consolas",
    "courier",
    "menlo",
    "monaco",
    "source code",
    "fira code",
    "jetbrains mono",
)

PLAN_PROMPT = """你是文档切片规划器。根据给定的文件结构摘要，决定最适合向量检索的切片方式。
只输出一个 JSON 对象，不要输出解释、Markdown 或代码围栏。

可选 strategy：
- fixed：按固定字符窗口切，适合结构不明显的文档
- page：按页切片，适合 PDF
- paragraph：按段落聚合并保持段落边界
- section：按标题层级切片，每个切片带上章节路径，适合 Word/Markdown/有标题的文本
- table_record：按记录切；每条独立记录一个切片，主键为空的行视为上一条记录的续行
- table_row：强制一行一个切片
- table_rows：每 N 行合并并重复表头，仅用于多行必须组合成一个语义的表格

硬性规则：
1. 文档有标题层级（Word 标题样式、Markdown #、TXT 章节）时，优先选择 section。
2. 表格有「问题/答案」「推荐问题」等列，或某列大多数值以问号结尾时，
   判定为独立问答表，必须选择 table_record，禁止把多条问答合并。
3. 每个数据行都有独立主键/序号时，优先 table_record，禁止为了减少切片数而合并独立记录。
4. 只有一行是上一条记录的续行（主键列为空），或多行必须组合才能表达一个完整含义时，才使用 table_rows。
5. 代码块必须保持完整；含较多代码的文档优先 section。
6. rows_per_chunk 只在 table_rows 时生效；独立记录表请填 1。

输出字段：
{
  "strategy": "fixed|page|paragraph|section|table_record|table_row|table_rows",
  "chunk_size": 200-2000,
  "overlap": 0-500,
  "pages_per_chunk": 1-5,
  "rows_per_chunk": 1-20,
  "include_header": true,
  "reason": "简短说明"
}
"""


@dataclass
class DocumentBlock:
    kind: str  # heading | paragraph | code | table | page
    text: str = ""
    level: int = 0
    language: str = ""
    fenced: bool = False
    page: int = 0
    sheet: str = ""
    header: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    header_row: int = 0
    title: str = ""


@dataclass(frozen=True)
class TableProfile:
    record_like: bool
    key_column: int | None
    key_unique_ratio: float
    question_column: int | None
    reason: str


def _ext(file_name: str) -> str:
    return Path(file_name or "").suffix.lower().lstrip(".")


def extract_document_blocks(file_name: str, data: bytes) -> list[DocumentBlock]:
    ext = _ext(file_name)
    if ext not in SUPPORTED_EXTENSIONS:
        raise ServiceError(
            f"不支持的文件类型：.{ext}（仅支持 pdf/docx/xlsx/md/txt）", 400
        )
    if ext in {"md", "markdown"}:
        return _markdown_blocks(_decode_text(data))
    if ext == "txt":
        return _txt_blocks(_decode_text(data))
    if ext == "pdf":
        return _pdf_blocks(data)
    if ext == "docx":
        return _docx_blocks(data)
    return _xlsx_blocks(data)


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ServiceError("文件编码无法识别", 400)


def _normalize_pdf_compat(text: str) -> str:
    """Normalize PDF compatibility glyphs without rewriting Chinese punctuation."""
    chars: list[str] = []
    for char in text:
        code = ord(char)
        if (
            0x2E80 <= code <= 0x2FDF  # CJK radicals / Kangxi radicals
            or 0xF900 <= code <= 0xFAFF  # CJK compatibility ideographs
            or 0xFF10 <= code <= 0xFF19  # fullwidth digits
            or 0xFF21 <= code <= 0xFF3A  # fullwidth uppercase
            or 0xFF41 <= code <= 0xFF5A  # fullwidth lowercase
        ):
            chars.append(unicodedata.normalize("NFKC", char))
        else:
            chars.append(char)
    return "".join(chars)


def _normalize(text: str, *, nfkc: bool = False) -> str:
    normalized = _normalize_pdf_compat(text) if nfkc else text
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    normalized = "\n".join(line.rstrip() for line in normalized.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", normalized).strip()


def _cell_text(cell: Any) -> str:
    return "" if cell is None else str(cell).strip()


def _clean_row(row: Any) -> list[str]:
    cells = [_cell_text(cell) for cell in row]
    while cells and not cells[-1]:
        cells.pop()
    return cells


def _has_header_keyword(value: str) -> bool:
    lowered = value.lower()
    return any(keyword in lowered for keyword in HEADER_KEYWORDS)


def _pick_header_index(rows: list[list[str]]) -> int:
    """Skip title/description preamble rows and find the real header row."""
    candidates: list[tuple[float, int]] = []
    for index, row in enumerate(rows[:30]):
        cells = [cell for cell in row if cell]
        if len(cells) < 2:
            continue
        average_length = sum(len(cell) for cell in cells) / len(cells)
        keyword_hits = sum(1 for cell in cells if _has_header_keyword(cell))
        following = rows[index + 1 : index + 6]
        following_average = (
            sum(sum(1 for cell in row if cell) for row in following) / len(following)
            if following
            else 0
        )
        score = (
            len(cells) * 3
            + keyword_hits * 6
            + min(following_average, len(cells))
            - min(average_length, 120) / 10
            - index * 0.5
        )
        if average_length > 60 and keyword_hits == 0:
            score -= 20
        candidates.append((score, index))
    if not candidates:
        return next((index for index, row in enumerate(rows) if any(row)), 0)
    return max(candidates, key=lambda item: (item[0], -item[1]))[1]


def _build_table_block(sheet: str, rows: list[list[str]]) -> DocumentBlock | None:
    if not rows:
        return None
    max_nonempty = max(sum(1 for cell in row if cell) for row in rows)
    if max_nonempty <= 2:
        # Key/value or single-column sheets have no wide header; keep every row as data
        # instead of treating a data row as the header and silently dropping it.
        start = next(
            (
                index
                for index, row in enumerate(rows)
                if sum(1 for cell in row if cell) >= min(2, max_nonempty)
            ),
            0,
        )
        candidate = rows[start]
        candidate_cells = [cell for cell in candidate if cell]
        if (
            max_nonempty == 2
            and candidate_cells
            and max(len(cell) for cell in candidate_cells) <= 20
            and any(_has_header_keyword(cell) for cell in candidate_cells)
        ):
            header_index = start
            header = list(candidate)
            body_raw = [row for row in rows[start + 1 :] if any(row)]
        else:
            header_index = start
            header = ["内容"] if max_nonempty <= 1 else ["项目", "内容"]
            body_raw = [row for row in rows[start:] if any(row)]
        title = " ".join(
            cell for row in rows[:header_index] for cell in row if cell
        )[:500]
        width = max([len(header)] + [len(row) for row in body_raw])
        header = header + [""] * (width - len(header))
        body = [row + [""] * (width - len(row)) for row in body_raw]
        if not body:
            return DocumentBlock(
                kind="paragraph", text=" ".join(cell for cell in header if cell), sheet=sheet
            )
        return DocumentBlock(
            kind="table",
            sheet=sheet,
            header=header,
            rows=body,
            header_row=header_index,
            title=title,
        )

    header_index = _pick_header_index(rows)
    header = list(rows[header_index])
    body_raw = [row for row in rows[header_index + 1 :] if any(row)]
    title = " ".join(cell for row in rows[:header_index] for cell in row if cell)[:500]
    if not body_raw:
        text = " ".join(cell for cell in header if cell)
        return DocumentBlock(kind="paragraph", text=text, sheet=sheet, title=title)
    width = max([len(header)] + [len(row) for row in body_raw])
    header = header + [""] * (width - len(header))
    body = [row + [""] * (width - len(row)) for row in body_raw]
    return DocumentBlock(
        kind="table",
        sheet=sheet,
        header=header,
        rows=body,
        header_row=header_index,
        title=title,
    )


def _needs_space(left: str, right: str) -> bool:
    return bool(re.match(r"[A-Za-z0-9]", left)) and bool(re.match(r"[A-Za-z0-9]", right))


def _join_lines(lines: list[str]) -> str:
    joined = ""
    for line in lines:
        text = line.strip()
        if not text:
            continue
        if not joined:
            joined = text
        elif _needs_space(joined[-1], text[0]):
            joined += " " + text
        else:
            joined += text
    return joined


def _looks_like_heading(
    line: str, *, plain_short: bool = False, allow_all_caps: bool = True
) -> int:
    text = line.strip()
    if not text or len(text) > 70:
        return 0
    if text.endswith(("。", "！", "？", "!", "?", ".", ",", "，", "；", ";", ":", "：")):
        return 0
    if re.match(r"^第[一二三四五六七八九十百千零〇\d]+[章节篇部]", text):
        return 1
    numbered = re.match(
        r"^(\d+(?:\.\d+)*)(?:[、.．]\s*|\s+)([A-Za-z\u4e00-\u9fff])", text
    )
    if numbered:
        return numbered.group(1).count(".") + 1
    if re.match(r"^[一二三四五六七八九十]+[、.．]\s*\S", text):
        return 1
    if re.match(r"^[（(][一二三四五六七八九十\d]+[）)]\s*\S", text):
        return 2
    if re.match(r"^【[^】]{1,40}】$", text):
        return 1
    if allow_all_caps and re.match(r"^[A-Z][A-Z0-9 _\-/&]{2,}$", text):
        return 1
    if (
        plain_short
        and len(text) <= 20
        and " " not in text
        and not re.search(r"[，。；：,.!?！？]", text)
    ):
        return 1
    return 0


def _line_blocks(
    text: str,
    *,
    page: int = 0,
    plain_short_headings: bool = False,
    allow_all_caps: bool = True,
    nfkc: bool = False,
) -> list[DocumentBlock]:
    normalized = _normalize(text, nfkc=nfkc)
    if not normalized:
        return []
    lines = normalized.split("\n")
    blocks: list[DocumentBlock] = []
    paragraph_lines: list[str] = []

    def flush_paragraph() -> None:
        joined = _join_lines(paragraph_lines)
        if joined:
            blocks.append(DocumentBlock(kind="paragraph", text=joined, page=page))
        paragraph_lines.clear()

    for index, line in enumerate(lines):
        stripped = line.strip()
        if page and (
            re.fullmatch(r"[-–—]?\s*\d+\s*[-–—]?", stripped)
            or re.fullmatch(r"第\s*\d+\s*页", stripped)
            or re.fullmatch(r"page\s*\d+(?:\s*of\s*\d+)?", stripped, re.IGNORECASE)
        ):
            continue
        if not stripped:
            flush_paragraph()
            continue
        level = _looks_like_heading(stripped, allow_all_caps=allow_all_caps)
        if not level and plain_short_headings:
            previous_blank = index == 0 or not lines[index - 1].strip()
            next_blank = index + 1 >= len(lines) or not lines[index + 1].strip()
            if previous_blank and next_blank:
                level = _looks_like_heading(
                    stripped, plain_short=True, allow_all_caps=allow_all_caps
                )
        if level:
            flush_paragraph()
            blocks.append(
                DocumentBlock(kind="heading", text=stripped, level=level, page=page)
            )
        else:
            paragraph_lines.append(stripped)
    flush_paragraph()
    return blocks


def _txt_blocks(text: str) -> list[DocumentBlock]:
    return _line_blocks(text, plain_short_headings=True)


def _pdf_blocks(data: bytes) -> list[DocumentBlock]:
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # noqa: BLE001 - parser failures are user data
        raise ServiceError(f"文件未解析出文本：{str(exc)[:200]}", 400) from exc
    blocks: list[DocumentBlock] = []
    for index, text in enumerate(pages):
        page_blocks = _line_blocks(
            text, page=index + 1, allow_all_caps=False, nfkc=True
        )
        if not page_blocks and _normalize(text, nfkc=True):
            page_blocks = [
                DocumentBlock(
                    kind="paragraph", text=_normalize(text, nfkc=True), page=index + 1
                )
            ]
        blocks.extend(page_blocks)
    return blocks


def _split_md_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _is_md_separator(line: str) -> bool:
    cells = _split_md_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _md_table(lines: list[str], index: int) -> tuple[DocumentBlock | None, int]:
    if index + 1 >= len(lines) or "|" not in lines[index]:
        return None, index
    if not _is_md_separator(lines[index + 1]):
        return None, index
    header = _split_md_row(lines[index])
    rows: list[list[str]] = []
    cursor = index + 2
    while cursor < len(lines) and "|" in lines[cursor] and lines[cursor].strip():
        row = _split_md_row(lines[cursor])
        if row:
            rows.append(row)
        cursor += 1
    width = max([len(header)] + [len(row) for row in rows])
    header = header + [""] * (width - len(header))
    body = [row + [""] * (width - len(row)) for row in rows]
    if not body:
        return DocumentBlock(kind="paragraph", text=" | ".join(header)), cursor
    return (
        DocumentBlock(kind="table", header=header, rows=body, header_row=index),
        cursor,
    )


def _markdown_blocks(text: str) -> list[DocumentBlock]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[DocumentBlock] = []
    paragraph_lines: list[str] = []

    def flush_paragraph() -> None:
        joined = "\n".join(line.rstrip() for line in paragraph_lines).strip()
        if joined:
            blocks.append(DocumentBlock(kind="paragraph", text=joined))
        paragraph_lines.clear()

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        fence = re.match(r"^(```+|~~~+)(.*)$", stripped)
        if fence:
            flush_paragraph()
            marker = fence.group(1)
            language = fence.group(2).strip()
            index += 1
            code_lines: list[str] = []
            while index < len(lines) and not lines[index].strip().startswith(marker):
                code_lines.append(lines[index].rstrip())
                index += 1
            index += 1
            blocks.append(
                DocumentBlock(
                    kind="code",
                    text="\n".join(code_lines).strip("\n"),
                    language=language,
                    fenced=True,
                )
            )
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            flush_paragraph()
            blocks.append(
                DocumentBlock(
                    kind="heading",
                    text=heading.group(2).strip(),
                    level=len(heading.group(1)),
                )
            )
            index += 1
            continue
        table, next_index = _md_table(lines, index)
        if table is not None:
            flush_paragraph()
            blocks.append(table)
            index = next_index
            continue
        if not stripped:
            flush_paragraph()
            index += 1
            continue
        if re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", line):
            flush_paragraph()
            items: list[str] = []
            while index < len(lines) and re.match(
                r"^\s*(?:[-*+]|\d+[.)])\s+", lines[index]
            ):
                items.append(lines[index].strip())
                index += 1
            blocks.append(DocumentBlock(kind="paragraph", text="\n".join(items)))
            continue
        paragraph_lines.append(line)
        index += 1
    flush_paragraph()
    return blocks


def _docx_heading_level(paragraph: Any) -> int:
    style = (paragraph.style.name or "").lower()
    matched = re.search(r"(?:heading|标题|title)\s*([1-9])?", style)
    if matched:
        return int(matched.group(1)) if matched.group(1) else 1
    p_pr = paragraph._p.pPr
    if p_pr is not None and p_pr.outlineLvl is not None:
        return int(p_pr.outlineLvl.val) + 1
    return 0


def _docx_is_code(paragraph: Any) -> bool:
    style = (paragraph.style.name or "").lower()
    if "code" in style or "代码" in style:
        return True
    names: set[str] = set()
    for run in paragraph.runs:
        name = (run.font.name or "").strip().lower()
        if name:
            names.add(name)
    style_font = (paragraph.style.font.name or "").strip().lower()
    if style_font:
        names.add(style_font)
    return bool(names) and all(
        any(font in name for font in MONOSPACE_FONTS) for name in names
    )


def _docx_blocks(data: bytes) -> list[DocumentBlock]:
    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise ServiceError(f"文件未解析出文本：{str(exc)[:200]}", 400) from exc
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    blocks: list[DocumentBlock] = []
    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            paragraph = Paragraph(child, document)
            text = _normalize(paragraph.text)
            if not text:
                continue
            level = _docx_heading_level(paragraph)
            if level:
                blocks.append(DocumentBlock(kind="heading", text=text, level=level))
            elif _docx_is_code(paragraph):
                blocks.append(DocumentBlock(kind="code", text=text))
            else:
                blocks.append(DocumentBlock(kind="paragraph", text=text))
        elif child.tag == qn("w:tbl"):
            table = Table(child, document)
            rows = [
                _clean_row([cell.text for cell in row.cells])
                for row in table.rows
                if any(cell.text.strip() for cell in row.cells)
            ]
            block = _build_table_block("", rows)
            if block is not None:
                blocks.append(block)
    return blocks


def _xlsx_blocks(data: bytes) -> list[DocumentBlock]:
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ServiceError(f"文件未解析出文本：{str(exc)[:200]}", 400) from exc
    blocks: list[DocumentBlock] = []
    try:
        for sheet in workbook.worksheets:
            rows: list[list[str]] = []
            for row in sheet.iter_rows(values_only=True):
                cells = _clean_row(row)
                if any(cells):
                    rows.append(cells)
            block = _build_table_block(sheet.title, rows)
            if block is not None:
                blocks.append(block)
    finally:
        workbook.close()
    return blocks


def _values(block: DocumentBlock, column: int) -> list[str]:
    return [
        row[column]
        for row in block.rows
        if column < len(row) and row[column].strip()
    ]


def _nonempty_ratio(block: DocumentBlock, column: int) -> float:
    if not block.rows:
        return 0.0
    return len(_values(block, column)) / len(block.rows)


def _unique_ratio(block: DocumentBlock, column: int) -> float:
    values = _values(block, column)
    return len(set(values)) / len(values) if values else 0.0


def _detect_question_column(block: DocumentBlock, width: int) -> int | None:
    for column, header in enumerate(block.header):
        lowered = header.lower()
        if any(hint in lowered for hint in QUESTION_HEADER_HINTS) and _values(block, column):
            return column
    for column in range(width):
        values = _values(block, column)
        if len(values) < 3:
            continue
        question_marks = sum(1 for value in values if value.endswith(("?", "？")))
        if question_marks / len(values) >= 0.7:
            return column
    return None


def _detect_key_column(
    block: DocumentBlock, width: int, question_column: int | None = None
) -> int | None:
    # The first column is the usual record key; continuation rows leave it blank.
    if _nonempty_ratio(block, 0) >= 0.5:
        return 0
    for column in range(width):
        if column == question_column:
            continue
        header = block.header[column] if column < len(block.header) else ""
        if any(hint in header.lower() for hint in KEY_HEADER_HINTS):
            if _nonempty_ratio(block, column) >= 0.5:
                return column
    for column in range(width):
        if column == question_column:
            continue
        values = _values(block, column)
        if not values:
            continue
        average_length = sum(len(value) for value in values) / len(values)
        if _nonempty_ratio(block, column) >= 0.9 and average_length <= 40:
            return column
    return None


def analyze_table(block: DocumentBlock) -> TableProfile:
    if block.kind != "table" or not block.rows:
        return TableProfile(False, None, 0.0, None, "非表格")
    width = max([len(block.header)] + [len(row) for row in block.rows])
    question_column = _detect_question_column(block, width)
    key_column = _detect_key_column(block, width, question_column)
    key_unique_ratio = _unique_ratio(block, key_column) if key_column is not None else 0.0
    record_like = question_column is not None or key_unique_ratio >= 0.9
    if question_column is not None:
        reason = "检测到问题列，按每条问答独立切片"
    elif record_like:
        reason = "主键列基本唯一，按每条记录独立切片"
    else:
        reason = "未检测到独立记录特征，按普通表格分组"
    return TableProfile(
        record_like=record_like,
        key_column=key_column,
        key_unique_ratio=key_unique_ratio,
        question_column=question_column,
        reason=reason,
    )


def _table_profiles(blocks: list[DocumentBlock]) -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    for block in blocks:
        if block.kind != "table":
            continue
        profile = analyze_table(block)
        profiles.append(
            {
                "sheet": block.sheet or "表格",
                "header_row": block.header_row,
                "header": " | ".join(block.header),
                "rows": len(block.rows),
                "record_like": profile.record_like,
                "key_column": profile.key_column,
                "key_unique_ratio": round(profile.key_unique_ratio, 3),
                "question_column": profile.question_column,
                "suggested_strategy": (
                    STRATEGY_TABLE_RECORD if profile.record_like else STRATEGY_TABLE_ROWS
                ),
                "reason": profile.reason,
            }
        )
    return profiles


def _has_headings(blocks: list[DocumentBlock]) -> bool:
    return any(block.kind == "heading" for block in blocks)


def _has_code(blocks: list[DocumentBlock]) -> bool:
    return any(block.kind == "code" for block in blocks)


def _default_strategy(ext: str, blocks: list[DocumentBlock]) -> str:
    if ext in TABLE_ONLY_EXTENSIONS:
        return STRATEGY_TABLE_RECORD
    if _has_headings(blocks):
        return STRATEGY_SECTION
    if ext in PAGE_EXTENSIONS:
        return STRATEGY_PAGE
    if ext in MIXED_TABLE_EXTENSIONS:
        if any(block.kind == "table" for block in blocks) and not any(
            block.kind in {"paragraph", "code"} for block in blocks
        ):
            return STRATEGY_TABLE_RECORD
    return STRATEGY_PARAGRAPH


def _document_profile(blocks: list[DocumentBlock]) -> dict[str, Any]:
    headings = [block for block in blocks if block.kind == "heading"]
    return {
        "headings": len(headings),
        "heading_outline": [
            {"level": block.level, "text": block.text[:120]} for block in headings[:30]
        ],
        "paragraphs": sum(1 for block in blocks if block.kind == "paragraph"),
        "code_blocks": sum(1 for block in blocks if block.kind == "code"),
        "tables": sum(1 for block in blocks if block.kind == "table"),
        "pages": max((block.page for block in blocks), default=0),
    }


def _attach_profiles(plan: dict[str, Any], blocks: list[DocumentBlock]) -> None:
    profiles = _table_profiles(blocks)
    if profiles:
        plan["table_profiles"] = profiles
    plan["document_profile"] = _document_profile(blocks)


def fallback_plan(
    file_name: str, blocks: list[DocumentBlock] | None = None
) -> dict[str, Any]:
    ext = _ext(file_name)
    block_list = blocks or []
    chunk_size = max(200, min(int(settings.kb_chunk_size), 2000))
    overlap = max(0, min(int(settings.kb_chunk_overlap), chunk_size - 1, 500))
    strategy = _default_strategy(ext, block_list)
    reasons = {
        STRATEGY_TABLE_RECORD: "表格默认按记录逐条切片，优先保证独立记录不被合并",
        STRATEGY_SECTION: "检测到标题层级，按章节切片并保留章节路径",
        STRATEGY_PAGE: "未检测到标题，PDF 按页切片",
        STRATEGY_PARAGRAPH: "未检测到标题，按段落聚合并保留段落边界",
        STRATEGY_FIXED: "结构不明显，使用固定字符窗口切片",
    }
    plan = {
        "strategy": strategy,
        "chunk_size": chunk_size,
        "overlap": 0 if strategy in TABLE_STRATEGIES else overlap,
        "pages_per_chunk": 1,
        "rows_per_chunk": 1,
        "include_header": True,
        "reason": reasons.get(strategy, "使用固定字符窗口切片"),
    }
    plan.update({"source": "fallback", "model": "", "version": PLAN_VERSION})
    if blocks is not None:
        _attach_profiles(plan, blocks)
    return plan


def _clamp_int(value: Any, *, minimum: int, maximum: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def normalize_plan(
    raw: dict[str, Any],
    file_name: str,
    blocks: list[DocumentBlock] | None = None,
) -> dict[str, Any]:
    ext = _ext(file_name)
    block_list = blocks or []
    default_strategy = _default_strategy(ext, block_list)
    strategy = str(raw.get("strategy") or "").strip()
    if strategy not in STRATEGIES:
        strategy = default_strategy
    if ext in TABLE_ONLY_EXTENSIONS and strategy not in TABLE_STRATEGIES:
        strategy = STRATEGY_TABLE_RECORD
    if ext in MIXED_TABLE_EXTENSIONS:
        allowed = {STRATEGY_SECTION, STRATEGY_PARAGRAPH, STRATEGY_FIXED, *TABLE_STRATEGIES}
        if strategy not in allowed:
            strategy = default_strategy
    if ext in PAGE_EXTENSIONS:
        allowed = {STRATEGY_SECTION, STRATEGY_PAGE, STRATEGY_PARAGRAPH, STRATEGY_FIXED}
        if strategy not in allowed:
            strategy = default_strategy
    if ext in TEXT_EXTENSIONS:
        allowed = {STRATEGY_SECTION, STRATEGY_PARAGRAPH, STRATEGY_FIXED}
        if strategy not in allowed:
            strategy = default_strategy
    if ext not in (
        TABLE_ONLY_EXTENSIONS | MIXED_TABLE_EXTENSIONS | PAGE_EXTENSIONS | TEXT_EXTENSIONS
    ):
        if strategy in TABLE_STRATEGIES:
            strategy = STRATEGY_FIXED
    chunk_size = _clamp_int(
        raw.get("chunk_size"),
        minimum=200,
        maximum=2000,
        default=max(200, min(int(settings.kb_chunk_size), 2000)),
    )
    overlap = _clamp_int(
        raw.get("overlap"),
        minimum=0,
        maximum=min(500, chunk_size - 1),
        default=max(0, min(int(settings.kb_chunk_overlap), 500, chunk_size - 1)),
    )
    plan = {
        "strategy": strategy,
        "chunk_size": chunk_size,
        "overlap": overlap,
        "pages_per_chunk": _clamp_int(
            raw.get("pages_per_chunk"), minimum=1, maximum=5, default=1
        ),
        "rows_per_chunk": _clamp_int(
            raw.get("rows_per_chunk"), minimum=1, maximum=20, default=1
        ),
        "include_header": bool(raw.get("include_header", True)),
        "reason": str(raw.get("reason") or "")[:200],
        "source": str(raw.get("source") or "llm"),
        "model": str(raw.get("model") or ""),
        "version": PLAN_VERSION,
    }
    if blocks is not None:
        _attach_profiles(plan, blocks)
    return plan


def _short(value: str, limit: int = 80) -> str:
    return value if len(value) <= limit else f"{value[:limit]}…"


def _describe_blocks(file_name: str, blocks: list[DocumentBlock]) -> str:
    ext = _ext(file_name)
    headings = [block for block in blocks if block.kind == "heading"]
    paragraphs = [block for block in blocks if block.kind == "paragraph"]
    code_blocks = [block for block in blocks if block.kind == "code"]
    tables = [block for block in blocks if block.kind == "table"]
    pages = max((block.page for block in blocks), default=0)
    total_chars = sum(
        len(block.text) + sum(len("\t".join(row)) for row in block.rows) for block in blocks
    )
    lines = [
        f"文件名：{file_name}",
        f"文件类型：{ext}",
        f"总块数：{len(blocks)}；标题：{len(headings)}；段落：{len(paragraphs)}；"
        f"代码块：{len(code_blocks)}；表格：{len(tables)}；页数：{pages}；总字符：{total_chars}",
        f"建议策略：{_default_strategy(ext, blocks)}",
    ]
    if headings:
        lines.append("标题大纲：")
        for block in headings[:25]:
            indent = "  " * max(0, block.level - 1)
            page_label = f"（第{block.page}页）" if block.page else ""
            lines.append(f"  {indent}- {_short(block.text, 80)}{page_label}")
    for block in tables[:8]:
        profile = analyze_table(block)
        label = f"sheet={block.sheet}" if block.sheet else "表格"
        lines.append(
            f"- {label}：表头={_short(' | '.join(block.header), 160)}；"
            f"数据行={len(block.rows)}；主键列={profile.key_column}；"
            f"主键唯一率={profile.key_unique_ratio:.0%}；问题列={profile.question_column}；"
            f"判定={'独立记录' if profile.record_like else '普通表格'}；"
            f"建议策略={STRATEGY_TABLE_RECORD if profile.record_like else STRATEGY_TABLE_ROWS}"
        )
        for row in block.rows[:2]:
            lines.append(f"  样例行：{_short(' | '.join(row), 200)}")
    for block in code_blocks[:3]:
        lines.append(
            f"- 代码块：语言={block.language or '未知'}；字符={len(block.text)}；"
            f"示例：{_short(block.text, 160)}"
        )
    for block in paragraphs[:3]:
        lines.append(f"- 段落：{len(block.text)} 字；示例：{_short(block.text, 240)}")
    if pages and not headings:
        first = next((block for block in blocks if block.text), None)
        if first is not None:
            lines.append(f"- 首页示例：{_short(first.text, 300)}")
    if sum(len(line) for line in lines) >= settings.kb_plan_max_input_chars:
        return "\n".join(lines)[: settings.kb_plan_max_input_chars]
    return "\n".join(lines)[: settings.kb_plan_max_input_chars]


def _extract_json(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        raise ValueError("模型没有返回 JSON 对象")
    payload = json.loads(match.group(0))
    if not isinstance(payload, dict):
        raise ValueError("模型返回的 JSON 不是对象")
    return payload


async def plan_chunks(
    file_name: str,
    blocks: list[DocumentBlock],
    *,
    model: Any,
    model_name: str,
) -> tuple[dict[str, Any], str]:
    """Return ``(plan, error)``; any failure yields a persisted fallback plan."""
    try:
        response = await model.ainvoke(
            [
                SystemMessage(content=PLAN_PROMPT),
                HumanMessage(content=_describe_blocks(file_name, blocks)),
            ]
        )
        content = getattr(response, "content", response)
        if not isinstance(content, str):
            content = str(content)
        plan = normalize_plan(_extract_json(content), file_name, blocks)
        plan["source"] = "llm"
        plan["model"] = model_name
        return plan, ""
    except Exception as exc:  # noqa: BLE001 - planning must never block ingestion
        logger.warning("[kb] chunk plan failed file={} err={}", file_name, str(exc)[:200])
        plan = fallback_plan(file_name, blocks)
        plan["model"] = model_name
        return plan, redact_secret_text(str(exc))[:500]


def _window(text: str, size: int, overlap: int) -> list[str]:
    from app.services.knowledge import chunk_text

    return chunk_text(text, size=size, overlap=overlap)


def _record_groups(block: DocumentBlock, profile: TableProfile) -> list[list[list[str]]]:
    """Group continuation rows (empty key and no question) into the previous record."""
    groups: list[list[list[str]]] = []
    current: list[list[str]] = []
    for row in block.rows:
        key = (
            row[profile.key_column]
            if profile.key_column is not None and profile.key_column < len(row)
            else ""
        )
        question = (
            row[profile.question_column]
            if profile.question_column is not None and profile.question_column < len(row)
            else ""
        )
        is_continuation = bool(current) and not key.strip() and not question.strip()
        if is_continuation:
            current.append(row)
        else:
            if current:
                groups.append(current)
            current = [row]
    if current:
        groups.append(current)
    return groups


def _table_chunks(
    block: DocumentBlock, plan: dict[str, Any], section_label: str = ""
) -> list[str]:
    if not block.rows:
        return []
    size = int(plan["chunk_size"])
    overlap = int(plan["overlap"])
    profile = analyze_table(block)
    plan_strategy = str(plan.get("strategy") or "")
    if profile.record_like:
        strategy = STRATEGY_TABLE_RECORD
    elif plan.get("source") == "fallback":
        strategy = STRATEGY_TABLE_ROWS
    elif plan_strategy in TABLE_STRATEGIES:
        strategy = plan_strategy
    else:
        strategy = STRATEGY_TABLE_ROWS

    prefix_parts: list[str] = []
    if section_label:
        prefix_parts.append(f"[章节: {section_label}]")
    if block.sheet:
        prefix_parts.append(f"[sheet: {block.sheet}]")
    if plan.get("include_header", True) and block.header:
        prefix_parts.append("\t".join(block.header))
    prefix = "\n".join(prefix_parts)

    def render(rows: list[list[str]]) -> str:
        body = "\n".join("\t".join(row) for row in rows)
        return f"{prefix}\n{body}" if prefix else body

    width = max([len(block.header)] + [len(row) for row in block.rows])
    whole_table = render(block.rows)
    if (
        profile.question_column is None
        and len(block.rows) <= 6
        and width <= 8
        and len(whole_table) <= size
    ):
        return [whole_table.strip()]

    if strategy == STRATEGY_TABLE_ROW:
        groups = [[row] for row in block.rows]
    elif strategy == STRATEGY_TABLE_RECORD:
        groups = _record_groups(block, profile)
    else:
        rows_per_chunk = max(1, int(plan.get("rows_per_chunk") or 1))
        groups = [
            block.rows[start : start + rows_per_chunk]
            for start in range(0, len(block.rows), rows_per_chunk)
        ]

    chunks: list[str] = []
    for group in groups:
        content = render(group)
        if len(content) <= size:
            chunks.append(content)
            continue
        if strategy == STRATEGY_TABLE_ROWS and len(group) > 1:
            for row in group:
                row_content = render([row])
                if len(row_content) <= size:
                    chunks.append(row_content)
                else:
                    body = "\t".join(row)
                    chunks.extend(
                        f"{prefix}\n{piece}" if prefix else piece
                        for piece in _window(body, size, overlap)
                    )
            continue
        body = "\n".join("\t".join(row) for row in group)
        chunks.extend(
            f"{prefix}\n{piece}" if prefix else piece
            for piece in _window(body, size, overlap)
        )
    return [chunk.strip() for chunk in chunks if chunk.strip()]


def _section_label(stack: list[tuple[int, str]]) -> str:
    return " > ".join(text for _, text in stack)


def _chunk_prefix(section_label: str, page: int) -> str:
    parts: list[str] = []
    if section_label:
        parts.append(f"[章节: {section_label}]")
    if page:
        parts.append(f"[第{page}页]")
    return "\n".join(parts)


def _join_sentences(left: str, right: str) -> str:
    if not left:
        return right
    return f"{left} {right}" if _needs_space(left[-1], right[0]) else f"{left}{right}"


_CLAUSE_HARD = "。！？!?；;\n"
_CLAUSE_SOFT = "，、：:,"


def _clause_window(text: str, size: int, overlap: int) -> list[str]:
    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(start + size, length)
        if end < length:
            window = text[start:end]
            cut = max(window.rfind(ch) for ch in _CLAUSE_HARD)
            if cut < int(size * 0.6):
                cut = max(window.rfind(ch) for ch in _CLAUSE_SOFT)
            if cut >= int(size * 0.6):
                end = start + cut + 1
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


def _split_long_text(text: str, size: int, overlap: int) -> list[str]:
    if len(text) <= size:
        return [text]
    parts = [
        part.strip()
        for part in re.split(r"(?<=[。！？!?；;])\s*|\n{2,}", text)
        if part.strip()
    ]
    if not parts:
        return _window(text, size, overlap)
    chunks: list[str] = []
    buffer = ""
    for part in parts:
        if len(part) > size:
            if buffer:
                chunks.append(buffer)
                buffer = ""
            chunks.extend(_clause_window(part, size, overlap))
            continue
        candidate = _join_sentences(buffer, part)
        if buffer and len(candidate) > size:
            chunks.append(buffer)
            buffer = part
        else:
            buffer = candidate
    if buffer:
        chunks.append(buffer)
    return chunks or _window(text, size, overlap)


def _format_code_body(block: DocumentBlock, body: str) -> str:
    if block.fenced:
        language = block.language.strip()
        return f"```{language}\n{body}\n```"
    return f"[代码]\n{body}"


def _render_code(block: DocumentBlock) -> str:
    body = block.text.strip("\n")
    if not body:
        return ""
    return _format_code_body(block, body)


def _code_chunks(block: DocumentBlock, prefix: str, size: int) -> list[str]:
    rendered = _render_code(block)
    if not rendered:
        return []
    if len(prefix) + len(rendered) + 1 <= size:
        return [f"{prefix}\n{rendered}" if prefix else rendered]
    effective_size = max(80, size - len(prefix) - 8)
    lines = block.text.strip("\n").splitlines() or [block.text]
    chunks: list[str] = []
    buffer: list[str] = []

    def render_buffer() -> str:
        body = "\n".join(buffer).strip("\n")
        return _format_code_body(block, body)

    def flush() -> None:
        if not buffer:
            return
        content = render_buffer()
        chunks.append(f"{prefix}\n{content}" if prefix else content)
        buffer.clear()

    for line in lines:
        if len(line) > effective_size:
            flush()
            for piece in _window(line, effective_size, 0):
                content = _format_code_body(block, piece)
                chunks.append(f"{prefix}\n{content}" if prefix else content)
            continue
        buffer.append(line)
        if len(render_buffer()) >= effective_size:
            flush()
    flush()
    return [chunk for chunk in chunks if chunk.strip()]


def _fixed_chunks(blocks: list[DocumentBlock], plan: dict[str, Any]) -> list[str]:
    size = int(plan["chunk_size"])
    overlap = int(plan["overlap"])
    chunks: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if not buffer:
            return
        chunks.extend(_window("\n\n".join(buffer), size, overlap))
        buffer.clear()

    for block in blocks:
        if block.kind == "table":
            flush()
            chunks.extend(_table_chunks(block, plan))
        elif block.kind == "code":
            flush()
            chunks.extend(_code_chunks(block, "", size))
        elif block.kind == "heading":
            buffer.append(block.text)
        elif block.text.strip():
            buffer.append(block.text.strip())
    flush()
    return [chunk.strip() for chunk in chunks if chunk.strip()]


def _coalesce_code_blocks(blocks: list[DocumentBlock]) -> list[DocumentBlock]:
    merged: list[DocumentBlock] = []
    for block in blocks:
        if (
            block.kind == "code"
            and merged
            and merged[-1].kind == "code"
            and merged[-1].page == block.page
        ):
            previous = merged[-1]
            merged[-1] = DocumentBlock(
                kind="code",
                text=f"{previous.text}\n{block.text}".strip("\n"),
                language=previous.language or block.language,
                fenced=previous.fenced or block.fenced,
                page=previous.page,
            )
        else:
            merged.append(block)
    return merged


MIN_CHUNK_CHARS = 100
_PREFIX_LINE = re.compile(r"^\[(章节: .+|第\d+页|sheet: .+)\]$")


def _chunk_prefix_of(chunk: str) -> str:
    parts = []
    for ln in chunk.splitlines():
        if _PREFIX_LINE.match(ln.strip()):
            parts.append(ln.strip())
        else:
            break
    return "\n".join(parts)


def _chunk_body(chunk: str) -> str:
    lines = chunk.splitlines()
    i = 0
    while i < len(lines) and _PREFIX_LINE.match(lines[i].strip()):
        i += 1
    return "\n".join(lines[i:]).strip()


def _is_atomic_chunk(chunk: str) -> bool:
    if "```" in chunk:
        return True
    lines = [ln for ln in chunk.splitlines() if ln.strip()]
    return sum(1 for ln in lines if "\t" in ln or ln.count("|") >= 2) >= 2


def _postprocess_chunks(chunks: list[str], size: int) -> list[str]:
    bodies = [_chunk_body(c) for c in chunks]
    freq = Counter(b for b in bodies if 0 < len(b) <= 30 and "\n" not in b)
    items = [
        c
        for c, b in zip(chunks, bodies)
        if not (len(b) <= 30 and "\n" not in b and freq[b] >= 3 and not _is_atomic_chunk(c))
    ]
    cap = int(size * 1.25)
    out: list[str] = []
    i = 0
    while i < len(items):
        cur = items[i]
        if len(cur) < MIN_CHUNK_CHARS and not _is_atomic_chunk(cur):
            pref = _chunk_prefix_of(cur)
            if out and _chunk_prefix_of(out[-1]) == pref and len(out[-1]) + 1 + len(cur) <= cap:
                out[-1] = out[-1] + "\n" + cur
                i += 1
                continue
            if (
                i + 1 < len(items)
                and _chunk_prefix_of(items[i + 1]) == pref
                and len(cur) + 1 + len(items[i + 1]) <= cap
            ):
                items[i + 1] = cur + "\n" + items[i + 1]
                i += 1
                continue
        out.append(cur)
        i += 1
    return out


def materialize_chunks(blocks: list[DocumentBlock], plan: dict[str, Any]) -> list[str]:
    blocks = _coalesce_code_blocks(blocks)
    strategy = str(plan.get("strategy") or "")
    if strategy == STRATEGY_FIXED:
        return _fixed_chunks(blocks, plan)

    size = int(plan["chunk_size"])
    overlap = int(plan["overlap"])
    chunks: list[str] = []
    heading_stack: list[tuple[int, str]] = []
    buffer_texts: list[str] = []
    buffer_section = ""
    buffer_page = 0

    def flush() -> None:
        nonlocal buffer_section, buffer_page
        if not buffer_texts:
            return
        text = "\n\n".join(buffer_texts)
        prefix = _chunk_prefix(buffer_section, buffer_page)
        effective_size = max(120, size - len(prefix) - 1) if prefix else size
        for piece in _split_long_text(text, effective_size, overlap):
            chunks.append(f"{prefix}\n{piece}".strip() if prefix else piece)
        buffer_texts.clear()
        buffer_section = ""
        buffer_page = 0

    for block in blocks:
        if block.kind == "heading":
            flush()
            level = max(1, int(block.level or 1))
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, block.text))
            continue
        section = _section_label(heading_stack)
        if block.kind == "table":
            flush()
            chunks.extend(_table_chunks(block, plan, section))
            continue
        if block.kind == "code":
            flush()
            prefix = _chunk_prefix(section, block.page)
            chunks.extend(_code_chunks(block, prefix, size))
            continue
        text = block.text.strip()
        if not text:
            continue
        if block.page and buffer_page and block.page != buffer_page:
            flush()
        if buffer_texts and section != buffer_section:
            flush()
        if not buffer_texts:
            buffer_section = section
            buffer_page = block.page
        candidate = "\n\n".join(buffer_texts + [text])
        if buffer_texts and len(candidate) > size:
            flush()
            buffer_section = section
            buffer_page = block.page
        buffer_texts.append(text)
        if len("\n\n".join(buffer_texts)) >= size:
            flush()
    flush()
    return _postprocess_chunks([c.strip() for c in chunks if c.strip()], size)
