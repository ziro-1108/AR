from __future__ import annotations

import json
import os
import random
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates


BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent.parent
STORAGE_DIR = PROJECT_DIR / "storage"
XLSX_DIR = STORAGE_DIR / "xlsx"
HTML_DIR = STORAGE_DIR / "html"
DB_PATH = STORAGE_DIR / "auto_report.db"
MAX_EMAIL_HTML_BYTES = 5 * 1024 * 1024
REQUEST_NUMBER_PATTERN = re.compile(r"^N(\d{4})(\d{2})(\d{2})_([A-Z0-9]{4})$")

for directory in (STORAGE_DIR, XLSX_DIR, HTML_DIR):
    directory.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Auto Report", version="0.1.0")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
job_lock = threading.Lock()


SCHEMA = """
CREATE TABLE IF NOT EXISTS processors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    source_code TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS report_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    html_source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_number TEXT NOT NULL,
    conditions_json TEXT NOT NULL,
    processor_id INTEGER NOT NULL,
    template_id INTEGER,
    status TEXT NOT NULL,
    xlsx_path TEXT,
    html_path TEXT,
    error_message TEXT,
    row_count INTEGER,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    FOREIGN KEY(processor_id) REFERENCES processors(id),
    FOREIGN KEY(template_id) REFERENCES report_templates(id)
);
CREATE TABLE IF NOT EXISTS email_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    recipients_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);
"""

DEFAULT_PROCESSOR = '''def transform(df, conditions):
    """반드시 pandas DataFrame을 반환해야 합니다."""
    result = df.copy()
    result["처리상태"] = "완료"
    return result
'''

DEFAULT_TEMPLATE = '''<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <title>{{ conditions["의뢰번호"] }} 보고서</title>
  <style>
    body { font-family: Arial, sans-serif; color:#172033; margin:32px; }
    h1 { margin-bottom:6px; }
    .meta { color:#667085; margin-bottom:24px; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { border:1px solid #d9dee8; padding:8px; text-align:left; }
    th { background:#f0f4ff; }
  </style>
</head>
<body>
  <h1>Auto Report</h1>
  <div class="meta">의뢰번호 {{ conditions["의뢰번호"] }} · 총 {{ row_count }}건</div>
  <table>
    <thead><tr>{% for column in columns %}<th>{{ column }}</th>{% endfor %}</tr></thead>
    <tbody>
      {% for row in rows %}<tr>{% for column in columns %}<td>{{ row[column] }}</td>{% endfor %}</tr>{% endfor %}
    </tbody>
  </table>
</body>
</html>'''


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_db() -> None:
    with closing(connect()) as db:
        db.executescript(SCHEMA)
        db.execute(
            "INSERT OR IGNORE INTO processors(name, description, source_code, created_at) VALUES (?, ?, ?, ?)",
            ("기본 가공", "원본 데이터에 처리상태 열을 추가합니다.", DEFAULT_PROCESSOR, utc_now()),
        )
        db.execute(
            "INSERT OR IGNORE INTO report_templates(name, description, html_source, created_at) VALUES (?, ?, ?, ?)",
            ("기본 표 보고서", "메일 본문에 적합한 단순 표 형식입니다.", DEFAULT_TEMPLATE, utc_now()),
        )
        db.commit()


init_db()


