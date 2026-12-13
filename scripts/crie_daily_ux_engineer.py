#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CRIE Autonomous Dialogue & UX Analyzer (Closed-Loop Kaizen Pipeline for knowledge-base-crie).

Runs every 2 hours (via systemd timer `crie-dialogue-analyzer.timer`) with ZERO token spend when idle:
1. Scans new real user dialogues in data/agent_memory.sqlite (conversation_logs) since last watermark.
   NOTE: All user needs, friction, and feature requests come organically from the SINGLE chat window
   (never from separate feedback buttons or modals).
2. Filters out trivial technical probes (pwd, test, ping, smoke_check); if no new real user
   activity exists -> exits immediately (0 tokens).
3. Analyzes dialogues using primary AGY (`remotecli10`) with automatic failover to DeepSeek API
   (`deepseek-chat`) when primary hits HTTP 429 / quota / timeout — ensuring 24/7 autonomy.
4. Splits real user needs into TWO strictly isolated, non-overlapping channels:
   - backend_wishlists -> EneikProductionSys Factory API (POST /api/wishlist)
     HARD GUARD: strictly Java 21 / Spring Boot 3 (src/main/java/com/eneik/crie, pom.xml,
     SQLite data/agent_memory.sqlite, Maven tests). Any item mentioning *.py or HTML/Svelte
     is rejected before submission so Factory never receives poison SCOPE_INSUFFICIENT tasks.
   - ui_ux_signals -> Aesthetic Master (/opt/aesthetic-master/data/knowledge-base-crie/ux_signals.json)
     HARD GUARD: strictly rejects any proposal mentioning separate feedback buttons/modals.
     When new UI/UX signals are enqueued, immediately triggers `aesthetic-master-crie.service`
     asynchronously so the non-technical user gets UI improvements within minutes instead of 24h.
5. Deduplicates wishlists by content hash, retries Factory API with backoff, logs every cycle to
   docs/UX_IMPROVEMENTS_LOG.md, updates data/ux_engineer_state.json, and advances watermark safely.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

CRIE_DIR = "/opt/client-runtimes/knowledge-base-crie"
DB_PATH = os.path.join(CRIE_DIR, "data", "agent_memory.sqlite")
STATE_PATH = os.path.join(CRIE_DIR, "data", "ux_engineer_state.json")
LOG_MD_PATH = os.path.join(CRIE_DIR, "docs", "UX_IMPROVEMENTS_LOG.md")
AESTHETIC_UX_SIGNALS_PATH = "/opt/aesthetic-master/data/knowledge-base-crie/ux_signals.json"

FACTORY_API_URL = "http://127.0.0.1:8080/api/wishlist"
CRIE_PROJECT_ID = "d64a3b6b-667e-4cda-aa69-8a7bf42b890f"

WORKER_USER = "remotecli10"
MODEL_NAME = os.environ.get("CRIE_ANALYZER_AGY_MODEL", "gemini-4-hydrogen-medium")
DEEPSEEK_API_URL = os.environ.get("DEEPSEEK_API_URL", "https://api.deepseek.com/chat/completions")
DEEPSEEK_MODEL = os.environ.get("CRIE_ANALYZER_DEEPSEEK_MODEL", "deepseek-flash")

import sys
sys.path.insert(0, "/opt/EneikProductionSys/scripts")
try:
    import eneik_budget_guard as budget_guard
except Exception:
    budget_guard = None

IGNORE_EXACT = {"pwd", "run cmd pwd", "ping", "test", "тест", "привет", "hi", "hello"}
IGNORE_SESSIONS = {"smoke_check", "pipeline_smoke_test", "canary_probe"}

FRICTION_KEYWORDS = [
    "ерунд", "ошибк", "не так", "неверн", "неправильн", "нет таких",
    "откуда они", "игнорирует", "не учитываешь", "корректиров", "кррреуиировка",
    "не прикрепл", "файл", "исправ", "почему", "как отправить", "как обновить",
    "как расширить", "актуализ", "добав", "сделай", "подготовь", "неудобн", "непонятн"
]

