"""
crie_persistent_memory.py: Долговременная семантическая память и полный аудит диалогов.
Сохраняет:
1. Факты и правила института (никогда не забывает);
2. Загруженные документы (DOCX, PDF, XLSX, TXT);
3. Полный журнал ВСЕХ диалогов с мыслями, действиями и аналитикой замечаний.
"""

import sqlite3
import os
import json
import time
from typing import Dict, List, Any, Optional

DB_PATH = os.path.join(os.path.dirname(__file__), "data", "agent_memory.sqlite")


def init_db(db_path: str = DB_PATH) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        
        # 1. Таблица фактов института (коечный фонд, базы, наставники, квоты)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS institute_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                entity TEXT NOT NULL,
                property TEXT NOT NULL,
                value TEXT NOT NULL,
                confidence REAL DEFAULT 1.0,
                learned_from TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # 2. Таблица нормативных правил и регламентов института
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS custom_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_name TEXT UNIQUE NOT NULL,
                rule_text TEXT NOT NULL,
                authority TEXT DEFAULT 'Ученый совет ЦНИИЭ',
                is_active INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # 3. Таблица загруженных пользователем документов
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS uploaded_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_size INTEGER,
                summary TEXT,
                extracted_text TEXT,
                session_id TEXT,
                content_sha256 TEXT,
                uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        existing_cols = {r[1] for r in cursor.execute("PRAGMA table_info(uploaded_documents)").fetchall()}
        if "content_sha256" not in existing_cols:
            cursor.execute("ALTER TABLE uploaded_documents ADD COLUMN content_sha256 TEXT")

        # 4. ПОЛНЫЙ АУДИТ ДИАЛОГОВ (Обязательное сохранение и анализ всех сессий)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS conversation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                user_message TEXT NOT NULL,
                thought_process TEXT,
                agent_answer TEXT NOT NULL,
                action_type TEXT,
                doc_url TEXT,
                category TEXT,
                is_correction INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        conn.commit()


def memorize_fact(category: str, entity: str, prop: str, value: str, source: str = "Пользователь в диалоге", db_path: str = DB_PATH) -> int:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM institute_facts WHERE category = ? AND entity = ? AND property = ?", (category, entity, prop))
        cursor.execute("""
            INSERT INTO institute_facts (category, entity, property, value, learned_from)
            VALUES (?, ?, ?, ?, ?)
        """, (category, entity, prop, value, source))
        conn.commit()
        return cursor.lastrowid


def get_all_facts(db_path: str = DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM institute_facts ORDER BY category, entity")
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def get_facts_context_text(db_path: str = DB_PATH) -> str:
    facts = get_all_facts(db_path)
    if not facts:
        return (
            "• Клиническая база ординатуры по эпидемиологии: ИКБ № 2 (120 коек), ДГКБ св. Владимира (80 коек)\n"
            "• Клиническая база по инфекционным болезням: ИКБ № 1 (150 коек)\n"
            "• Количество аккредитованных врачей-наставников: 14 чел.\n"
            "• Норматив педагогической нагрузки кафедры: 750–900 ч/год на ставку\n"
            "• Базовые КЦП 2026 г.: Педиатрия — 7, Инфекции — 7, Эпидемиология — 12, Аспирантура — 4 и 4"
        )
    lines = []
    for f in facts:
        lines.append(f"• [{f['category']}] {f['entity']} → {f['property']}: {f['value']}")
    return "\n".join(lines)


def memorize_rule(rule_name: str, rule_text: str, authority: str = "Ученый совет ЦНИИЭ", db_path: str = DB_PATH) -> int:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO custom_rules (rule_name, rule_text, authority)
            VALUES (?, ?, ?)
            ON CONFLICT(rule_name) DO UPDATE SET rule_text=excluded.rule_text, authority=excluded.authority
        """, (rule_name, rule_text, authority))
        conn.commit()
        return cursor.lastrowid


def get_all_rules(db_path: str = DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM custom_rules WHERE is_active = 1 ORDER BY id DESC")
        return [dict(r) for r in cursor.fetchall()]


def register_uploaded_doc(filename: str, file_type: str, file_size: int, text: str, summary: str = "", session_id: str = "", content_sha256: str = "", db_path: str = DB_PATH) -> int:
    doc_id, _ = register_uploaded_doc_dedup(
        filename=filename,
        file_type=file_type,
        file_size=file_size,
        text=text,
        summary=summary,
        session_id=session_id,
        content_sha256=content_sha256,
        db_path=db_path,
    )
    return doc_id


def register_uploaded_doc_dedup(filename: str, file_type: str, file_size: int, text: str, summary: str = "", session_id: str = "", content_sha256: str = "", db_path: str = DB_PATH):
    """Register uploaded document with SHA-256 / filename+size deduplication. Returns (doc_id, deduplicated)."""
    import hashlib
    init_db(db_path)
    sha = content_sha256 or hashlib.sha256((text or "").encode("utf-8", errors="ignore")).hexdigest()
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT id FROM uploaded_documents WHERE content_sha256 = ? OR (filename = ? AND file_size = ?) ORDER BY id ASC LIMIT 1",
            (sha, filename, file_size),
        ).fetchone()
        if row:
            existing_id = int(row[0])
            cursor.execute(
                "UPDATE uploaded_documents SET content_sha256 = COALESCE(NULLIF(content_sha256, ''), ?) WHERE id = ?",
                (sha, existing_id),
            )
            conn.commit()
            return existing_id, True
        cursor.execute("""
            INSERT INTO uploaded_documents (filename, file_type, file_size, summary, extracted_text, session_id, content_sha256)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (filename, file_type, file_size, summary, text, session_id, sha))
        conn.commit()
        return cursor.lastrowid, False


