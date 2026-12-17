"""Web UI for jobradar.

Serves a single page that shows every tracked job as a tile, tinted by how well
it matches the resume, and streams a live scan over Server-Sent Events so tiles
light up as they are scored.
"""
from __future__ import annotations

import json
import mimetypes
import queue
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import sheet, sources
from ..cursor import CursorError
from ..db import is_postgres, resolve_db_target
from ..llm import RateLimited
from ..main import (PROFILE_CACHE, ROOT, boards_due, cmd_digest, details_report, ensure_config,
                    fetch_boards, get_profile, get_scorer, load_config, select_jobs, start_crawl)
from ..resume import build_details, extract_text, parse_details
from ..relevance import apply_cap as apply_relevance_cap
from ..seniority import apply_cap
from ..store import STATUSES, Store

STATIC = Path(__file__).parent / "static"
# The page loads as ES modules (app.js, store.js), which browsers run only when
# served as JavaScript; some Windows registries map .js to text/plain.
mimetypes.add_type("text/javascript", ".js")


@asynccontextmanager
async def lifespan(_app):
    # Only the running server starts the scan-and-email timer; tests that
    # import this module never do.
    threading.Thread(target=_auto_loop, daemon=True, name="auto-email").start()
    yield


app = FastAPI(title="Job Radar", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

_state = {"scanning": False, "started": 0.0}
_lock = threading.Lock()


def cfg():
    path = ensure_config(ROOT / "config.yaml")
    return load_config(path, include_companies=False)


_DEFAULT_CFG_FN = cfg


def _scan_cfg():
    if cfg is not _DEFAULT_CFG_FN:
        return cfg()
    path = ensure_config(ROOT / "config.yaml")
    return load_config(path, include_companies=True)


def store():
    return Store.open(ROOT)


def _raw_config() -> dict:
    path = ensure_config(ROOT / "config.yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _write_raw_config(data: dict) -> None:
    path = ROOT / "config.yaml"
    content = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)
    tmp = ROOT / ".config.yaml.tmp"
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        # Single-file Docker bind mounts cannot be atomically replaced (EBUSY).
        tmp.unlink(missing_ok=True)
        path.write_text(content, encoding="utf-8")


def _resolve_resume_path(c: dict) -> Path:
    raw = str(c.get("resume_path") or "resume.pdf")
    p = Path(raw)
    return p if p.is_absolute() else ROOT / p


def _list_resumes(current: str = "") -> list[str]:
    res_dir = ROOT / "resumes"
    found: list[str] = []
    if res_dir.is_dir():
        for p in sorted(res_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in {".pdf", ".docx", ".txt"}:
                found.append(f"resumes/{p.name}")
    if current and current not in found:
        cur_path = Path(current) if Path(current).is_absolute() else ROOT / current
        if cur_path.is_file():
            found.insert(0, current)
    return found


def _invalidate_resume_cache(details_only: bool = False) -> None:
    for p in ((ROOT / ".resume_details.json",) if details_only
              else (ROOT / ".resume_details.json", PROFILE_CACHE)):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


@app.get("/")
def index():
    return FileResponse(str(STATIC / "index.html"))


# --- application history ------------------------------------------------------

class StatusIn(BaseModel):
    status: str
    notes: str | None = None


class ApplicationIn(BaseModel):
    company: str
    title: str = ""
    url: str = ""
    status: str = "applied"
    notes: str = ""
    location: str = ""


@app.get("/history")
def history_page():
    return FileResponse(str(STATIC / "history.html"))


@app.get("/api/statuses")
def statuses():
    return {"statuses": list(STATUSES)}


def _to_sheet(s: Store, app_id: int, was: str | None) -> str:
    """A move to "applied" also goes into the Google Sheet tracker (sheet.py).
    Returns what happened there, "" when nothing was sent."""
    row = s.db.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
    if row is None or row["status"] != "applied" or was == "applied" or not sheet.enabled():
        return ""
    job = s.db.execute("SELECT * FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
    skills = cfg().get("skills") or {}
    mine = list(skills.get("top") or []) + list(skills.get("good") or [])
    return sheet.record_applied(sheet.entry(dict(row), dict(job) if job else None, mine))


@app.post("/api/jobs/{job_id}/status")
def job_status(job_id: str, body: StatusIn):
    s = store()
    before = s.application_for(job_id)
    try:
        app_id = s.set_job_status(job_id, body.status, body.notes)
    except KeyError:
        raise HTTPException(404, "no such job")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": app_id, "status": body.status,
            "sheet": _to_sheet(s, app_id, before["status"] if before else None)}


@app.get("/api/applications")
def applications():
    s = store()
    out = []
    for r in s.applications():
        row = dict(r)
        row["events"] = [dict(e) for e in s.events(r["id"])]
        out.append(row)
    return {"applications": out, "statuses": list(STATUSES)}


@app.post("/api/applications")
def add_application(body: ApplicationIn):
    if not body.company.strip():
        raise HTTPException(400, "company is required")
    s = store()
    try:
        app_id = s.add_application(body.company, body.title, body.url, body.status,
                                   notes=body.notes, location=body.location)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": app_id, "sheet": _to_sheet(s, app_id, None)}


@app.patch("/api/applications/{app_id}")
def update_application(app_id: int, body: StatusIn):
    s = store()
    before = s.db.execute("SELECT status FROM applications WHERE id = ?", (app_id,)).fetchone()
    try:
        s.update_application(app_id, body.status, body.notes)
    except KeyError:
        raise HTTPException(404, "no such application")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": app_id, "status": body.status,
            "sheet": _to_sheet(s, app_id, before["status"] if before else None)}


@app.delete("/api/applications/{app_id}")
def delete_application(app_id: int):
    store().delete_application(app_id)
    return {"deleted": app_id}


# --- AI apply engine ------------------------------------------------------------

_engine = None


def engine():
    """One engine per server: it owns the browser window."""
    global _engine
    if _engine is None:
        import os
        from ..apply.engine import Engine
        # JOBRADAR_APPLY_DRY_RUN=1: fill every page but stop before Submit.
        _engine = Engine(ROOT, llm_factory=lambda: get_scorer(cfg()),
                         dry_run=bool(os.environ.get("JOBRADAR_APPLY_DRY_RUN")))
    return _engine


class QueueIn(BaseModel):
    job_ids: list[str]


class ResumeIn(BaseModel):
    answer: str | None = None


def _apply_settings() -> dict:
    from ..apply.answers import Profile
    try:
        return Profile(ROOT).engine
    except FileNotFoundError:
        return {}


@app.get("/apply")
def apply_page():
    return FileResponse(str(STATIC / "apply.html"))


@app.post("/api/apply/queue")
def apply_enqueue(body: QueueIn):
    """Add jobs to the apply queue. A job below min_match_score_to_apply, at a
    company in skip_companies, or already applied to is refused with why."""
    s, rules = store(), _apply_settings()
    s.expire_old(float(cfg().get("expire_after_days", 45) or 0))   # old ones are refused as expired
    floor = rules.get("min_match_score_to_apply")
    skip = {c.lower() for c in rules.get("skip_companies") or []}
    added, refused = [], []
    for jid in body.job_ids:
        job = s.db.execute("SELECT company, title, score FROM jobs WHERE id = ?", (jid,)).fetchone()
        if job is None:
            refused.append({"id": jid, "why": "no such job"})
            continue
        if job["company"].lower() in skip:
            refused.append({"id": jid, "why": f"{job['company']} is in skip_companies"})
            continue
        if floor is not None and job["score"] is not None and job["score"] < float(floor):
            refused.append({"id": jid, "why": f"match {job['score']}/10 is below {floor}"})
            continue
        try:
            s.enqueue(jid)
            added.append(jid)
        except ValueError as e:
            refused.append({"id": jid, "why": str(e)})
    return {"added": added, "refused": refused}


@app.delete("/api/apply/queue/{app_id}")
def apply_dequeue(app_id: int):
    s = store()
    row = s.db.execute("SELECT status FROM applications WHERE id = ?", (app_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "not in the queue")
    if row["status"] in ("applying", "needs_you"):
        raise HTTPException(409, "being applied to now - use Skip")
    s.update_application(app_id, "not_applied", notes="removed from the apply queue")
    return {"removed": app_id}


@app.get("/api/apply/state")
def apply_state():
    s = store()
    queue = [dict(r) for r in s.apply_queue()]
    for q in queue:
        q.pop("notes", None)
    return {"engine": engine().snapshot(), "queue": queue,
            "done": [dict(r) for r in s.engine_done(20)],
            "settings": _apply_settings()}


@app.get("/api/apply/screen.jpg")
def apply_screen():
    from fastapi.responses import Response
    img = engine().screen()
    if not img:
        raise HTTPException(404, "no picture yet")
    return Response(img, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/apply/start")
def apply_start():
    return {"started": engine().start()}


@app.post("/api/apply/arrange")
def apply_arrange():
    """Put the engine's Chrome window on the left half of the screen."""
    return {"placed": engine().place_left()}


@app.post("/api/apply/stop")
def apply_stop():
    engine().stop()
    return {"stopping": True}


@app.post("/api/apply/resume")
def apply_resume(body: ResumeIn):
    engine().resume(body.answer)
    return {"resumed": True}


@app.post("/api/apply/skip")
def apply_skip():
    engine().skip()
    return {"skipping": True}


@app.get("/api/apply/proof/{app_id}")
def apply_proof(app_id: int):
    row = store().db.execute("SELECT proof FROM applications WHERE id = ?", (app_id,)).fetchone()
    if row is None or not row["proof"]:
        raise HTTPException(404, "no screenshot")
    path = (ROOT / row["proof"]).resolve()
    if ROOT.resolve() not in path.parents or not path.exists():
        raise HTTPException(404, "no screenshot")
    return FileResponse(str(path))


@app.get("/api/skills")
def skills():
    """Resume skills ranked most-done first, and what MERN / Python jobs ask for."""
    from ..skill import report_for
    try:
        return report_for(ROOT, cfg(), store())
    except Exception as e:  # noqa: BLE001 - no resume: an empty panel, not a 500
        return {"skills": [], "tracks": [], "error": f"{type(e).__name__}: {e}"[:200]}


@app.get("/api/profile")
def profile():
    c = cfg()
    resume_path = _resolve_resume_path(c)
    stamp = resume_path.stat().st_mtime if resume_path.exists() else 0
    cache = ROOT / ".resume_details.json"
    if cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if (cached.get("name")
                    and cached.get("path") == str(resume_path)
                    and cached.get("mtime") == stamp):
                return cached
        except (OSError, ValueError):
            pass
    if not resume_path.exists():
        return {"name": "", "headline": "", "location": "", "experience": [],
                "resume_path": str(c.get("resume_path") or ""),
                "error": "No resume uploaded yet — upload a PDF, DOCX, or TXT resume."}
    try:
        text = extract_text(resume_path)
    except Exception as e:  # noqa: BLE001 - unreadable resume
        return {"name": "", "headline": "", "location": "", "experience": [],
                "resume_path": str(c.get("resume_path") or ""),
                "error": f"{type(e).__name__}: {e}"[:200]}

    # Reading a name off a resume does not need a model. Parse locally first so
    # the panel is populated with scoring off, then let a model refine it.
    details = parse_details(text)
    try:
        scorer = get_scorer(c)
        if scorer is not None and hasattr(scorer, "complete"):
            better = build_details(text, scorer)
            if better.get("name"):
                details = better
    except Exception as e:  # noqa: BLE001 - keep the local parse, note why
        details["error"] = f"{type(e).__name__}: {e}"[:200]
    details["resume_path"] = str(c.get("resume_path") or "")
    if details.get("name"):
        cache.write_text(json.dumps({**details, "path": str(resume_path), "mtime": stamp}),
                         encoding="utf-8")
    return details


_ALLOWED_RESUME_EXTS = {".pdf", ".docx", ".txt"}
_MAX_RESUME_BYTES = 10 * 1024 * 1024


async def _read_upload(request: Request) -> tuple[str, bytes]:
    ctype = request.headers.get("content-type", "")
    if "multipart/form-data" in ctype.lower():
        try:
            form = await request.form()
            up = form.get("file")
            if up is not None and hasattr(up, "read"):
                return (up.filename or "resume.pdf"), await up.read()
        except (AssertionError, RuntimeError):
            pass
        body = await request.body()
        from email.parser import BytesParser
        from email.policy import default as email_default
        msg = BytesParser(policy=email_default).parsebytes(
            f"Content-Type: {ctype}\r\n\r\n".encode("latin-1") + body
        )
        for part in msg.iter_parts():
            fn = part.get_filename()
            if part.get_param("name", header="content-disposition") == "file" or fn:
                return (fn or "resume.pdf"), part.get_payload(decode=True) or b""
    raise HTTPException(400, "upload requires multipart/form-data with a 'file' field")


@app.post("/api/resume")
async def upload_resume(request: Request):
    """Upload a resume file onto the server/compute instance and make it active."""
    filename, data = await _read_upload(request)
    if not data:
        raise HTTPException(400, "uploaded file is empty")
    if len(data) > _MAX_RESUME_BYTES:
        raise HTTPException(413, "resume file exceeds 10 MB limit")

    orig = Path(filename or "resume.pdf")
    ext = orig.suffix.lower()
    if ext not in _ALLOWED_RESUME_EXTS:
        raise HTTPException(400, "unsupported file type (use .pdf, .docx, or .txt)")

    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", orig.stem).strip("._-") or "resume"
    safe_name = f"{stem}{ext}"
    resumes_dir = ROOT / "resumes"
    resumes_dir.mkdir(parents=True, exist_ok=True)
    dest = resumes_dir / safe_name
    dest.write_bytes(data)

    try:
        text = extract_text(dest)
    except Exception as e:  # noqa: BLE001
        dest.unlink(missing_ok=True)
        raise HTTPException(400, f"could not read {safe_name}: {e}") from e
    if not (text or "").strip():
        dest.unlink(missing_ok=True)
        raise HTTPException(400, f"{safe_name} contained no readable text")

    rel_path = f"resumes/{safe_name}"
    raw = _raw_config()
    raw["resume_path"] = rel_path
    _write_raw_config(raw)
    _invalidate_resume_cache(details_only=False)
    return {
        "ok": True,
        "resume_path": rel_path,
        "filename": safe_name,
        "resumes": _list_resumes(rel_path),
        "profile": profile(),
    }


def _clean_str_list(items) -> list[str]:
    if isinstance(items, str):
        items = [x.strip() for x in items.split(",")]
    if not isinstance(items, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = str(item or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


class RoleConfigIn(BaseModel):
    name: str
    priority: int = 3
    bonus: float = 0
    match: list[str] = []


class ConfigUpdateIn(BaseModel):
    resume_path: str | None = None
    candidate_notes: str | None = None
    skills_top: list[str] | None = None
    skills_good: list[str] | None = None
    max_required_years: int | None = None
    clear_max_required_years: bool = False
    locations: list[str] | None = None
    title_include: list[str] | None = None
    title_exclude: list[str] | None = None
    title_exclude_words: list[str] | None = None
    blocked_companies: list[str] | None = None
    roles: list[RoleConfigIn] | None = None
    skill_match_enabled: bool | None = None
    skill_match_min_skills: int | None = None
    discovery_enabled: bool | None = None
    discovery_queries: list[str] | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    llm_min_score: float | None = None
    daily_token_limit: int | None = None
    prune_after_days: float | None = None
    expire_after_days: float | None = None
    auto_email_hours: float | None = None


def _editable_config(raw: dict) -> dict:
    f = raw.get("filters") or {}
    sk = raw.get("skills") or {}
    sm = f.get("skill_match") or {}
    disc = raw.get("discovery") or {}
    llm = raw.get("llm") or {}
    auto = raw.get("auto_email") or {}
    resume_rel = str(raw.get("resume_path") or "")
    return {
        "resume_path": resume_rel,
        "resumes": _list_resumes(resume_rel),
        "storage_backend": "postgres" if is_postgres(resolve_db_target(ROOT, raw)) else "sqlite",
        "candidate_notes": raw.get("candidate_notes") or "",
        "skills": {
            "top": list(sk.get("top") or []),
            "good": list(sk.get("good") or []),
        },
        "filters": {
            "max_required_years": f.get("max_required_years"),
            "locations": list(f.get("locations") or []),
            "title_include": list(f.get("title_include") or []),
            "title_exclude": list(f.get("title_exclude") or []),
            "title_exclude_words": list(f.get("title_exclude_words") or []),
            "blocked_companies": list(f.get("blocked_companies") or []),
            "roles": [
                {
                    "name": r.get("name", ""),
                    "priority": int(r.get("priority", 9)),
                    "bonus": float(r.get("bonus", 0)),
                    "match": list(r.get("match") or []),
                }
                for r in (f.get("roles") or [])
            ],
            "skill_match": {
                "enabled": bool(sm.get("enabled", False)),
                "min_skills": int(sm.get("min_skills", 3)),
            },
        },
        "discovery": {
            "enabled": bool(disc.get("enabled", True)),
            "queries": list(disc.get("queries") or []),
        },
        "llm": {
            "provider": llm.get("provider", "none"),
            "model": llm.get("model", ""),
            "min_score": llm.get("min_score", 6),
            "daily_token_limit": llm.get("daily_token_limit", 90000),
        },
        "prune_after_days": float(raw.get("prune_after_days", 7)),
        "expire_after_days": float(raw.get("expire_after_days", 45)),
        "auto_email_hours": float(auto.get("every_hours", 2)),
    }


@app.get("/api/config")
def get_config():
    return _editable_config(_raw_config())


@app.put("/api/config")
def update_config(body: ConfigUpdateIn):
    raw = _raw_config()
    old_resume = raw.get("resume_path")

    if body.resume_path is not None:
        cand = body.resume_path.strip()
        if cand:
            p = (Path(cand) if Path(cand).is_absolute() else ROOT / cand).resolve()
            if ROOT.resolve() not in p.parents and p != ROOT.resolve():
                raise HTTPException(400, "resume_path must stay inside the app directory")
            if not p.is_file():
                raise HTTPException(404, f"resume not found: {cand}")
            raw["resume_path"] = cand

    if body.candidate_notes is not None:
        raw["candidate_notes"] = body.candidate_notes.strip()

    skills = dict(raw.get("skills") or {})
    if body.skills_top is not None:
        skills["top"] = _clean_str_list(body.skills_top)
    if body.skills_good is not None:
        skills["good"] = _clean_str_list(body.skills_good)
    raw["skills"] = skills

    f = dict(raw.get("filters") or {})
    if body.clear_max_required_years:
        f["max_required_years"] = None
    elif body.max_required_years is not None:
        if body.max_required_years < 0:
            raise HTTPException(400, "max_required_years must be >= 0")
        f["max_required_years"] = int(body.max_required_years)
    if body.locations is not None:
        f["locations"] = _clean_str_list(body.locations)
    if body.title_include is not None:
        f["title_include"] = _clean_str_list(body.title_include)
    if body.title_exclude is not None:
        f["title_exclude"] = _clean_str_list(body.title_exclude)
    if body.title_exclude_words is not None:
        f["title_exclude_words"] = _clean_str_list(body.title_exclude_words)
    if body.blocked_companies is not None:
        f["blocked_companies"] = _clean_str_list(body.blocked_companies)
    if body.roles is not None:
        cleaned_roles = []
        for r in body.roles:
            name = r.name.strip()
            match = _clean_str_list(r.match)
            if name and match:
                cleaned_roles.append({
                    "name": name,
                    "priority": int(r.priority),
                    "bonus": float(r.bonus) if r.bonus % 1 else int(r.bonus),
                    "match": match,
                })
        f["roles"] = cleaned_roles
    if body.skill_match_enabled is not None or body.skill_match_min_skills is not None:
        sm = dict(f.get("skill_match") or {})
        if body.skill_match_enabled is not None:
            sm["enabled"] = bool(body.skill_match_enabled)
        if body.skill_match_min_skills is not None:
            sm["min_skills"] = max(1, int(body.skill_match_min_skills))
        f["skill_match"] = sm
    raw["filters"] = f

    if body.discovery_enabled is not None or body.discovery_queries is not None:
        disc = dict(raw.get("discovery") or {})
        if body.discovery_enabled is not None:
            disc["enabled"] = bool(body.discovery_enabled)
        if body.discovery_queries is not None:
            disc["queries"] = _clean_str_list(body.discovery_queries)
        raw["discovery"] = disc

    llm = dict(raw.get("llm") or {})
    if body.llm_provider is not None:
        llm["provider"] = body.llm_provider.strip() or "none"
    if body.llm_model is not None:
        llm["model"] = body.llm_model.strip()
    if body.llm_min_score is not None:
        if not 0 <= body.llm_min_score <= 10:
            raise HTTPException(400, "min_score must be between 0 and 10")
        llm["min_score"] = float(body.llm_min_score) if body.llm_min_score % 1 else int(body.llm_min_score)
    if body.daily_token_limit is not None:
        llm["daily_token_limit"] = max(0, int(body.daily_token_limit))
    raw["llm"] = llm

    if body.prune_after_days is not None:
        if body.prune_after_days < 0:
            raise HTTPException(400, "prune_after_days must be >= 0")
        raw["prune_after_days"] = float(body.prune_after_days) if body.prune_after_days % 1 else int(body.prune_after_days)
    if body.expire_after_days is not None:
        if body.expire_after_days < 0:
            raise HTTPException(400, "expire_after_days must be >= 0")
        raw["expire_after_days"] = float(body.expire_after_days) if body.expire_after_days % 1 else int(body.expire_after_days)
    if body.auto_email_hours is not None:
        auto = dict(raw.get("auto_email") or {})
        hrs = max(0.0, float(body.auto_email_hours))
        auto["every_hours"] = hrs if hrs % 1 else int(hrs)
        raw["auto_email"] = auto

    _write_raw_config(raw)
    if raw.get("resume_path") != old_resume:
        _invalidate_resume_cache(details_only=False)
    return {"ok": True, "config": _editable_config(raw)}


@app.get("/api/state")
def state():
    c, s = cfg(), store()
    rows = s.db.execute(
        """SELECT id, company, title, url, location, score, reason, domain, source,
                  breakdown, posted_at, first_seen, closed_at, experience, role, role_rank, role_bonus,
                  work_mode, employment_type, salary, closes_at, first_posted, skills, skills_nice,
                  (SELECT a.status FROM applications a WHERE a.job_id = jobs.id
                   ORDER BY a.updated_at DESC LIMIT 1) AS app_status
           FROM jobs
           WHERE closed_at IS NULL          -- an expired posting is not a job
           ORDER BY score + role_bonus DESC NULLS LAST, role_rank, company, title"""
    ).fetchall()
    jobs = _mosaic([dict(r) for r in rows], limit=4000)
    scored = [j for j in jobs if j["score"] is not None]
    threshold = c.get("llm", {}).get("min_score", 6)
    # Companies tile: boards read successfully out of every company in the DB.
    listed_cfg = c.get("companies") or []
    if listed_cfg:
        listed = {e["name"] for e in listed_cfg}
        read = listed & set(s.board_ages())
        crawled_count, listed_count = len(read), len(listed)
    else:
        listed_count = s.db.execute(
            "SELECT COUNT(*) FROM companies WHERE enabled = 1 AND board != 'other'"
        ).fetchone()[0]
        crawled_count = s.db.execute(
            "SELECT COUNT(*) FROM boards b WHERE EXISTS ("
            "SELECT 1 FROM companies c WHERE c.name = b.company AND c.enabled = 1 AND c.board != 'other')"
        ).fetchone()[0]
    return {
        "jobs": jobs,
        "companies": [e["name"] for e in listed_cfg],
        "crawls": s.recent_crawls(8),
        "stats": {
            "crawled": crawled_count,
            "listed": listed_count,
            "in_db": s.db.execute("SELECT COUNT(*) FROM companies").fetchone()[0],
            "checked": len(scored),
            "total": len(jobs),
            "closed": s.db.execute(
                "SELECT COUNT(*) FROM jobs WHERE closed_at IS NOT NULL").fetchone()[0],
            "would_hire": len([j for j in scored if j["score"] >= threshold]),
            "avg": round(sum(j["score"] for j in scored) / len(scored) / 10, 2) if scored else 0,
            "threshold": threshold,
        },
        "scanning": _state["scanning"],
        "scan_days": _state.get("days", 0),
        "scan_started": _state.get("started", 0),
        "scoring": c.get("llm", {}).get("provider", "none") not in ("none", None, ""),
        "storage": "postgres" if is_postgres(resolve_db_target(ROOT, c)) else "sqlite",
        "resume_path": str(c.get("resume_path") or ""),
    }


def _mosaic(jobs: list[dict], limit: int) -> list[dict]:
    """Round-robin the jobs across companies.

    Straight SQL order groups every Stripe role together, which reads as a block
    of identical logos. Dealing one job per company at a time gives the grid its
    mosaic look and puts every company on screen early. Scored jobs are dealt
    first so results stay visible near the top.
    """
    from collections import OrderedDict, deque

    buckets: OrderedDict[str, deque] = OrderedDict()
    for j in sorted(jobs, key=lambda x: (x["score"] is None, -(x["score"] or 0))):
        buckets.setdefault(j["company"], deque()).append(j)

    out: list[dict] = []
    while buckets and len(out) < limit:
        for company in list(buckets):
            if not buckets[company]:
                del buckets[company]
                continue
            out.append(buckets[company].popleft())
            if len(out) >= limit:
                break
    return out


def _scan_events(limit: int, full: bool = False, days: int = 0, smart: bool = False):
    """Generator of SSE events. Fetching and scoring run side by side: one
    thread fetches every company and saves the jobs a group at a time, a
    second scores whatever has been saved, so neither waits on the other.
    days: only jobs posted in the last `days` days are scored (the page's
    "posted" filter); every job is still saved, so none looks closed."""
    c = _scan_cfg()
    started = time.time()
    q: queue.Queue = queue.Queue()

    def emit(kind, **data):
        q.put(f"data: {json.dumps({'type': kind, **data})}\n\n")

    saved = threading.Event()        # a group was saved: there may be jobs to score
    fetched_all = threading.Event()  # no more groups are coming
    halt = threading.Event()         # the scan failed: scoring stops too
    desc: dict[str, str] = {}        # descriptions read this scan, for the scorer
    prog = {"batch": 0, "batches": 1, "scored": 0}

    def score_loop():
        # sqlite3 connections are bound to the thread that created them, so
        # scoring opens its own rather than sharing the fetch thread's.
        s = store()
        tried: set[str] = set()      # one try per scan; a job the model drops waits for the next
        try:
            scorer = get_scorer(c)
            prof = get_profile(c, scorer)
            # A batched backend (Cursor) judges many postings per agent run, so
            # chunk; a per-job backend gets chunks of one and behaves as before.
            batched = hasattr(scorer, "score_batch")
            per = int(c.get("llm", {}).get("batch_size", getattr(scorer, "batch_size", 25)))
            while not halt.is_set():
                # Read before querying: a group saved after this is caught next pass.
                last = fetched_all.is_set()
                remaining = limit - len(tried)
                if remaining <= 0:
                    return
                since = time.time() - days * 86400 if days else 0
                rows = s.unscored(min(per, remaining), exclude_ids=tried, posted_since=since)
                if not rows:
                    if last:
                        return
                    saved.wait(5)
                    saved.clear()
                    continue
                tried.update(r["id"] for r in rows)
                emit("scoring", count=len(rows), backlog=s.unscored_count(),
                     batch=prog["batch"], batches=prog["batches"])
                chunks = ([rows[i:i + per] for i in range(0, len(rows), per)]
                          if batched else [[r] for r in rows])
                for group in chunks:
                    if halt.is_set():
                        return
                    payload = []
                    for row in group:
                        job = dict(row)
                        job["description"] = desc.get(row["id"]) or row["description"] or ""
                        payload.append(job)
                    emit("looking", id=group[0]["id"], company=group[0]["company"],
                         title=(f"scoring {len(group)} jobs" if len(group) > 1
                                else group[0]["title"]),
                         domain=group[0]["domain"] or "")
                    if batched:
                        results = scorer.score_batch(prof, payload)
                    else:
                        results = {group[0]["id"]: scorer.score(prof, payload[0])}
                    for row in group:
                        if row["id"] not in results:
                            continue            # dropped by the model: retried next run
                        score, reason, breakdown = results[row["id"]]
                        # Same code-enforced gates as the CLI scan.
                        score, reason = apply_cap(score, row["title"], reason)
                        score, reason = apply_relevance_cap(score, breakdown, reason)
                        s.save_score(row["id"], score, reason, breakdown)
                        prog["scored"] += 1
                        emit("scored", id=row["id"], score=score, reason=reason,
                             breakdown=breakdown, company=row["company"], title=row["title"],
                             domain=row["domain"] or "", url=row["url"] or "")
        except (RateLimited, CursorError) as e:
            # Out of quota: fetching carries on so every job is found; the rest
            # get scored on a later run.
            emit("throttled", message=str(e), scored=prog["scored"])
        except Exception as e:  # noqa: BLE001 - fetching carries on without scores
            emit("error", message=f"scoring stopped: {type(e).__name__}: {e}"[:300])

    report = details_report(c)       # every posting this scan reads, per board
    prune_days = float(c.get("prune_after_days", 7) or 0)

    def work():
        s = store()
        crawl = None
        scoring = None
        pruned_total = 0
        try:
            # Remove jobs older than prune_after_days (default 7 days) before
            # scoring so stale postings never consume LLM tokens.
            pruned_total += s.prune_old_jobs(prune_days)
            if pruned_total:
                emit("pruned", count=pruned_total, days=prune_days)

            # Same rules as cmd_scan: skip boards read within refresh_hours,
            # unless full (the web Scan button always asks for full).
            fresh = set() if full or smart else s.fresh_boards(float(c.get("refresh_hours", 0) or 0))
            entries = boards_due(c, s, fresh, full, smart=smart)
            crawl = start_crawl(c, s, "web", fresh, entries)
            size = int(c.get("scan_batch", 50) or 50)
            prog["batches"] = max(1, -(-len(entries) // size))
            if c.get("llm", {}).get("provider", "none") != "none":
                scoring = threading.Thread(target=score_loop, daemon=True, name="scan-score")
                scoring.start()
            checked = 0

            def begin():
                prog["batch"] += 1
                k = prog["batch"]
                first = (k - 1) * size + 1
                emit("batch", index=k, count=prog["batches"],
                     companies=min(size, len(entries) - first + 1), first=first,
                     last=min(k * size, len(entries)), total=len(entries))

            def save(group):
                """Filter and save one group of fetched companies (scan_batch,
                default 50), so results show up group by group."""
                nonlocal checked, pruned_total
                k = prog["batch"]
                all_jobs, healthy, counts = [], [], {}
                for entry, jobs, err in group:
                    if not err:
                        healthy.append(entry["name"])
                        counts[entry["name"]] = len(jobs)
                        all_jobs.extend(jobs)
                disc = c.get("discovery", {})
                if k == 1 and disc.get("enabled"):
                    jobs, _ = sources.discover(disc.get("queries", []), disc.get("max_per_query", 40))
                    all_jobs.extend(jobs)
                    emit("fetch", company="discovery", count=len(jobs), error="")

                kept = select_jobs(all_jobs, c, s, days, report=report)
                for j in kept:
                    desc[j["id"]] = j["description"]
                new = s.upsert(kept)
                closed = s.mark_closed(healthy)
                s.expire_old(float(c.get("expire_after_days", 45) or 0))
                pruned_now = s.prune_old_jobs(prune_days)
                if pruned_now:
                    pruned_total += pruned_now
                    emit("pruned", count=pruned_total, days=prune_days)
                for name in healthy:
                    s.mark_fetched(name, counts[name])
                s.link_applications()
                s.add_to_crawl(crawl, ok=len(healthy), failed=len(group) - len(healthy),
                               new_jobs=len(new), closed_jobs=len(closed))
                checked += len(group)
                emit("fetched", new=len(new), closed=len(closed), pruned=pruned_total,
                     total=len(kept), skipped=len(fresh), batch=k, batches=prog["batches"],
                     checked=checked, due=len(entries))
                saved.set()

            # One click walks every company. Every fetch slot stays busy for the
            # whole scan, fast and slow sites in their own queues (fetch_boards),
            # and saving a group overlaps fetching the next.
            group = []
            lanes: dict = {}
            boards = fetch_boards(entries, c, s, lanes)
            try:
                for entry, jobs, err in boards:
                    if not group:
                        begin()
                    group.append((entry, jobs, err))
                    emit("fetch", company=entry["name"], count=len(jobs), error=err or "")
                    if len(group) == size:
                        save(group)
                        group = []
            finally:
                boards.close()            # a failed scan stops the queued reads at once
            if group or not entries:
                if not entries:
                    begin()
                save(group)

            fetched_all.set()
            saved.set()
            if scoring is not None:
                scoring.join()
            emit("lanes", fast=lanes.get("fast", 0), slow=lanes.get("slow", 0) + lanes.get("moved", 0),
                 moved=lanes.get("moved", 0))
            emit("details", line=report.line(), **report.summary())
            print(f"scan: {report.line()}", flush=True)
            emit("done", scored=prog["scored"], pruned=pruned_total,
                 elapsed=round(time.time() - started, 1))
        except Exception as e:  # noqa: BLE001 - always close the stream cleanly
            halt.set()
            emit("error", message=f"{type(e).__name__}: {e}"[:300])
        finally:
            fetched_all.set()
            saved.set()
            if scoring is not None:
                scoring.join()
            if crawl is not None:
                s.finish_crawl(crawl)
            from ..skill import invalidate_demand_cache
            invalidate_demand_cache()
            with _lock:
                _state["scanning"] = False
            q.put(None)

    with _lock:
        if _state["scanning"]:
            yield f"data: {json.dumps({'type': 'error', 'message': 'a scan is already running'})}\n\n"
            return
        _state["scanning"] = True
        _state["started"] = started
        _state["days"] = days            # the page's time range, locked until done

    threading.Thread(target=work, daemon=True).start()
    while True:
        item = q.get()
        if item is None:
            break
        yield item


@app.get("/api/search")
def search(q: str = "", limit: int = 4000):
    """Full-text search across title, company, location and description.

    Descriptions are far too large to ship to the browser (thousands of jobs
    x several KB), so matching happens in SQLite and only the ids come back.
    Every word must match somewhere, so extra words narrow the result.
    """
    words = [w for w in q.lower().split() if w][:6]
    if not words:
        return {"ids": None}          # null means "no query", not "no matches"
    s = store()
    clauses = " AND ".join(
        "(LOWER(title) LIKE ? OR LOWER(company) LIKE ? OR LOWER(location) LIKE ?"
        " OR LOWER(COALESCE(description,'')) LIKE ?)" for _ in words)
    params: list[str] = []
    for w in words:
        params.extend([f"%{w}%"] * 4)
    rows = s.db.execute(
        f"SELECT id FROM jobs WHERE closed_at IS NULL AND {clauses} LIMIT ?",
        (*params, limit),
    ).fetchall()
    return {"ids": [r["id"] for r in rows]}


@app.get("/api/scan")
def scan(limit: int = 120, full: bool = False, days: int = 0, smart: bool = False):
    return StreamingResponse(
        _scan_events(limit, full, days, smart),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- scan and email while the app is open ---------------------------------------

AUTO_FILE = ROOT / ".auto_email.json"     # when the last round started


def _log(line: str) -> None:
    """To the start.bat window and to jobradar.log, where the CLI runs log too."""
    stamped = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}"
    print(stamped, flush=True)
    try:
        with open(ROOT / "jobradar.log", "a", encoding="utf-8") as f:
            f.write(stamped + "\n")
    except OSError:
        pass


def _auto_every() -> float:
    """Hours between rounds: auto_email.every_hours in config.yaml, 2 when not
    set, 0 for off. Read every time, so an edit applies without a restart."""
    return float((cfg().get("auto_email") or {}).get("every_hours", 2) or 0)


def _auto_last() -> float:
    try:
        return float(json.loads(AUTO_FILE.read_text())["last"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def _auto_due() -> bool:
    every = _auto_every()
    return every > 0 and time.time() - _auto_last() >= every * 3600


def _auto_round() -> str:
    """What `run.sh run --new-only` does: scan the boards that are due, then
    email the openings that are new since the last email."""
    with _lock:
        busy = _state["scanning"]
    if busy:
        _log("auto: a scan from the page is running; emailing when it ends")
    else:
        _log("auto: scanning")
        for _ in _scan_events(limit=3000):    # the page's scan, nobody watching
            pass
    while _state["scanning"]:
        time.sleep(10)
    return cmd_digest(cfg(), store(), 7, dry_run=False, new_only=True)


def _auto_loop() -> None:
    """Scan and email every auto_email.every_hours while the web app runs. The
    first round starts at once unless one started within that time, so a
    restart does not scan again."""
    while True:
        try:
            if _auto_due():
                started = time.time()
                try:
                    _log("auto: " + _auto_round())
                finally:
                    # Also after a failure: retry at the next round, not every minute.
                    AUTO_FILE.write_text(json.dumps({"last": started}))
        except Exception as e:  # noqa: BLE001 - one bad round must not end the timer
            _log(f"auto: scan and email failed: {type(e).__name__}: {e}")
        time.sleep(60)