def fetch_all(query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with closing(connect()) as db:
        return [dict(row) for row in db.execute(query, params).fetchall()]


def fetch_one(query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    with closing(connect()) as db:
        row = db.execute(query, params).fetchone()
        return dict(row) if row else None


def mock_get_data(conditions: dict[str, str]) -> pd.DataFrame:
    """Replace this function body with the company's GetData call."""
    delay = float(os.getenv("GETDATA_MOCK_DELAY", str(random.randint(20, 30))))
    time.sleep(max(0, delay))
    request_number = conditions["의뢰번호"]
    rows = []
    for index in range(1, 13):
        rows.append(
            {
                "의뢰번호": request_number,
                "순번": index,
                "항목": f"샘플 항목 {index:02d}",
                "수량": index * 3,
                "금액": index * 12500,
                "기준일": datetime.now().date().isoformat(),
            }
        )
    return pd.DataFrame(rows)


def run_processor(source_code: str, frame: pd.DataFrame, conditions: dict[str, str]) -> pd.DataFrame:
    namespace: dict[str, Any] = {"pd": pd}
    exec(compile(source_code, "<registered-processor>", "exec"), namespace, namespace)
    transform = namespace.get("transform")
    if not callable(transform):
        raise ValueError("가공 코드에 transform(df, conditions) 함수가 필요합니다.")
    result = transform(frame.copy(), dict(conditions))
    if not isinstance(result, pd.DataFrame):
        raise TypeError("transform 함수는 pandas DataFrame을 반환해야 합니다.")
    return result


def safe_stem(value: str) -> str:
    cleaned = "".join(character if character.isalnum() or character in "-_" else "_" for character in value)
    return cleaned[:80] or "report"


def process_job(job_id: int) -> None:
    # A per-process lock keeps the MVP predictable with SQLite and long-running calls.
    with job_lock:
        job = fetch_one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if not job:
            return
        with closing(connect()) as db:
            db.execute("UPDATE jobs SET status = 'RUNNING', error_message = NULL WHERE id = ?", (job_id,))
            db.commit()
        try:
            conditions = json.loads(job["conditions_json"])
            processor = fetch_one("SELECT * FROM processors WHERE id = ?", (job["processor_id"],))
            if not processor:
                raise ValueError("선택한 가공 코드를 찾을 수 없습니다.")
            frame = mock_get_data(conditions)
            frame = run_processor(processor["source_code"], frame, conditions)

            stem = f"{safe_stem(job['request_number'])}_{job_id}"
            xlsx_path = XLSX_DIR / f"{stem}.xlsx"
            frame.to_excel(xlsx_path, index=False, engine="openpyxl")

            html_path: Path | None = None
            if job["template_id"]:
                report_template = fetch_one("SELECT * FROM report_templates WHERE id = ?", (job["template_id"],))
                if not report_template:
                    raise ValueError("선택한 HTML 템플릿을 찾을 수 없습니다.")
                rendered = templates.env.from_string(report_template["html_source"]).render(
                    conditions=conditions,
                    columns=[str(column) for column in frame.columns],
                    rows=frame.fillna("").to_dict(orient="records"),
                    row_count=len(frame),
                    generated_at=utc_now(),
                )
                encoded = rendered.encode("utf-8")
                if len(encoded) > MAX_EMAIL_HTML_BYTES:
                    raise ValueError("생성된 HTML이 메일 전송 제한인 5MB를 초과했습니다.")
                html_path = HTML_DIR / f"{stem}.html"
                html_path.write_bytes(encoded)

            with closing(connect()) as db:
                db.execute(
                    """UPDATE jobs SET status='COMPLETED', xlsx_path=?, html_path=?, row_count=?,
                       completed_at=? WHERE id=?""",
                    (str(xlsx_path), str(html_path) if html_path else None, len(frame), utc_now(), job_id),
                )
                db.commit()
        except Exception as exc:
            with closing(connect()) as db:
                db.execute(
                    "UPDATE jobs SET status='FAILED', error_message=?, completed_at=? WHERE id=?",
                    (str(exc)[:1000], utc_now(), job_id),
                )
                db.commit()


def parse_conditions(raw: str, request_number: str) -> dict[str, str]:
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "조건 형식이 올바르지 않습니다.") from exc
    normalized_request_number = request_number.strip().upper()
    match = REQUEST_NUMBER_PATTERN.fullmatch(normalized_request_number)
    if not match:
        raise HTTPException(400, "의뢰번호는 NYYYYMMDD_XXXX 형식이어야 합니다. (예: N20260724_A1B2)")
    try:
        datetime.strptime("".join(match.groups()[:3]), "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(400, "의뢰번호에 포함된 날짜가 올바르지 않습니다.") from exc
    conditions: dict[str, str] = {"의뢰번호": normalized_request_number}
    if not isinstance(items, list):
        raise HTTPException(400, "조건은 목록이어야 합니다.")
    for item in items:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key", "")).strip()
        value = str(item.get("value", "")).strip()
        if key and key != "의뢰번호":
            conditions[key] = value
    return conditions


JOB_SELECT = """SELECT j.*, p.name AS processor_name, t.name AS template_name
                FROM jobs j JOIN processors p ON p.id=j.processor_id
                LEFT JOIN report_templates t ON t.id=j.template_id"""


def search_jobs(query: str, offset: int, limit: int) -> tuple[list[dict[str, Any]], bool]:
    query = query.strip().upper()
    if not query:
        rows = fetch_all(f"{JOB_SELECT} ORDER BY j.id DESC LIMIT ? OFFSET ?", (limit + 1, offset))
        return rows[:limit], len(rows) > limit

    # Search the whole request number, including its trailing random code. Fuzzy
    # comparison against each segment also surfaces likely matches after a typo.
    candidates = fetch_all(f"{JOB_SELECT} ORDER BY j.id DESC LIMIT 500")
    ranked: list[tuple[float, int, dict[str, Any]]] = []
    for job in candidates:
        request_number = job["request_number"].upper()
        if query == request_number:
            score = 120.0
        elif query in request_number:
            score = 100.0 + min(len(query), 15) / 100
        else:
            parts = [request_number, *request_number.replace("N", "", 1).split("_")]
            score = max(SequenceMatcher(None, query, part).ratio() for part in parts) * 80
            secondary = f"{job['processor_name']} {job.get('template_name') or ''}".upper()
            if query in secondary:
                score = max(score, 55.0)
        if score >= 42:
            ranked.append((score, job["id"], job))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    page = [item[2] for item in ranked[offset : offset + limit + 1]]
    return page[:limit], len(page) > limit


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    processors = fetch_all("SELECT * FROM processors ORDER BY name")
    report_templates = fetch_all("SELECT * FROM report_templates ORDER BY name")
    jobs, has_more = search_jobs("", 0, 10)
    count_row = fetch_one("SELECT COUNT(*) AS count FROM jobs")
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"processors": processors, "report_templates": report_templates, "jobs": jobs, "has_more": has_more, "job_count": count_row["count"] if count_row else 0},
    )