def get_uploaded_docs(limit: int = 20, db_path: str = DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT id, filename, file_type, file_size, summary, uploaded_at FROM uploaded_documents ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in cursor.fetchall()]


def log_conversation_turn(
    user_message: str,
    thought_process: str,
    agent_answer: str,
    action_type: str = "consultation",
    doc_url: Optional[str] = None,
    session_id: Optional[str] = None,
    category: str = "Общий диалог",
    is_correction: int = 0,
    db_path: str = DB_PATH
) -> int:
    """Сохраняет каждый диалоговый шаг в постоянную базу для аудита и обучения."""
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO conversation_logs (
                session_id, user_message, thought_process, agent_answer,
                action_type, doc_url, category, is_correction
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (session_id or "default_session", user_message, thought_process, agent_answer, action_type, doc_url, category, is_correction))
        conn.commit()
        return cursor.lastrowid


def get_conversation_history(session_id: Optional[str] = None, limit: int = 50, db_path: str = DB_PATH) -> List[Dict[str, Any]]:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        if session_id:
            cursor.execute("SELECT * FROM conversation_logs WHERE session_id = ? ORDER BY id DESC LIMIT ?", (session_id, limit))
        else:
            cursor.execute("SELECT * FROM conversation_logs ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in cursor.fetchall()]


def get_conversation_analytics(db_path: str = DB_PATH) -> Dict[str, Any]:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT count(*) FROM conversation_logs")
        total_dialogues = cursor.fetchone()[0]
        cursor.execute("SELECT count(*) FROM conversation_logs WHERE is_correction = 1")
        total_corrections = cursor.fetchone()[0]
        cursor.execute("SELECT count(*) FROM uploaded_documents")
        total_uploads = cursor.fetchone()[0]
        cursor.execute("SELECT action_type, count(*) FROM conversation_logs GROUP BY action_type")
        action_breakdown = dict(cursor.fetchall())
        return {
            "total_dialogues": total_dialogues,
            "total_corrections": total_corrections,
            "total_uploaded_docs": total_uploads,
            "action_breakdown": action_breakdown
        }

def get_uploaded_docs_context(session_id: Optional[str] = None, limit: int = 12, max_chars: int = 18000, db_path: str = DB_PATH) -> str:
    """Return deduplicated extracted text of uploaded institutional documents for LLM context."""
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        if session_id:
            rows = cur.execute(
                """SELECT id, filename, file_type, extracted_text, uploaded_at
                   FROM uploaded_documents
                   ORDER BY CASE WHEN session_id = ? THEN 0 ELSE 1 END, id DESC
                   LIMIT ?""",
                (session_id, limit * 2),
            ).fetchall()
        else:
            rows = cur.execute(
                "SELECT id, filename, file_type, extracted_text, uploaded_at FROM uploaded_documents ORDER BY id DESC LIMIT ?",
                (limit * 2,),
            ).fetchall()
    seen = set()
    parts = []
    total = 0
    for r in rows:
        fn = r["filename"]
        if fn in seen:
            continue
        seen.add(fn)
        txt = (r["extracted_text"] or "").strip()
        if not txt:
            continue
        chunk = "### Документ: " + str(fn) + " (загружен " + str(r["uploaded_at"]) + ")\n" + txt[:2500]
        if total + len(chunk) > max_chars:
            break
        parts.append(chunk)
        total += len(chunk)
        if len(parts) >= limit:
            break
    return "\n\n".join(parts)
