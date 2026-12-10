"""AIHawk Web Dashboard: interactive apply queue, tracker, CSV export, and live Firefox launcher."""

from __future__ import annotations

import asyncio
import csv
import io
import os
import re
import sqlite3
import time
from collections import deque
from datetime import UTC, datetime
import subprocess
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel

from aihawk.config import default_home, load_config
from aihawk.database import Job
from aihawk.llm import make_client
from aihawk.store import Store

STATUSES = [
    "new",
    "scored",
    "review",
    "ready",
    "submitted",
    "unconfirmed",
    "interview",
    "offer",
    "rejected",
    "closed",
    "moved",
    "blocked",
    "skipped",
    "refused",
    "failed",
]

# IT consulting, staffing, and non-direct-client firms to exclude when "Direct Clients Only" is enabled
BLOCKED_COMPANIES = (
    "ibm",
    "tcs",
    "tata consultancy",
    "infosys",
    "capgemini",
    "wipro",
    "cognizant",
    "hcl",
    "tech mahindra",
    "accenture",
    "deloitte",
    "ltimindtree",
    "mindtree",
    "mphasis",
    "ntt data",
    "epam",
    "luxoft",
    "softtek",
    "revature",
    "nanosoft",
    "ahon",
    "24-mag",
    "teksystems",
    "randstad",
    "robert half",
    "insight global",
    "apex systems",
    "kforce",
    "cybercoders",
    "staffing",
    "consulting",
    "consultancy",
    "talent page",
)

# Non-target role keywords to filter out in Direct/Clean mode
EXCLUDED_TITLE_WORDS = (
    "rust",
    "gpu programming",
    "maintenance",
    "embedded",
    "firmware",
    "c++",
    ".net",
    "ruby",
    "php",
    "ios ",
    "android",
)


def _is_blocked_company(company: str) -> bool:
    low = (company or "").lower()
    return any(tok in low for tok in BLOCKED_COMPANIES)


def _is_excluded_title(title: str) -> bool:
    low = (title or "").lower()
    return any(tok in low for tok in EXCLUDED_TITLE_WORDS)

app = FastAPI(title="GouthamHawk — Job Agent Dashboard")

NO_SPONSOR_RE = re.compile(
    r"(?i)\b("
    r"will not sponsor|does not sponsor|do not sponsor|cannot sponsor|can't sponsor|unable to sponsor|"
    r"no visa sponsorship|not offer(?:ing)? (?:visa )?sponsorship|without (?:the need for )?(?:visa )?sponsorship|"
    r"sponsorship is not available|not eligible for (?:visa )?sponsorship|no sponsorship"
    r")\b"
)
CLEARANCE_RE = re.compile(
    r"(?i)\b("
    r"u\.?s\.? citizenship (?:is )?required|must be a u\.?s\.? citizen|active (?:secret|top secret|ts/sci|dod|security) clearance|"
    r"security clearance (?:is )?required|ability to obtain (?:a )?(?:secret|top secret|security) clearance"
    r")\b"
)
_last_reconcile = 0.0