@app.post("/jobs")
def create_job(
    background_tasks: BackgroundTasks,
    request_number: str = Form(...),
    processor_id: int = Form(...),
    template_id: str = Form(""),
    conditions_json: str = Form("[]"),
):
    conditions = parse_conditions(conditions_json, request_number)
    if not fetch_one("SELECT id FROM processors WHERE id=?", (processor_id,)):
        raise HTTPException(400, "가공 코드를 찾을 수 없습니다.")
    chosen_template = int(template_id) if template_id else None
    if chosen_template and not fetch_one("SELECT id FROM report_templates WHERE id=?", (chosen_template,)):
        raise HTTPException(400, "HTML 템플릿을 찾을 수 없습니다.")
    with closing(connect()) as db:
        cursor = db.execute(
            """INSERT INTO jobs(request_number, conditions_json, processor_id, template_id, status, created_at)
               VALUES (?, ?, ?, ?, 'PENDING', ?)""",
            (conditions["의뢰번호"], json.dumps(conditions, ensure_ascii=False), processor_id, chosen_template, utc_now()),
        )
        job_id = cursor.lastrowid
        db.commit()
    background_tasks.add_task(process_job, job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int):
    job = fetch_one(
        """SELECT j.*, p.name AS processor_name, t.name AS template_name
           FROM jobs j JOIN processors p ON p.id=j.processor_id
           LEFT JOIN report_templates t ON t.id=j.template_id WHERE j.id=?""",
        (job_id,),
    )
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없습니다.")
    job["conditions"] = json.loads(job["conditions_json"])
    job["emails"] = fetch_all("SELECT * FROM email_logs WHERE job_id=? ORDER BY id DESC", (job_id,))
    return templates.TemplateResponse(request=request, name="job.html", context={"job": job})