FORBIDDEN_FEEDBACK_UI_RE = re.compile(
    r"(кнопк[а-я\s]{0,20}обратн[а-я\s]{0,15}связ|модальн[а-я\s]{0,20}обратн|форм[а-я\s]{0,20}обратн|feedback\s*(button|modal|form)|сообщить об ошибке)",
    re.IGNORECASE,
)
FORBIDDEN_BACKEND_STACK_RE = re.compile(
    r"(\b[a-z0-9_]+\.py\b|\bpython\b|\bfastapi\b|\buvicorn\b|\bindex\.html\b|\bapp\.svelte\b|\bsvelte\b)",
    re.IGNORECASE,
)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_env_secret(key: str, default: str = "") -> str:
    if os.environ.get(key):
        return os.environ[key].strip()
    for candidate in (
        Path("/opt/EneikProductionSys/.env"),
        Path("/etc/systemd/system/crie-assistant.service"),
    ):
        if candidate.exists():
            try:
                text = candidate.read_text(encoding="utf-8", errors="ignore")
                m = re.search(rf"(?:^|Environment=){re.escape(key)}=([^\s\"']+)", text, re.MULTILINE)
                if m:
                    return m.group(1).strip()
            except OSError:
                pass
    return default


def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("submitted_wishlist_hashes", [])
                    return data
        except Exception:
            pass
    return {
        "last_conversation_id": 0,
        "last_feedback_id": 0,
        "last_run_utc": None,
        "last_provider": None,
        "submitted_wishlist_hashes": [],
    }


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="ux_engineer_state.", dir=os.path.dirname(STATE_PATH))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, STATE_PATH)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def is_trivial_probe(msg: str, session_id: str = "") -> bool:
    if (session_id or "").strip().lower() in IGNORE_SESSIONS:
        return True
    cleaned = re.sub(r"\s+", " ", (msg or "").strip().lower())
    if len(cleaned) < 5:
        return True
    if cleaned in IGNORE_EXACT:
        return True
    if cleaned.startswith("run cmd ") or cleaned.startswith("ls ") or cleaned.startswith("cat "):
        return True
    return False


