"""
crie_document_parser.py: Универсальный парсер входящих документов для ФБУН ЦНИИ Эпидемиологии.
Позволяет агенту принимать любые документы (DOCX, PDF, XLSX, TXT), извлекать текст и таблицы.
"""

import os
from typing import Dict, Any, Tuple


def parse_document_bytes(filename: str, content_bytes: bytes) -> Tuple[str, str]:
    """
    Извлекает текст и формирует краткую сводку по документу.
    Возвращает (extracted_text, summary).
    """
    ext = os.path.splitext(filename)[1].lower()
    text = ""

    if ext in (".docx", ".doc"):
        try:
            import io
            import docx
            doc = docx.Document(io.BytesIO(content_bytes))
            paras = [p.text for p in doc.paragraphs if p.text.strip()]
            
            # Извлекаем также таблицы
            table_texts = []
            for t in doc.tables:
                for row in t.rows:
                    row_cells = [c.text.strip() for c in row.cells]
                    table_texts.append(" | ".join(row_cells))
            
            all_parts = paras + table_texts
            text = "\n".join(all_parts)
            summary = f"Документ Word (.docx): {len(paras)} абзацев, {len(doc.tables)} таблиц, {len(text)} символов."
        except Exception as e:
            text = f"[Ошибка парсинга DOCX: {e}]"
            summary = "Ошибка чтения документа Word"

    elif ext == ".pdf":
        try:
            import io
            import pypdf
            reader = pypdf.PdfReader(io.BytesIO(content_bytes))
            pages = []
            for idx, p in enumerate(reader.pages):
                extracted = p.extract_text() or ""
                pages.append(f"--- Страница {idx+1} ---\n{extracted}")
            text = "\n".join(pages)
            summary = f"Документ PDF: {len(reader.pages)} страниц, {len(text)} символов."
        except Exception as e:
            text = f"[Ошибка чтения PDF: {e}]"
            summary = "PDF документ (текст частично недоступен)"

    elif ext in (".xlsx", ".xls"):
        try:
            import io
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(content_bytes), data_only=True)
            sheet_texts = []
            for sheetname in wb.sheetnames:
                sheet = wb[sheetname]
                sheet_lines = [f"=== Лист: {sheetname} ==="]
                for row in sheet.iter_rows(values_only=True):
                    row_str = [str(v) if v is not None else "" for v in row]
                    if any(row_str):
                        sheet_lines.append(" | ".join(row_str))
                sheet_texts.append("\n".join(sheet_lines))
            text = "\n\n".join(sheet_texts)
            summary = f"Таблица Excel (.xlsx): {len(wb.sheetnames)} листов, {len(text)} символов."
        except Exception as e:
            text = f"[Ошибка чтения Excel: {e}]"
            summary = "Таблица Excel"

    else:
        # Текстовый файл
        try:
            text = content_bytes.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = content_bytes.decode("cp1251")
            except Exception:
                text = content_bytes.decode("utf-8", errors="ignore")
        summary = f"Текстовый документ: {len(text.splitlines())} строк, {len(text)} символов."

    return text, summary