@app.get("/api/jobs/{job_id}")
def job_status(job_id: int):
    job = fetch_one("SELECT id, status, error_message, row_count, xlsx_path, html_path FROM jobs WHERE id=?", (job_id,))
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없습니다.")
    return JSONResponse(job)


@app.get("/api/jobs")
def jobs_page(offset: int = 0, limit: int = 10, q: str = ""):
    offset = max(0, offset)
    limit = min(max(1, limit), 10)
    jobs, has_more = search_jobs(q, offset, limit)
    return {"items": jobs, "has_more": has_more, "offset": offset, "query": q}


@app.get("/jobs/{job_id}/download/{kind}")
def download(job_id: int, kind: str):
    if kind not in {"xlsx", "html"}:
        raise HTTPException(404)
    job = fetch_one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job or not job[f"{kind}_path"]:
        raise HTTPException(404, "생성된 파일이 없습니다.")
    path = Path(job[f"{kind}_path"])
    if not path.is_file():
        raise HTTPException(404, "저장된 파일을 찾을 수 없습니다.")
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if kind == "xlsx" else "text/html"
    return FileResponse(path, media_type=media_type, filename=path.name)


@app.get("/processors", response_class=HTMLResponse)
def processors_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="processors.html", context={"processors": fetch_all("SELECT * FROM processors ORDER BY id DESC"), "default_code": DEFAULT_PROCESSOR}
    )


@app.post("/processors")
def add_processor(name: str = Form(...), description: str = Form(""), source_code: str = Form(...)):
    try:
        compile(source_code, "<processor-validation>", "exec")
    except SyntaxError as exc:
        raise HTTPException(400, f"Python 문법 오류: {exc}") from exc
    try:
        with closing(connect()) as db:
            db.execute(
                "INSERT INTO processors(name, description, source_code, created_at) VALUES (?, ?, ?, ?)",
                (name.strip(), description.strip(), source_code, utc_now()),
            )
            db.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(400, "이미 사용 중인 이름입니다.") from exc
    return RedirectResponse("/processors", status_code=303)


@app.get("/templates", response_class=HTMLResponse)
def templates_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="report_templates.html", context={"report_templates": fetch_all("SELECT * FROM report_templates ORDER BY id DESC"), "default_template": DEFAULT_TEMPLATE}
    )


@app.post("/templates")
def add_template(name: str = Form(...), description: str = Form(""), html_source: str = Form(...)):
    try:
        templates.env.from_string(html_source)
    except Exception as exc:
        raise HTTPException(400, f"Jinja 템플릿 오류: {exc}") from exc
    try:
        with closing(connect()) as db:
            db.execute(
                "INSERT INTO report_templates(name, description, html_source, created_at) VALUES (?, ?, ?, ?)",
                (name.strip(), description.strip(), html_source, utc_now()),
            )
            db.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(400, "이미 사용 중인 이름입니다.") from exc
    return RedirectResponse("/templates", status_code=303)


@app.post("/jobs/{job_id}/email")
def mock_send_email(job_id: int, recipients: str = Form(...)):
    job = fetch_one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job or job["status"] != "COMPLETED" or not job["html_path"]:
        raise HTTPException(400, "완료된 HTML 보고서가 있어야 합니다.")
    parsed = [address.strip() for address in recipients.replace(";", ",").split(",") if address.strip()]
    if not parsed:
        raise HTTPException(400, "수신인을 입력하세요.")
    # MOCK: replace this database log with the internal POST email API.
    with closing(connect()) as db:
        db.execute(
            "INSERT INTO email_logs(job_id, recipients_json, status, created_at) VALUES (?, ?, 'MOCK_SENT', ?)",
            (job_id, json.dumps(parsed, ensure_ascii=False), utc_now()),
        )
        db.commit()
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/health")
def health():
    return {"status": "ok", "database": str(DB_PATH)}