def collect_signals(state: dict):
    last_conv_id = int(state.get("last_conversation_id", 0))
    dialogues = []
    max_conv_id = last_conv_id
    uploaded_summary = []

    if os.path.exists(DB_PATH):
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, session_id, user_message, agent_answer, action_type, is_correction, created_at
            FROM conversation_logs
            WHERE id > ?
            ORDER BY id ASC
            """,
            (last_conv_id,),
        )
        for cid, sid, umsg, aans, act, is_corr, ts in cur.fetchall():
            if cid > max_conv_id:
                max_conv_id = cid
            if is_trivial_probe(umsg, sid):
                continue
            u_low = (umsg or "").lower()
            a_low = (aans or "").lower()
            explicit_friction = (
                bool(is_corr)
                or any(kw in u_low for kw in FRICTION_KEYWORDS)
                or "файлы к текущей реплике не прикреплены" in a_low
                or "ошибка" in a_low
            )
            dialogues.append({
                "type": "dialogue_friction" if explicit_friction else "user_interaction",
                "id": cid,
                "time": ts,
                "user_message": (umsg or "")[:650],
                "agent_answer_excerpt": (aans or "")[:400],
            })

        cur.execute("SELECT id, filename, file_type, summary, uploaded_at FROM uploaded_documents ORDER BY id DESC LIMIT 15")
        for did, fname, ftype, summ, uts in cur.fetchall():
            uploaded_summary.append(f"- [{did}] {fname} ({ftype}, {uts}): {summ}")
        conn.close()

    return dialogues, uploaded_summary, max_conv_id


def build_analysis_prompt(dialogues: list, uploaded_summary: list) -> str:
    return (
        "CRITICAL: DO NOT CALL ANY TOOLS. Respond IMMEDIATELY with ONLY a valid JSON object.\n\n"
        "Ты — автономный продуктовый аналитик проекта «База знаний и ИИ-ассистент ФБУН ЦНИИ Эпидемиологии» (knowledge-base-crie).\n"
        "Конечный пользователь — НЕ программист (методист, врач, куратор ординатуры/аспирантуры).\n"
        "Он работает в ОДНОМ чистом окне чата, прикрепляет файлы и скачивает готовые документы — и должен постепенно получать всё более удобный и точный инструмент.\n\n"
        "СТРОГОЕ РАЗДЕЛЕНИЕ КАНАЛОВ (НАРУШЕНИЕ ЗАПРЕЩЕНО):\n"
        "1. `backend_wishlists` -> Фабрика EneikProductionSys (ТОЛЬКО Java 21 / Spring Boot 3 + SQLite `data/agent_memory.sqlite` + Maven-тесты).\n"
        "   - Целевые файлы: `pom.xml`, `src/main/java/com/eneik/crie/...`, `src/test/java/com/eneik/crie/...`.\n"
        "   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать Python-файлы (`*.py`), FastAPI, Uvicorn, `index.html` или Svelte!\n"
        "2. `ui_ux_signals` -> Aesthetic Master (прямой владелец `src/main/resources/static/index.html`).\n"
        "   - Все улучшения удобства интерфейса (ясность подсказок, устранение жаргона, отображение загруженных документов, таблиц, мобильной вёрстки) — строго сюда.\n"
        "   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО предлагать отдельные кнопки обратной связи, формы баг-репортов или модальные окна фидбэка — вся обратная связь извлекается автоматически из обычного диалога в одном окне чата.\n\n"
        "Загруженные пользователями документы в БД:\n"
        + ("\n".join(uploaded_summary) if uploaded_summary else "(нет)") + "\n\n"
        "Новые реальные диалоги пользователей:\n"
        + json.dumps(dialogues[-20:], ensure_ascii=False, indent=2) + "\n\n"
        "Верни строго валидный JSON без markdown-обёрток:\n"
        "{\n"
        '  "analysis_summary": "Краткое резюме потребностей и трения пользователя (2-4 предложения)",\n'
        '  "backend_wishlists": [\n'
        "    {\n"
        '      "title": "Короткое название улучшения Java-бэкенда (0-2 шт., только при реальной нужде)",\n'
        '      "root_cause": "Конкретная потребность из диалога",\n'
        '      "wishlist_content": "Самодостаточное задание для Java 21 / Spring Boot 3 (`src/main/java/com/eneik/crie/...`, SQLite `data/agent_memory.sqlite`, Maven JUnit тест). Без упоминания Python или HTML."\n'
        "    }\n"
        "  ],\n"
        '  "ui_ux_signals": [\n'
        "    {\n"
        '      "title": "Короткое UI/UX улучшение для одного окна чата (0-2 шт.)",\n'
        '      "detail": "Что именно улучшить в `src/main/resources/static/index.html` для неопытного пользователя простым русским языком, без кнопок обратной связи и техжаргона."\n'
        "    }\n"
        "  ]\n"
        "}\n"
    )


def extract_json_object(raw: str) -> dict:
    cleaned = (raw or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        raise RuntimeError(f"Could not parse JSON object from model output: {cleaned[:300]}")
    return json.loads(match.group(0))


def call_deepseek_analyzer(prompt: str) -> dict:
    api_key = read_env_secret("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured")
    payload = json.dumps({
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": "Respond strictly with a single valid JSON object. No markdown fences."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.15,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    req = urllib.request.Request(
        DEEPSEEK_API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tokens = int((data.get("usage") or {}).get("total_tokens", 0))
        if budget_guard:
            budget_guard.record_deepseek_usage(DEEPSEEK_MODEL, total_tokens=tokens, source="crie_analyzer")
        content = data["choices"][0]["message"]["content"]
        return extract_json_object(content)
    except urllib.error.HTTPError as he:
        err_body = ""
        try:
            err_body = he.read().decode("utf-8", errors="ignore")
        except Exception:
            pass
        if budget_guard and budget_guard.is_deepseek_balance_error(err_body, he.code):
            budget_guard.mark_deepseek_exhausted(f"CRIE HTTP {he.code}: {err_body[:140]}")
        raise RuntimeError(f"DeepSeek HTTP {he.code}: {err_body[:200]}") from he


def call_primary_with_fallback(dialogues: list, uploaded_summary: list) -> tuple[dict, str]:
    prompt = build_analysis_prompt(dialogues, uploaded_summary)

    # 2026-12-06 Operator directive: Gemini subscription PRIMARY -> DeepSeek RESERVE only.
    if "/opt/sovereign-ops" not in sys.path:
        sys.path.insert(0, "/opt/sovereign-ops")
    import llm_router

    res = llm_router.complete(
        prompt,
        source="crie_analyzer",
        tier="standard",
        json_mode=True,
        deepseek_models=["deepseek-v4-pro", DEEPSEEK_MODEL],
        max_tokens=4000,
        temperature=0.2,
        timeout_sec=180,
        deepseek_api_key=read_env_secret("DEEPSEEK_API_KEY"),
    )
    data = res.parsed_json if isinstance(res.parsed_json, dict) else extract_json_object(res.text)
    return data, f"{res.provider}:{res.model}"


def sanitize_backend_wishlists(items: list, known_hashes: set) -> list:
    clean = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        content = str(item.get("wishlist_content", "")).strip()
        if not title or not content:
            continue
        combined = f"{title}\n{content}"
        if FORBIDDEN_BACKEND_STACK_RE.search(combined):
            print(f"  [guard] Rejected non-Java backend wishlist '{title}' (Python/HTML/Svelte reference detected).")
            continue
        if FORBIDDEN_FEEDBACK_UI_RE.search(combined):
            print(f"  [guard] Rejected wishlist '{title}' (forbidden feedback button/modal reference).")
            continue
        h = hashlib.sha256(title.lower().encode("utf-8")).hexdigest()[:16]
        if h in known_hashes:
            print(f"  [dedup] Skipping already submitted wishlist '{title}'.")
            continue
        item["_hash"] = h
        clean.append(item)
    return clean[:3]


def sanitize_ui_signals(items: list) -> list:
    clean = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        detail = str(item.get("detail", "")).strip()
        if not title or not detail:
            continue
        if FORBIDDEN_FEEDBACK_UI_RE.search(f"{title}\n{detail}"):
            print(f"  [guard] Rejected UI signal '{title}' (forbidden feedback button/modal).")
            continue
        clean.append({"title": title, "detail": detail})
    return clean[:3]


def submit_wishlist_with_retry(content: str, retries: int = 3) -> dict:
    token = read_env_secret("ENEIK_SECURITY_API_KEY") or read_env_secret("ENEIK_API_KEY")
    if not token:
        raise RuntimeError("ENEIK_SECURITY_API_KEY not found in /opt/EneikProductionSys/.env")
    payload = {
        "projectId": CRIE_PROJECT_ID,
        "source": "client",
        "sourceRoleTag": "",
        "content": content,
    }
    last_err = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            FACTORY_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-API-Key": token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(5 * attempt)
    raise RuntimeError(f"Factory wishlist submission failed after {retries} attempts: {last_err}")


def enqueue_aesthetic_ux_signals(ui_items: list) -> int:
    if not ui_items:
        return 0
    existing = {}
    if os.path.exists(AESTHETIC_UX_SIGNALS_PATH):
        try:
            with open(AESTHETIC_UX_SIGNALS_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    current_items = existing.get("items") if existing.get("status") == "pending" and isinstance(existing.get("items"), list) else []
    known_titles = {str(x.get("title", "")).strip().lower() for x in current_items if isinstance(x, dict)}
    added = 0
    for item in ui_items:
        title = item["title"]
        detail = item["detail"]
        if title.lower() in known_titles:
            continue
        current_items.append({
            "title": title,
            "source": "crie_dialogue_analyzer",
            "detail": detail,
            "created_at": utcnow_iso(),
        })
        known_titles.add(title.lower())
        added += 1

    if added == 0:
        return 0

    payload = {
        "project_id": "knowledge-base-crie",
        "status": "pending",
        "updated_at": utcnow_iso(),
        "items": current_items[-6:],
        "applied_history": existing.get("applied_history", []) if isinstance(existing.get("applied_history"), list) else [],
    }
    os.makedirs(os.path.dirname(AESTHETIC_UX_SIGNALS_PATH), exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="ux_signals.", dir=os.path.dirname(AESTHETIC_UX_SIGNALS_PATH))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, AESTHETIC_UX_SIGNALS_PATH)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return added


def trigger_aesthetic_master_async() -> bool:
    """Wake Aesthetic Master immediately for knowledge-base-crie instead of waiting 24h."""
    unit = "aesthetic-master-crie.service"
    try:
        res = subprocess.run(["systemctl", "start", "--no-block", unit], capture_output=True, text=True, timeout=10)
        return res.returncode == 0
    except Exception:
        return False


def append_log(ts: str, provider: str, dlg_count: int, result: dict, submitted: list, ui_added: int, ui_triggered: bool) -> None:
    os.makedirs(os.path.dirname(LOG_MD_PATH), exist_ok=True)
    lines = [
        f"\n## [{ts}] Автономный анализ диалогов ({provider})\n",
        f"- Проанализировано реальных реплик: **{dlg_count}**\n",
        f"- **Диагноз:** {result.get('analysis_summary', '')}\n",
        f"- **Передано в Aesthetic Master (UI/UX):** {ui_added} (мгновенный запуск: {'да' if ui_triggered else 'нет'})\n",
        "- **Переданные Java-вишлисты в Фабрику (`knowledge-base-crie`):**\n",
    ]
    if not submitted:
        lines.append("  - *(новых бэкенд-вишлистов не потребовалось)*\n")
    for item, resp in submitted:
        wid = resp.get("id", "unknown") if isinstance(resp, dict) else str(resp)
        lines.append(f"  1. **{item.get('title')}** (`wishlist_id={wid}`)\n")
        lines.append(f"     - *Причина:* {item.get('root_cause')}\n")
        lines.append(f"     - *Задание Фабрике:* {item.get('wishlist_content')}\n")
    with open(LOG_MD_PATH, "a", encoding="utf-8") as f:
        f.writelines(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Do not POST wishlists, enqueue UI signals, or advance watermark")
    args = parser.parse_args()

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    state = load_state()
    dialogues, uploaded_summary, max_conv_id = collect_signals(state)

    print(f"[{ts}] Scanned CRIE dialogues: {len(dialogues)} real user messages (watermark {state.get('last_conversation_id', 0)} -> {max_conv_id}).")
    if not dialogues:
        print(f"[{ts}] No new real user dialogues. Exiting cleanly with 0 token spend.")
        if not args.dry_run:
            state["last_conversation_id"] = max_conv_id
            state["last_run_utc"] = ts
            save_state(state)
        return

    result, provider = call_primary_with_fallback(dialogues, uploaded_summary)
    known_hashes = set(state.get("submitted_wishlist_hashes", []))
    backend_items = sanitize_backend_wishlists(result.get("backend_wishlists", []), known_hashes)
    ui_items = sanitize_ui_signals(result.get("ui_ux_signals", []))
    print(f"[{ts}] Provider={provider}: synthesized {len(backend_items)} Java backend wishlists and {len(ui_items)} UI/UX signals.")

    submitted = []
    submitted_hashes = list(state.get("submitted_wishlist_hashes", []))
    for item in backend_items:
        content = f"[Java 21 Spring Boot 3 Backend | {item.get('title', 'CRIE Improvement')}] {item.get('wishlist_content', '')}"
        if args.dry_run:
            submitted.append((item, {"id": "DRY_RUN"}))
        else:
            try:
                resp = submit_wishlist_with_retry(content)
                submitted.append((item, resp))
                submitted_hashes.append(item["_hash"])
                print(f"  -> Submitted Factory wishlist: {item.get('title')} (id={resp.get('id')})")
            except Exception as exc:
                print(f"  [warn] Could not submit wishlist '{item.get('title')}': {exc}")

    ui_added = 0
    ui_triggered = False
    if ui_items:
        if args.dry_run:
            ui_added = len(ui_items)
        else:
            ui_added = enqueue_aesthetic_ux_signals(ui_items)
            print(f"  -> Enqueued {ui_added} UI/UX signals for Aesthetic Master.")
            if ui_added > 0:
                ui_triggered = trigger_aesthetic_master_async()
                print(f"  -> Triggered Aesthetic Master async pass: {ui_triggered}")

    if not args.dry_run:
        append_log(ts, provider, len(dialogues), result, submitted, ui_added, ui_triggered)
        state["last_conversation_id"] = max_conv_id
        state["last_run_utc"] = ts
        state["last_provider"] = provider
        state["submitted_wishlist_hashes"] = submitted_hashes[-100:]
        save_state(state)
        print(f"[{ts}] Watermark updated (conv={max_conv_id}) and logged to {LOG_MD_PATH}.")


if __name__ == "__main__":
    main()