def _ensure_resume_col(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "resume_used" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN resume_used TEXT")


def _auto_reconcile(force: bool = False) -> None:
    global _last_reconcile
    now_mono = time.monotonic()
    if not force and (now_mono - _last_reconcile) < 30.0:
        return
    db_path = _home() / "data" / "jobs.db"
    if not db_path.is_file():
        return
    _last_reconcile = now_mono
    now = datetime.now(UTC).isoformat(timespec="seconds")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_resume_col(conn)
        conn.execute(
            "UPDATE jobs SET title = replace(title, '\u00e2\u20ac\u201c', '\u2013') WHERE title LIKE '%\u00e2\u20ac\u201c%'"
        )
        conn.execute(
            "UPDATE jobs SET status = 'rejected', updated = ? WHERE status = 'submitted' AND lower(coalesce(note, '')) LIKE 'rejected:%'",
            (now,),
        )
        conn.execute(
            "UPDATE jobs SET status = 'skipped', note = 'Skipped \u2014 no visa sponsorship (auto-reconciled)', updated = ? WHERE status = 'submitted' AND lower(coalesce(note, '')) LIKE '%sponsor:no sponsorship%'",
            (now,),
        )
        rows = conn.execute(
            "SELECT id, title, description, note FROM jobs WHERE status IN ('new', 'scored', 'review', 'ready', 'blocked')"
        ).fetchall()
        for r in rows:
            blob = f"{r['title'] or ''}\n{r['description'] or ''}\n{r['note'] or ''}"
            m_ns = NO_SPONSOR_RE.search(blob)
            m_cl = CLEARANCE_RE.search(blob)
            if m_ns or m_cl:
                reasons = []
                if m_ns:
                    reasons.append(f"no sponsorship ('{m_ns.group(0)}')")
                if m_cl:
                    reasons.append(f"citizenship/clearance ('{m_cl.group(0)}')")
                note = "Skipped \u2014 " + "; ".join(reasons)
                conn.execute(
                    "UPDATE jobs SET status = 'skipped', note = ?, updated = ? WHERE id = ?",
                    (note, now, r["id"]),
                )
        conn.execute(
            "UPDATE jobs SET sent_at = COALESCE(sent_at, updated, ?) WHERE status = 'submitted' AND (sent_at IS NULL OR sent_at = '')",
            (now,),
        )
        conn.commit()
    finally:
        conn.close()


@app.on_event("startup")
def _on_startup() -> None:
    _auto_reconcile(force=True)

# Live background task state (single active browser apply job at a time)
_activity: dict[str, Any] = {
    "running": False,
    "job_id": None,
    "company": "",
    "title": "",
    "dry_run": True,
    "started_at": "",
    "status": "idle",
    "stop_requested": False,
    "needs_action": None,
    "logs": deque(maxlen=80),
}


def _home() -> Path:
    return default_home().resolve()


def _store() -> Store:
    return Store(_home() / "data" / "jobs.db")


def _log(msg: str) -> None:
    ts = datetime.now(UTC).strftime("%H:%M:%S")
    _activity["logs"].append(f"[{ts}] {msg}")


def _query_jobs() -> list[dict[str, Any]]:
    db_path = _home() / "data" / "jobs.db"
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_resume_col(conn)
        rows = conn.execute(
            """
            SELECT id, company, title, location, url, apply_url, status, score,
                   note, sent_at, final_url, verdict, verdict_evidence, updated, reason, resume_used
            FROM jobs
            ORDER BY
                CASE WHEN status IN ('submitted','unconfirmed','interview','offer') THEN 0
                     WHEN score IS NOT NULL THEN 1
                     ELSE 2 END,
                COALESCE(score, -1) DESC,
                updated DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


class StatusUpdate(BaseModel):
    job_id: str
    status: str
    note: str | None = None


class AddJobRequest(BaseModel):
    company: str
    title: str
    url: str
    location: str = "United States"
    description: str = ""


class ApplyRequest(BaseModel):
    job_id: str
    dry_run: bool = True
    resume: str = "AUTO_TAILOR"


class BatchApplyRequest(BaseModel):
    dry_run: bool = False
    resume: str = "AUTO_TAILOR"
    max_jobs: int = 10


class AnswerUpdate(BaseModel):
    name: str
    value: str


@app.get("/api/jobs")
def api_jobs(
    q: str = Query("", description="Search query"),
    tab: str = Query("all", description="Filter tab"),
    status: str = Query("all", description="Exact status filter"),
    direct_only: bool = Query(True, description="Exclude staffing/consulting/blocked companies and non-target stacks"),
    limit: int = Query(250, ge=1, le=2000),
) -> dict[str, Any]:
    _auto_reconcile()
    raw_rows = _query_jobs()
    hidden_count = 0
    if direct_only:
        rows = [
            r
            for r in raw_rows
            if r["status"] in ("submitted", "unconfirmed", "interview", "offer", "rejected", "closed", "moved", "blocked", "skipped")
            or (not _is_blocked_company(r.get("company") or "") and not _is_excluded_title(r.get("title") or ""))
        ]
        hidden_count = len(raw_rows) - len(rows)
    else:
        rows = raw_rows

    # Compute KPIs across active jobs
    kpis = {
        "total": len(rows),
        "hidden": hidden_count,
        "high_match": sum(1 for r in rows if (r.get("score") or 0) >= 4.5),
        "applied": sum(1 for r in rows if r["status"] in ("submitted", "unconfirmed")),
        "interview_offer": sum(1 for r in rows if r["status"] in ("interview", "offer")),
        "blocked": sum(1 for r in rows if r["status"] in ("blocked", "refused", "failed")),
        "ready": sum(1 for r in rows if r["status"] == "ready"),
        "skipped": sum(1 for r in rows if r["status"] == "skipped"),
        "closed_rejected": sum(1 for r in rows if r["status"] in ("rejected", "closed", "moved")),
    }

    # Filter by tab
    filtered = rows
    if tab == "top":
        filtered = [r for r in rows if (r.get("score") or 0) >= 4.5 and r["status"] in ("new", "scored", "review", "ready")]
    elif tab == "applied":
        filtered = [r for r in rows if r["status"] in ("submitted", "unconfirmed", "interview", "offer")]
    elif tab == "interview":
        filtered = [r for r in rows if r["status"] in ("interview", "offer")]
    elif tab == "blocked":
        filtered = [r for r in rows if r["status"] in ("blocked", "refused", "failed")]
    elif tab == "ready":
        filtered = [r for r in rows if r["status"] == "ready"]
    elif tab == "skipped":
        filtered = [r for r in rows if r["status"] == "skipped"]
    elif tab == "closed":
        filtered = [r for r in rows if r["status"] in ("rejected", "closed", "moved")]

    # Exact status dropdown filter
    st_filter = status.strip().lower()
    if st_filter and st_filter != "all":
        filtered = [r for r in filtered if (r.get("status") or "").lower() == st_filter]

    # Search filter
    needle = q.strip().lower()
    if needle:
        filtered = [
            r
            for r in filtered
            if needle in (r.get("company") or "").lower()
            or needle in (r.get("title") or "").lower()
            or needle in (r.get("location") or "").lower()
            or needle in (r.get("note") or "").lower()
            or needle in (r.get("status") or "").lower()
        ]

    return {
        "kpis": kpis,
        "total_filtered": len(filtered),
        "jobs": filtered[:limit],
        "statuses": STATUSES,
    }


@app.post("/api/jobs/status")
def api_update_status(req: StatusUpdate) -> dict[str, Any]:
    if req.status not in STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {req.status}")
    db_path = _home() / "data" / "jobs.db"
    conn = sqlite3.connect(db_path)
    try:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        sent_clause = ", sent_at = COALESCE(sent_at, ?)" if req.status == "submitted" else ""
        if req.note is not None:
            params = (
                (req.status, req.note, now, now, req.job_id)
                if req.status == "submitted"
                else (req.status, req.note, now, req.job_id)
            )
            cur = conn.execute(
                f"UPDATE jobs SET status = ?, note = ?, updated = ?{sent_clause} WHERE id = ?",
                params,
            )
        else:
            params = (
                (req.status, now, now, req.job_id)
                if req.status == "submitted"
                else (req.status, now, req.job_id)
            )
            cur = conn.execute(
                f"UPDATE jobs SET status = ?, updated = ?{sent_clause} WHERE id = ?",
                params,
            )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Job not found")
        return {"ok": True}
    finally:
        conn.close()


@app.post("/api/jobs/add")
def api_add_job(req: AddJobRequest) -> dict[str, Any]:
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")
    db_path = _home() / "data" / "jobs.db"
    store = _store()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO jobs (id, company, title, location, url, apply_url, description, status, score, lexical, note, first_seen, updated, key)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', 5.0, 1.0, 'Added manually via Web UI', ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                company = excluded.company,
                title = excluded.title,
                location = excluded.location,
                updated = excluded.updated
            """,
            (url, req.company.strip(), req.title.strip(), req.location.strip(), url, url, req.description.strip(), now, now, url),
        )
        conn.commit()
    finally:
        conn.close()
    _ = store
    _auto_reconcile(force=True)
    _log(f"Added job: {req.company} — {req.title}")
    return {"ok": True, "id": url}



def _open_in_live_firefox(url: str, profile_dir: Path | None = None) -> None:
    if not url:
        return
    bins = sorted(Path.home().glob(".cache/invisible-playwright/*/firefox"))
    if not bins:
        return
    prof = str(profile_dir or (Path.home() / ".aihawk" / "browser-profile"))
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":1")
    try:
        with open("/tmp/firefox-assist.log", "ab") as logf:
            subprocess.Popen(
                [str(bins[0]), "--profile", prof, url],
                env=env,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        _log(f"Opened blocked page in Live Firefox (noVNC): {url}")
    except Exception as exc:
        _log(f"Could not open Live Firefox: {exc}")


@app.post("/api/jobs/apply")
async def api_apply_job(req: ApplyRequest) -> dict[str, Any]:
    if _activity["running"]:
        raise HTTPException(status_code=409, detail="Another application is already running.")

    store = _store()
    stored = store.get(req.job_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Job not found")

    _activity.update(
        {
            "running": True,
            "job_id": req.job_id,
            "company": stored.job.company,
            "title": stored.job.title,
            "dry_run": req.dry_run,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "status": "running",
            "needs_action": None,
        }
    )
    mode = "DRY RUN" if req.dry_run else "LIVE APPLY"
    _log(f"Starting {mode}: {stored.job.company} — {stored.job.title}")

    asyncio.create_task(_run_apply_task(stored.job, req.dry_run, req.resume))
    return {"ok": True, "mode": mode, "resume": req.resume}


async def _resolve_resume(client: Any, cfg: Any, cv_text: str, job: Job, resume_name: str) -> tuple[Path, str]:
    if resume_name == "AUTO_TAILOR":
        try:
            from aihawk.tailor import tailor_resume_for_job
            pdf_path, rel_key = await tailor_resume_for_job(client, cfg.quick_model, cv_text, job, Path("my_profile"))
            _log(f"Tailored resume ready: {rel_key}")
            with sqlite3.connect(_home() / "data" / "jobs.db") as conn:
                conn.execute("UPDATE jobs SET resume_used = ? WHERE id = ?", (rel_key, job.id))
                conn.commit()
            return pdf_path, rel_key
        except Exception as exc:
            _log(f"Tailor fallback ({exc}); using base resume")
    selected_pdf = Path("my_profile") / Path(resume_name).name
    if selected_pdf.is_file():
        return selected_pdf.resolve(), selected_pdf.name
    fallback = Path("my_profile/Sai_Goutham_Goureddy_Resume.pdf").resolve()
    return fallback, fallback.name


async def _run_apply_task(job: Job, is_dry: bool, resume_name: str = "AUTO_TAILOR") -> None:
    prev_dry = os.environ.get("AIHAWK_DRY_RUN")
    try:
        if is_dry:
            os.environ["AIHAWK_DRY_RUN"] = "1"
        else:
            os.environ.pop("AIHAWK_DRY_RUN", None)
        os.environ.setdefault("DISPLAY", ":1")

        from aihawk.apply import apply_to_job

        cfg = load_config(_home())
        client = make_client(cfg)
        store = _store()
        cv_text = cfg.cv.read_text(encoding="utf-8") if cfg.cv.is_file() else ""
        cv_pdf, resume_key = await _resolve_resume(client, cfg, cv_text, job, resume_name)
        _log(f"Using resume: {resume_key}")

        _log(f"Launching Firefox on {os.environ.get('DISPLAY')} for {job.url}")
        outcome = await apply_to_job(
            client=client,
            model=cfg.model,
            job=job,
            cv_text=cv_text,
            answers=store.answers_text(),
            cv_file=cv_pdf,
            data_dir=cfg.data_dir,
            profile=cfg.browser_profile,
            guidance="Work authorization: H-1B with approved I-140. Clearly state in form/notes that H-1B transfer and future visa sponsorship are required. If the posting explicitly states no visa sponsorship or requires US citizenship/clearance, stop and do not submit.",
        )
        status = getattr(outcome, "status", "done")
        reason = (getattr(outcome, "reason", "") or "").strip()
        summary = (getattr(outcome, "summary", "") or "").strip()
        evidence = (getattr(getattr(outcome, "proof", None), "evidence", "") or "").strip()
        detail = " — ".join(part for part in (reason, summary or evidence) if part) or status
        now_ts = datetime.now(UTC).isoformat(timespec="seconds")
        conn = sqlite3.connect(_home() / "data" / "jobs.db")
        try:
            _ensure_resume_col(conn)
            if not is_dry:
                if status in STATUSES:
                    store.set_status(job.id, status, note=detail, reason=reason)
                if status == "submitted":
                    conn.execute(
                        "UPDATE jobs SET resume_used = ?, sent_at = COALESCE(sent_at, ?) WHERE id = ?",
                        (resume_key, now_ts, job.id),
                    )
                else:
                    conn.execute("UPDATE jobs SET resume_used = ? WHERE id = ?", (resume_key, job.id))
            else:
                if status in ("blocked", "refused", "failed"):
                    conn.execute(
                        "UPDATE jobs SET status = ?, note = ?, reason = ?, resume_used = ?, updated = ? WHERE id = ?",
                        (status, f"[Dry Run] {detail}", reason, resume_key, now_ts, job.id),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET note = ?, resume_used = ?, updated = ? WHERE id = ?",
                        (f"[Dry Run OK] {detail}", resume_key, now_ts, job.id),
                    )
            conn.commit()
        finally:
            conn.close()
        if status in ("blocked", "refused", "failed"):
            _activity["needs_action"] = {
                "job_id": job.id,
                "company": job.company,
                "title": job.title,
                "url": job.url,
                "reason": detail,
                "resume": resume_key,
            }
            _open_in_live_firefox(job.url, cfg.browser_profile)
        _activity["status"] = f"finished ({status})"
        _log(f"Completed ({'DRY RUN' if is_dry else 'LIVE'}): {status} - {detail}")
    except Exception as exc:  # noqa: BLE001
        _activity["status"] = f"error: {type(exc).__name__}"
        _log(f"Error: {exc}")
    finally:
        if prev_dry is None:
            os.environ.pop("AIHAWK_DRY_RUN", None)
        else:
            os.environ["AIHAWK_DRY_RUN"] = prev_dry
        _auto_reconcile(force=True)
        _activity["running"] = False
        _activity["stop_requested"] = False


@app.post("/api/jobs/apply-ready")
async def api_apply_ready(req: BatchApplyRequest) -> dict[str, Any]:
    if _activity["running"]:
        raise HTTPException(status_code=409, detail="An application or batch is already running.")
    store = _store()
    ready_rows = store.with_status("ready")[: max(1, req.max_jobs)]
    jobs = [s.job for s in ready_rows]
    if not jobs:
        raise HTTPException(status_code=404, detail="No ready jobs to apply.")
    _activity["running"] = True
    _activity["stop_requested"] = False
    _activity["job_id"] = None
    _activity["company"] = ""
    _activity["title"] = ""
    _activity["dry_run"] = req.dry_run
    _activity["started_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    _activity["status"] = f"batch 0/{len(jobs)}"
    _activity["needs_action"] = None
    _activity["logs"].clear()
    _log(f"Queued batch ({'DRY RUN' if req.dry_run else 'LIVE'}): {len(jobs)} ready jobs using {req.resume}")
    asyncio.create_task(_run_batch_apply_task(jobs, req.dry_run, req.resume))
    return {"ok": True, "count": len(jobs), "mode": "DRY RUN" if req.dry_run else "LIVE APPLY"}


@app.post("/api/jobs/stop-batch")
def api_stop_batch() -> dict[str, Any]:
    _activity["stop_requested"] = True
    _log("Stop requested — will stop after current job.")
    return {"ok": True}


async def _run_batch_apply_task(jobs: list[Job], is_dry: bool, resume_name: str) -> None:
    prev_dry = os.environ.get("AIHAWK_DRY_RUN")
    try:
        if is_dry:
            os.environ["AIHAWK_DRY_RUN"] = "1"
        else:
            os.environ.pop("AIHAWK_DRY_RUN", None)
        os.environ.setdefault("DISPLAY", ":1")

        from aihawk.apply import apply_to_job

        cfg = load_config(_home())
        client = make_client(cfg)
        store = _store()
        cv_text = cfg.cv.read_text(encoding="utf-8") if cfg.cv.is_file() else ""
        _log(f"Batch resume mode: {resume_name}")

        total = len(jobs)
        for i, job in enumerate(jobs, 1):
            if _activity["stop_requested"]:
                _log("Batch stopped by user.")
                break
            _activity["job_id"] = job.id
            _activity["company"] = job.company
            _activity["title"] = job.title
            _activity["status"] = f"batch {i}/{total}"
            _log(f"[{i}/{total}] Starting {'DRY RUN' if is_dry else 'LIVE'}: {job.company} — {job.title}")
            try:
                cv_pdf, resume_key = await _resolve_resume(client, cfg, cv_text, job, resume_name)
                _log(f"[{i}/{total}] Resume: {resume_key}")
                outcome = await apply_to_job(
                    client=client,
                    model=cfg.model,
                    job=job,
                    cv_text=cv_text,
                    answers=store.answers_text(),
                    cv_file=cv_pdf,
                    data_dir=cfg.data_dir,
                    profile=cfg.browser_profile,
                    guidance="Work authorization: H-1B with approved I-140. Clearly state in form/notes that H-1B transfer and future visa sponsorship are required. If the posting explicitly states no visa sponsorship or requires US citizenship/clearance, stop and do not submit.",
                )
                status = getattr(outcome, "status", "done")
                reason = (getattr(outcome, "reason", "") or "").strip()
                summary = (getattr(outcome, "summary", "") or "").strip()
                evidence = (getattr(getattr(outcome, "proof", None), "evidence", "") or "").strip()
                detail = " — ".join(part for part in (reason, summary or evidence) if part) or status
                now_ts = datetime.now(UTC).isoformat(timespec="seconds")
                conn = sqlite3.connect(_home() / "data" / "jobs.db")
                try:
                    _ensure_resume_col(conn)
                    if not is_dry:
                        if status in STATUSES:
                            store.set_status(job.id, status, note=detail, reason=reason)
                        if status == "submitted":
                            conn.execute(
                                "UPDATE jobs SET resume_used = ?, sent_at = COALESCE(sent_at, ?) WHERE id = ?",
                                (resume_key, now_ts, job.id),
                            )
                        else:
                            conn.execute("UPDATE jobs SET resume_used = ? WHERE id = ?", (resume_key, job.id))
                    else:
                        if status in ("blocked", "refused", "failed"):
                            conn.execute(
                                "UPDATE jobs SET status = ?, note = ?, reason = ?, resume_used = ?, updated = ? WHERE id = ?",
                                (status, f"[Dry Run] {detail}", reason, resume_key, now_ts, job.id),
                            )
                        else:
                            conn.execute(
                                "UPDATE jobs SET note = ?, resume_used = ?, updated = ? WHERE id = ?",
                                (f"[Dry Run OK] {detail}", resume_key, now_ts, job.id),
                            )
                    conn.commit()
                finally:
                    conn.close()
                if status in ("blocked", "refused", "failed"):
                    _activity["needs_action"] = {
                        "job_id": job.id,
                        "company": job.company,
                        "title": job.title,
                        "url": job.url,
                        "reason": detail,
                        "resume": resume_key,
                    }
                    _open_in_live_firefox(job.url, cfg.browser_profile)
                _log(f"[{i}/{total}] Finished ({'DRY RUN' if is_dry else 'LIVE'}): {status} - {detail}")
            except Exception as exc:  # noqa: BLE001
                _log(f"[{i}/{total}] Error on {job.company}: {type(exc).__name__}: {exc}")
        _activity["status"] = "batch stopped" if _activity["stop_requested"] else "batch finished"
    except Exception as exc:  # noqa: BLE001
        _activity["status"] = f"error: {type(exc).__name__}"
        _log(f"Batch error: {exc}")
    finally:
        if prev_dry is None:
            os.environ.pop("AIHAWK_DRY_RUN", None)
        else:
            os.environ["AIHAWK_DRY_RUN"] = prev_dry
        _auto_reconcile(force=True)
        _activity["running"] = False
        _activity["stop_requested"] = False


@app.get("/api/activity")
def api_activity() -> dict[str, Any]:
    return {
        "running": _activity["running"],
        "job_id": _activity["job_id"],
        "company": _activity["company"],
        "title": _activity["title"],
        "dry_run": _activity["dry_run"],
        "started_at": _activity["started_at"],
        "status": _activity["status"],
        "needs_action": _activity.get("needs_action"),
        "logs": list(_activity["logs"]),
    }


@app.post("/api/activity/clear-action")
def api_clear_action() -> dict[str, Any]:
    _activity["needs_action"] = None
    return {"ok": True}


@app.get("/api/profile")
def api_profile() -> dict[str, Any]:
    cfg = load_config(_home())
    store = _store()
    answers = {k: v for k, v in store.answers().items() if k != "account_password"}
    return {
        "goals": cfg.goals,
        "model": cfg.model,
        "max_age_days": cfg.max_age_days,
        "countries": list(cfg.filters.countries),
        "exclude": list(cfg.filters.exclude),
        "key_configured": bool(cfg.api_key()),
        "answers": answers,
    }


@app.post("/api/profile/answer")
def api_set_answer(req: AnswerUpdate) -> dict[str, Any]:
    store = _store()
    store.set_answer(req.name.strip(), req.value)
    return {"ok": True}


@app.get("/api/export.csv")
def api_export_csv() -> PlainTextResponse:
    rows = _query_jobs()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Company", "Role", "Location", "Score", "Status", "Date Applied", "Resume Used", "Position URL", "Notes / Verdict", "Final URL"])
    for r in rows:
        writer.writerow(
            [
                r.get("company") or "",
                r.get("title") or "",
                r.get("location") or "",
                r.get("score") if r.get("score") is not None else "",
                r.get("status") or "",
                r.get("sent_at") or "",
                r.get("resume_used") or "",
                r.get("url") or "",
                r.get("verdict_evidence") or r.get("note") or "",
                r.get("final_url") or "",
            ]
        )
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gouthamhawk_applications.csv"'},
    )


@app.get("/api/resumes")
def api_resumes() -> dict[str, Any]:
    prof = Path("my_profile")
    pdfs = sorted(p.name for p in prof.glob("*.pdf")) if prof.is_dir() else []
    return {"resumes": pdfs}


@app.api_route("/api/resumes/{rel_path:path}", methods=["GET", "HEAD"])
async def api_resume_file(rel_path: str) -> FileResponse:
    base_dir = Path("my_profile").resolve()
    target = (base_dir / rel_path).resolve()
    if not target.is_relative_to(base_dir) or target.suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="Invalid resume path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Resume not found")
    return FileResponse(target, media_type="application/pdf", filename=target.name)


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>GouthamHawk — Job Agent Dashboard</title>
  <style>
    :root {
      --bg: #0b1120; --card: #111827; --border: #1f2937; --fg: #f8fafc; --muted: #94a3b8;
      --primary: #3b82f6; --primary-hover: #2563eb; --success: #22c55e; --warn: #f59e0b; --danger: #ef4444;
      --hover: #1e293b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 20px; background: var(--bg); color: var(--fg);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; font-size: 14px;
    }
    .wrap { max-width: 1280px; margin: 0 auto; }
    .header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 18px;
    }
    h1 { margin: 0; font-size: 21px; }
    .sub { color: var(--muted); font-size: 12.5px; margin-top: 3px; }
    .btn-row { display: flex; flex-wrap: wrap; gap: 8px; }
    button, .btn {
      padding: 7px 12px; border-radius: 7px; border: 1px solid var(--border);
      background: var(--card); color: var(--fg); font-size: 12.5px; font-weight: 600;
      cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 6px;
    }
    button:hover, .btn:hover { background: var(--hover); }
    .btn-primary { background: var(--primary); border-color: var(--primary); color: #fff; }
    .btn-primary:hover { background: var(--primary-hover); }
    .btn-success { background: #166534; border-color: #16a34a; color: #fff; }
    .btn-sm { padding: 4px 8px; font-size: 11.5px; }
    .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin-bottom: 16px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; }
    .kpi-card { cursor: pointer; transition: border-color 0.15s, transform 0.12s, background 0.15s; }
    .kpi-card:hover { border-color: var(--primary); background: var(--hover); transform: translateY(-1px); }
    .kpi-label { font-size: 12px; color: var(--muted); }
    .kpi-val { font-size: 26px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; }
    .c-blue { color: #60a5fa; } .c-green { color: #4ade80; } .c-amber { color: #fbbf24; } .c-red { color: #f87171; }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 16px; }
    @media (max-width: 900px) { .grid-2 { grid-template-columns: 1fr; } }
    .form-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
    input, select {
      padding: 7px 10px; border-radius: 7px; border: 1px solid var(--border);
      background: var(--bg); color: var(--fg); font-size: 12.5px;
    }
    .grow { flex: 1; min-width: 150px; }
    .controls { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
    .tabs { display: flex; flex-wrap: wrap; gap: 6px; }
    .tab.active { background: var(--primary); border-color: var(--primary); color: #fff; }
    .view-bar { display: flex; gap: 8px; margin-bottom: 16px; }
    .view-btn { padding: 9px 16px; font-size: 13.5px; border-radius: 8px; }
    .view-btn.active { background: var(--primary); border-color: var(--primary); color: #fff; }
    .badge-cnt { background: rgba(255,255,255,0.18); padding: 1px 7px; border-radius: 99px; font-size: 11.5px; }
    .table-wrap { background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    th { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); color: var(--muted); white-space: nowrap; }
    td { padding: 10px 12px; border-bottom: 1px solid var(--border); vertical-align: middle; }
    tbody tr:hover { background: var(--hover); }
    .score { display: inline-block; padding: 2px 8px; border-radius: 99px; font-weight: 700; font-size: 11.5px; background: #1e3a8a; color: #bfdbfe; }
    .score-hi { background: #14532d; color: #86efac; }
    .role-link { color: var(--fg); font-weight: 600; text-decoration: none; }
    .role-link:hover { color: #60a5fa; text-decoration: underline; }
    .meta { color: var(--muted); font-size: 11.5px; margin-top: 2px; }
    .log-box {
      background: #020617; border: 1px solid var(--border); border-radius: 8px;
      padding: 10px; font-family: ui-monospace, Menlo, monospace; font-size: 11.5px;
      color: #cbd5e1; height: 115px; overflow-y: auto; white-space: pre-wrap; margin-top: 8px;
    }
    .note-box {
    width: 100%; min-width: 260px; max-width: 440px; min-height: 36px;
    padding: 6px 9px; border-radius: 7px; border: 1px solid var(--border);
    background: #0f172a; color: #e2e8f0; font-family: inherit; font-size: 12.5px;
    line-height: 1.4; overflow: hidden; resize: none; white-space: pre-wrap;
  }
    .note-box:focus { outline: none; border-color: var(--primary); background: #020617; }
    .modal-bg {
      display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.7);
      align-items: center; justify-content: center; z-index: 50; padding: 20px;
    }
    .modal { background: var(--card); border: 1px solid var(--border); border-radius: 12px; max-width: 680px; width: 100%; max-height: 85vh; overflow-y: auto; padding: 18px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="header">
      <div>
        <h1>GouthamHawk — Job Agent Dashboard</h1>
        <div class="sub">Sai Goutham's Gemini-powered job tracker, direct-client queue &amp; live Firefox apply agent</div>
      </div>
      <div class="btn-row">
        <select id="resumeSelect" title="Active Resume for Apply / Dry Run" style="max-width:240px;"></select>
        <a id="vncBtn" class="btn btn-primary" href="#" target="_blank">Live Firefox (noVNC)</a>
        <a class="btn" href="/api/export.csv">Export CSV (Drive Tracker)</a>
        <button onclick="openProfile()">Profile &amp; Answers</button>
        <button onclick="loadJobs()">Refresh</button>
      </div>
    </div>

    <div class="view-bar">
      <button id="viewQueueBtn" class="view-btn active" onclick="switchView('queue')">Job Queue</button>
      <button id="viewAppliedBtn" class="view-btn" onclick="switchView('applied')">Applied Jobs Tracker <span id="nav-applied-cnt" class="badge-cnt">0</span></button>
    </div>

    <div class="kpis">
      <div class="card kpi-card" onclick="jumpTo('queue','all')" title="Show all jobs in queue"><div class="kpi-label">Total Jobs in Queue</div><div class="kpi-val" id="k-total">—</div></div>
      <div class="card kpi-card" onclick="jumpTo('queue','top')" title="Show top matches (≥ 4.5)"><div class="kpi-label">Top Matches (≥ 4.5)</div><div class="kpi-val c-blue" id="k-high">—</div></div>
    <div class="card kpi-card" onclick="jumpTo('queue','ready')" title="Show Ready to apply jobs"><div class="kpi-label">Ready to Apply</div><div class="kpi-val c-blue" id="k-ready">—</div></div>
      <div class="card kpi-card" onclick="jumpTo('applied','applied')" title="Open Applied Jobs Tracker"><div class="kpi-label">Applied</div><div class="kpi-val c-green" id="k-applied">—</div></div>
      <div class="card kpi-card" onclick="jumpTo('queue','interview')" title="Show Interview / Offer jobs"><div class="kpi-label">Interview / Offer</div><div class="kpi-val c-green" id="k-interview">—</div></div>
      <div class="card kpi-card" onclick="jumpTo('queue','blocked')" title="Show Blocked / Needs You jobs"><div class="kpi-label">Blocked / Needs You</div><div class="kpi-val c-amber" id="k-blocked">—</div></div>
    <div class="card kpi-card" onclick="jumpTo('queue','skipped')" title="Show Skipped jobs"><div class="kpi-label">Skipped</div><div class="kpi-val c-amber" id="k-skipped">—</div></div>
      <div class="card kpi-card" onclick="jumpTo('queue','closed')" title="Show Closed / Rejected jobs"><div class="kpi-label">Closed / Rejected</div><div class="kpi-val c-red" id="k-closed">—</div></div>
    </div>

    <div id="actionBanner" class="card" style="display:none;margin-bottom:14px;border:1px solid #f59e0b;background:rgba(245,158,11,0.12);">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">
      <div style="flex:1;min-width:260px;">
        <div style="font-weight:700;color:#fbbf24;font-size:15px;" id="actionTitle">Needs Your Action</div>
        <div style="color:#fde68a;font-size:13px;margin-top:4px;" id="actionReason"></div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <button class="btn-sm" style="border-color:#f59e0b;color:#fde68a;" onclick="openLiveFirefox()">Open Live Firefox (noVNC)</button>
        <a id="actionPostingLink" class="btn btn-sm" href="#" target="_blank">Open Posting</a>
        <button class="btn-sm btn-success" onclick="retryActionApply()">I Signed In — Retry Apply</button>
        <button class="btn-sm btn-primary" onclick="markActionSubmitted()">I Completed It — Mark Submitted</button>
        <button class="btn-sm" onclick="dismissActionBanner()">Dismiss</button>
      </div>
    </div>
  </div>

  <div id="queueView">
    <div class="grid-2">
      <div class="card">
        <div style="font-weight:600;">Add Company / Position URL Directly</div>
        <div class="sub">Paste any company job posting URL to track &amp; apply via Firefox</div>
        <div class="form-row">
          <input id="add-company" class="grow" placeholder="Company (e.g. Stripe)" />
          <input id="add-title" class="grow" placeholder="Role (e.g. Senior Backend Java Engineer)" />
        </div>
        <div class="form-row">
          <input id="add-url" class="grow" placeholder="https://company.com/careers/job/..." />
          <input id="add-loc" style="width:150px;" value="United States" placeholder="Location" />
          <button class="btn-primary" onclick="addJob()">Add to Queue</button>
        </div>
      </div>
      <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center;">
          <div style="font-weight:600;">Live Agent Activity</div>
          <span id="act-badge" class="meta">Idle</span>
        </div>
        <div id="act-logs" class="log-box">Ready. Click "Dry Run" on any job to test form filling without submitting.</div>
      </div>
    </div>

    <div class="controls">
      <div class="tabs">
        <button class="tab active" data-tab="all" onclick="setTab('all', this)">All</button>
        <button class="tab" data-tab="top" onclick="setTab('top', this)">Top Matches (≥4.5)</button>
      <button class="tab" data-tab="ready" onclick="setTab('ready', this)">Ready</button>
        <button class="tab" data-tab="applied" onclick="setTab('applied', this)">Applied</button>
        <button class="tab" data-tab="interview" onclick="setTab('interview', this)">Interview / Offer</button>
        <button class="tab" data-tab="blocked" onclick="setTab('blocked', this)">Blocked</button>
      <button class="tab" data-tab="skipped" onclick="setTab('skipped', this)">Skipped</button>
        <button class="tab" data-tab="closed" onclick="setTab('closed', this)">Closed / Rejected</button>
      </div>
      <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
        <select id="statusFilter" onchange="loadJobs()" title="Filter by Status">
          <option value="all">Status: All</option>
          <option value="scored">Status: scored</option>
          <option value="new">Status: new</option>
          <option value="review">Status: review</option>
          <option value="ready">Status: ready</option>
          <option value="submitted">Status: submitted</option>
          <option value="interview">Status: interview</option>
          <option value="offer">Status: offer</option>
          <option value="blocked">Status: blocked</option>
        <option value="skipped">Status: skipped</option>
          <option value="rejected">Status: rejected</option>
          <option value="closed">Status: closed</option>
          <option value="moved">Status: moved</option>
          <option value="failed">Status: failed</option>
        </select>
        <label style="display:inline-flex; align-items:center; gap:6px; font-size:12.5px; cursor:pointer; user-select:none;">
          <input type="checkbox" id="directOnly" checked onchange="loadJobs()" />
          <span>Direct Clients Only <span id="hidden-badge" class="meta"></span></span>
        </label>
        <input id="search" placeholder="Search company, role, location, notes..." oninput="loadJobs()" style="min-width:240px;" />
      </div>
    </div>

    <div id="readyBatchBar" class="card" style="display:none;margin-bottom:12px;padding:12px 16px;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;border-color:rgba(59,130,246,0.45);background:rgba(59,130,246,0.08);">
        <span style="font-size:13px;font-weight:600;">Ready Batch Actions (uses selected resume in top bar):</span>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <button class="btn-sm" onclick="runApplyAllReady(true)">Dry Run All Ready</button>
          <button class="btn-sm btn-success" onclick="runApplyAllReady(false)">Apply All Ready</button>
          <button id="stopBatchBtn" class="btn-sm" style="display:none;border-color:var(--danger);color:#f87171;" onclick="stopBatch()">Stop Batch</button>
        </div>
      </div>

      <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Score</th>
            <th>Company &amp; Role</th>
            <th>Status</th>
            <th>Date Applied</th>
            <th>Resume</th>
            <th>Update / Notes</th>
            <th style="text-align:right;">Actions</th>
          </tr>
        </thead>
        <tbody id="tbody"></tbody>
      </table>
    </div>
    </div>

    <div id="appliedView" style="display:none;">
      <div class="controls">
        <div style="font-weight:700; font-size:15px;">Submitted &amp; Applied Positions</div>
        <input id="appliedSearch" placeholder="Search applied company, role, notes..." oninput="renderAppliedView()" style="min-width:260px;" />
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Date Applied</th>
              <th>Company &amp; Role</th>
              <th>Status</th>
              <th>Resume</th>
            <th>Outcome / Recruiter Notes</th>
              <th style="text-align:right;">Position Link</th>
            </tr>
          </thead>
          <tbody id="appliedBody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="profileModal" class="modal-bg" onclick="if(event.target===this)this.style.display='none'">
    <div class="modal">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
        <h2 style="margin:0; font-size:17px;">Saved Profile &amp; Application Answers</h2>
        <button onclick="document.getElementById('profileModal').style.display='none'">Close</button>
      </div>
      <div id="profileContent" class="meta">Loading...</div>
    </div>
  </div>

  <script>
    let currentTab = 'all';
    let currentView = 'queue';
    let allStatuses = [];
    let appliedCache = [];

    function autoGrow(el) {
  el.style.height = 'auto';
  el.style.height = Math.max(36, el.scrollHeight + 2) + 'px';
}
function autoGrowAll() {
  document.querySelectorAll('textarea.note-box').forEach(autoGrow);
}
function switchView(v) {
      currentView = v;
      document.getElementById('queueView').style.display = v === 'queue' ? 'block' : 'none';
      document.getElementById('appliedView').style.display = v === 'applied' ? 'block' : 'none';
      document.getElementById('viewQueueBtn').classList.toggle('active', v === 'queue');
      document.getElementById('viewAppliedBtn').classList.toggle('active', v === 'applied');
      if (v === 'applied') loadAppliedView();
  else autoGrowAll();
    }

    function jumpTo(view, tab) {
      if (view === 'applied') {
        switchView('applied');
        return;
      }
      switchView('queue');
      document.getElementById('statusFilter').value = 'all';
      const btn = document.querySelector(`.tab[data-tab="${tab}"]`);
      if (btn) {
        setTab(tab, btn);
      } else {
        currentTab = tab;
        loadJobs();
      }
      document.getElementById('queueView').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    async function loadAppliedView() {
      const res = await fetch('/api/jobs?tab=applied&direct_only=false&limit=500');
      const data = await res.json();
      allStatuses = data.statuses || allStatuses;
      appliedCache = data.jobs || [];
      renderAppliedView();
    }

    function resumeCell(ru) {
  if (!ru) return '<span class="meta">—</span>';
  if (ru.startsWith('http')) {
    return `<a class="btn btn-sm" href="${esc(ru)}" target="_blank">View Drive Resume</a>`;
  }
  if (ru.startsWith('tailored/')) {
    const href = '/api/resumes/' + ru.split('/').map(encodeURIComponent).join('/');
    return `<a class="btn btn-sm" href="${href}" target="_blank">Tailored PDF</a>`;
  }
  if (ru.toLowerCase().endsWith('.pdf')) {
    const lbl = ru.includes('AI_Platform') ? 'AI Platform Resume' : 'Backend Java Resume';
    const href = '/api/resumes/' + ru.split('/').map(encodeURIComponent).join('/');
    return `<a class="btn btn-sm" href="${href}" target="_blank">${esc(lbl)}</a>`;
  }
  return `<span class="meta">${esc(ru)}</span>`;
}

function resumeMetaBadge(ru) {
  if (!ru) return '';
  if (ru.startsWith('http')) {
    return ` · <a href="${esc(ru)}" target="_blank" style="color:var(--accent);text-decoration:none;">Resume</a>`;
  }
  if (ru.startsWith('tailored/')) {
    const href = '/api/resumes/' + ru.split('/').map(encodeURIComponent).join('/');
    return ` · <a href="${href}" target="_blank" style="color:var(--accent);text-decoration:none;">Tailored PDF</a>`;
  }
  if (ru.toLowerCase().endsWith('.pdf')) {
    const lbl = ru.includes('AI_Platform') ? 'AI Platform Resume' : 'Backend Java Resume';
    const href = '/api/resumes/' + ru.split('/').map(encodeURIComponent).join('/');
    return ` · <a href="${href}" target="_blank" style="color:var(--accent);text-decoration:none;">${esc(lbl)}</a>`;
  }
  return ` · ${esc(ru)}`;
}

function renderAppliedView() {
      const needle = (document.getElementById('appliedSearch').value || '').trim().toLowerCase();
      const rows = appliedCache.filter(j =>
        !needle ||
        (j.company || '').toLowerCase().includes(needle) ||
        (j.title || '').toLowerCase().includes(needle) ||
        (j.location || '').toLowerCase().includes(needle) ||
        (j.note || '').toLowerCase().includes(needle)
      );
      const body = document.getElementById('appliedBody');
      if (!rows.length) {
        body.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--muted);padding:28px;">No applied jobs yet.</td></tr>';
        return;
      }
      body.innerHTML = rows.map(j => {
        const opts = allStatuses.map(st => `<option value="${st}" ${j.status === st ? 'selected' : ''}>${st}</option>`).join('');
        const noteVal = j.note || j.verdict_evidence || '';
        const dt = (j.sent_at || j.updated || '').slice(0, 10) || '—';
        const jid = encodeURIComponent(j.id);
        return `<tr>
          <td style="white-space:nowrap;color:var(--muted);">${esc(dt)}</td>
          <td>
            <a class="role-link" href="${esc(j.url)}" target="_blank">${esc(j.title)}</a>
            <div class="meta">${esc(j.company)} · ${esc(j.location || 'US')}</div>
          </td>
          <td>
            <select onchange="updateStatus(decodeURIComponent('${jid}'), this.value, null)">${opts}</select>
          </td>
          <td>${resumeCell(j.resume_used)}</td>
      <td>
            <textarea class="note-box" rows="1" oninput="autoGrow(this)" placeholder="Recruiter update, closed, moved..."
              onblur="updateStatus(decodeURIComponent('${jid}'), this.closest('tr').querySelector('select').value, this.value)">${esc(noteVal)}</textarea>
          </td>
          <td style="text-align:right;white-space:nowrap;">
            <a class="btn btn-sm" href="${esc(j.url)}" target="_blank">Open Posting</a>
          </td>
        </tr>`;
  }).join('');
  autoGrowAll();
    }

    // Point Live Firefox button to port 6080 (works on Codespaces *.app.github.dev and localhost)
    (function setupVncLink() {
      const host = window.location.host;
      let vncUrl = 'http://localhost:6080/vnc.html?autoconnect=true&resize=scale';
      if (host.includes('-8000.')) {
        vncUrl = window.location.protocol + '//' + host.replace('-8000.', '-6080.') + '/vnc.html?autoconnect=true&resize=scale';
      }
      document.getElementById('vncBtn').href = vncUrl;
    })();

    function setTab(tab, el) {
      currentTab = tab;
      document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
      el.classList.add('active');
      loadJobs();
    }

    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    let lastReadyCount = 0;
    async function loadJobs() {
      const q = document.getElementById('search').value;
      const st = document.getElementById('statusFilter').value;
      const rbb = document.getElementById('readyBatchBar');
      if (rbb) rbb.style.display = (currentTab === 'ready' || st === 'ready') ? 'flex' : 'none';
      const directOnly = document.getElementById('directOnly').checked;
      const res = await fetch(`/api/jobs?tab=${encodeURIComponent(currentTab)}&status=${encodeURIComponent(st)}&q=${encodeURIComponent(q)}&direct_only=${directOnly}`);
      const data = await res.json();
      allStatuses = data.statuses || [];
      document.getElementById('hidden-badge').textContent = data.kpis.hidden ? `(${data.kpis.hidden} consulting/non-target hidden)` : '';
      document.getElementById('k-total').textContent = data.kpis.total;
      document.getElementById('k-high').textContent = data.kpis.high_match;
      document.getElementById('k-applied').textContent = data.kpis.applied;
      document.getElementById('nav-applied-cnt').textContent = data.kpis.applied + data.kpis.interview_offer;
      document.getElementById('k-interview').textContent = data.kpis.interview_offer;
      document.getElementById('k-blocked').textContent = data.kpis.blocked;
      document.getElementById('k-closed').textContent = data.kpis.closed_rejected;
      lastReadyCount = data.kpis.ready || 0;
      document.getElementById('k-ready').textContent = data.kpis.ready;
      document.getElementById('k-skipped').textContent = data.kpis.skipped;

      const tbody = document.getElementById('tbody');
      if (!data.jobs.length) {
        tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:28px;">No matching jobs found.</td></tr>';
        return;
      }
      tbody.innerHTML = data.jobs.map(j => {
        const sc = j.score != null ? Number(j.score).toFixed(1) : '—';
        const scClass = (j.score || 0) >= 4.5 ? 'score score-hi' : 'score';
        const opts = allStatuses.map(st => `<option value="${st}" ${j.status === st ? 'selected' : ''}>${st}</option>`).join('');
        const noteVal = j.note || j.verdict_evidence || '';
        const jid = encodeURIComponent(j.id);
        return `<tr>
          <td><span class="${scClass}">${sc}</span></td>
          <td>
            <a class="role-link" href="${esc(j.url)}" target="_blank">${esc(j.title)}</a>
            <div class="meta">${esc(j.company)} · ${esc(j.location || 'US')}${j.sent_at ? ' · Applied ' + esc(j.sent_at.slice(0,10)) : ''}${resumeMetaBadge(j.resume_used)}</div>
          </td>
          <td>
            <select onchange="updateStatus(decodeURIComponent('${jid}'), this.value, null)">${opts}</select>
          </td>
          <td style="white-space:nowrap;color:var(--muted);">${esc(j.sent_at ? j.sent_at.slice(0,10) : '—')}</td>
      <td>${resumeCell(j.resume_used)}</td>
      <td>
            <textarea class="note-box" rows="1" oninput="autoGrow(this)" placeholder="Add note..."
              onblur="updateStatus(decodeURIComponent('${jid}'), this.closest('tr').querySelector('select').value, this.value)">${esc(noteVal)}</textarea>
          </td>
          <td style="text-align:right; white-space:nowrap;">
            <button class="btn-sm" onclick="runApply(decodeURIComponent('${jid}'), true)">Dry Run</button>
            <button class="btn-sm btn-success" onclick="runApply(decodeURIComponent('${jid}'), false)">Apply</button>
          </td>
        </tr>`;
  }).join('');
  autoGrowAll();
    }

    async function updateStatus(jobId, status, note) {
      await fetch('/api/jobs/status', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({job_id: jobId, status, note})
      });
      loadJobs();
      if (currentView === 'applied') loadAppliedView();
    }

    async function addJob() {
      const company = document.getElementById('add-company').value.trim();
      const title = document.getElementById('add-title').value.trim();
      const url = document.getElementById('add-url').value.trim();
      const location = document.getElementById('add-loc').value.trim() || 'United States';
      if (!company || !title || !url) { alert('Please enter Company, Role, and URL.'); return; }
      const res = await fetch('/api/jobs/add', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({company, title, url, location})
      });
      if (!res.ok) { const e = await res.json(); alert(e.detail || 'Failed to add'); return; }
      document.getElementById('add-company').value = '';
      document.getElementById('add-title').value = '';
      document.getElementById('add-url').value = '';
      loadJobs();
    }

    async function runApply(jobId, dryRun) {
      const resume = document.getElementById('resumeSelect').value || 'Sai_Goutham_Goureddy_Resume.pdf';
      if (!dryRun && !confirm(`Submit a REAL application using ${resume}?`)) return;
      const res = await fetch('/api/jobs/apply', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({job_id: jobId, dry_run: dryRun, resume})
      });
      if (!res.ok) { const e = await res.json(); alert(e.detail || 'Could not start'); return; }
      pollActivity();
    }

    async function loadResumes() {
      const res = await fetch('/api/resumes');
      const data = await res.json();
      const sel = document.getElementById('resumeSelect');
      const list = data.resumes || [];
      const fmtResume = r => r === 'Sai_Goutham_Goureddy_Resume.pdf' ? 'Backend Java Resume' : (r === 'Sai_Goutham_Goureddy_AI_Platform_Engineer_Resume.pdf' ? 'AI Platform Engineer Resume' : r.replace('Sai_Goutham_Goureddy_','').replace('.pdf','').replace(/_/g,' '));
  sel.innerHTML = '<option value="AUTO_TAILOR">Auto-Tailor per Job (Gemini)</option>' + list.map(r => `<option value="${esc(r)}">${esc(fmtResume(r))}</option>`).join('');
    }

    async function runApplyAllReady(dryRun) {
      const resume = document.getElementById('resumeSelect').value;
      if (!dryRun) {
        const cntText = lastReadyCount ? (lastReadyCount + ' ') : '';
        if (!confirm('Apply LIVE to ' + cntText + 'Ready jobs using ' + resume + '?')) return;
      }
      const res = await fetch('/api/jobs/apply-ready', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({dry_run: dryRun, resume: resume, max_jobs: 10})
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || 'Could not start Ready batch.');
        return;
      }
      pollActivity();
      loadJobs();
    }

    async function stopBatch() {
      await fetch('/api/jobs/stop-batch', { method: 'POST' });
      pollActivity();
    }

    let wasRunning = false;
let currentAction = null;
  let lastActionKey = null;

  function playNoticeTone() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(587.33, ctx.currentTime);
      osc.frequency.setValueAtTime(880, ctx.currentTime + 0.14);
      gain.gain.setValueAtTime(0.08, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.38);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.4);
    } catch (_) {}
  }

  function openLiveFirefox() {
    const btn = document.getElementById('vncBtn');
    if (btn && btn.href) window.open(btn.href, '_blank');
  }

  async function retryActionApply() {
    if (!currentAction) return;
    const jid = currentAction.job_id;
    await dismissActionBanner();
    await runApply(jid, false);
  }

  async function markActionSubmitted() {
    if (!currentAction) return;
    const jid = currentAction.job_id;
    await updateStatus(jid, 'submitted', 'Completed manually via Live Firefox');
    await dismissActionBanner();
  }

  async function dismissActionBanner() {
    currentAction = null;
    lastActionKey = null;
    const b = document.getElementById('actionBanner');
    if (b) b.style.display = 'none';
    await fetch('/api/activity/clear-action', { method: 'POST' });
  }

  function renderActionBanner(na) {
    const b = document.getElementById('actionBanner');
    if (!b) return;
    if (!na) {
      currentAction = null;
      lastActionKey = null;
      b.style.display = 'none';
      return;
    }
    currentAction = na;
    document.getElementById('actionTitle').textContent = 'Needs Your Action — ' + (na.company || '') + ': ' + (na.title || '');
    document.getElementById('actionReason').textContent = na.reason || '';
    const link = document.getElementById('actionPostingLink');
    if (link) link.href = na.url || '#';
    b.style.display = 'block';
    const key = (na.job_id || '') + '|' + (na.reason || '');
    if (key !== lastActionKey) {
      lastActionKey = key;
      playNoticeTone();
    }
  }

  async function pollActivity() {
      const res = await fetch('/api/activity');
      const a = await res.json();
  renderActionBanner(a.needs_action || null);
    if (wasRunning && !a.running) { loadJobs(); }
  wasRunning = Boolean(a.running);
      const stopBtn = document.getElementById('stopBatchBtn');
      if (stopBtn) stopBtn.style.display = a.running ? 'inline-block' : 'none';
      document.getElementById('act-badge').textContent = a.running
        ? `Running (${a.dry_run ? 'DRY RUN' : 'LIVE'}): ${a.company}`
        : `Status: ${a.status}`;
      if (a.logs && a.logs.length) {
        const box = document.getElementById('act-logs');
        box.textContent = a.logs.join('\\n');
        box.scrollTop = box.scrollHeight;
      }
    }

    async function openProfile() {
      document.getElementById('profileModal').style.display = 'flex';
      const res = await fetch('/api/profile');
      const p = await res.json();
      const rows = Object.entries(p.answers || {}).map(([k, v]) =>
        `<tr><td style="font-weight:600;white-space:nowrap;">${esc(k)}</td><td>${esc(v)}</td></tr>`
      ).join('');
      document.getElementById('profileContent').innerHTML = `
        <div style="margin-bottom:10px;"><strong>Model:</strong> ${esc(p.model)} · <strong>Key:</strong> ${p.key_configured ? 'Configured' : 'Missing'}</div>
        <div style="margin-bottom:12px;"><strong>Goals:</strong> ${esc(p.goals)}</div>
        <table><thead><tr><th>Field</th><th>Saved Answer</th></tr></thead><tbody>${rows}</tbody></table>
      `;
    }

    loadResumes();
    loadJobs();
    pollActivity();
    setInterval(pollActivity, 3000);
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return DASHBOARD_HTML


def run() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("aihawk.web:app", host="0.0.0.0", port=port, reload=False)


if __name__ == "__main__":
    run()
