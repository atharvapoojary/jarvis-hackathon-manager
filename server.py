"""FastAPI backend serving index.html and JWT-protected API endpoints."""

from __future__ import annotations

import base64
import html
import json
import os
import re
import secrets
import threading
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import bcrypt
import jwt
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from alarm_service import AlarmManager
from db import (
    add_competition,
    add_task,
    check_and_increment_daily_sync,
    create_user,
    delete_competition,
    delete_task,
    get_all_competitions,
    get_processed_email_ids,
    get_tasks,
    get_user_by_id,
    get_user_by_username,
    get_user_competition_titles,
    init_db,
    mark_emails_processed,
    save_user_gmail_tokens,
    toggle_task,
    update_alarms_enabled,
)
from gemini_search import (
    _extract_json_payload,
    _select_candidate_models,
    search_competition,
)

load_dotenv()

BASE_DIR = Path(__file__).parent
INDEX_HTML = BASE_DIR / "index.html"
ENV_FILE = BASE_DIR / ".env"

JWT_ALGORITHM = "HS256"
JWT_EXPIRY_DAYS = 14
GMAIL_REDIRECT_URI = os.getenv(
    "GOOGLE_REDIRECT_URI",
    "https://jarvis-backend-ds6k.onrender.com/api/gmail/callback",
).strip()
GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
]
GMAIL_SEARCH_QUERY = (
    '(hackathon OR "registration confirmed" OR "gemini" '
    'OR devfolio OR unstop OR devpost OR "submission deadline")'
)
MAX_DAILY_GMAIL_SYNCS = 5


def _load_or_create_jwt_secret() -> str:
    secret = (
        os.getenv("JWT_SECRET_KEY", "").strip()
        or os.getenv("JWT_SECRET", "").strip()
    )
    if secret:
        return secret
    secret = secrets.token_urlsafe(32)
    try:
        with open(ENV_FILE, "a", encoding="utf-8") as f:
            f.write(f"\nJWT_SECRET_KEY={secret}\n")
    except OSError:
        pass
    os.environ["JWT_SECRET_KEY"] = secret
    os.environ["JWT_SECRET"] = secret
    return secret


JWT_SECRET_KEY = _load_or_create_jwt_secret()
JWT_SECRET = JWT_SECRET_KEY
security = HTTPBearer(auto_error=False)
alarm_manager: AlarmManager | None = None

_rate_limit_lock = threading.Lock()
_login_attempts: dict[str, list[float]] = {}
_sync_burst_attempts: dict[str, list[float]] = {}


def _get_client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _enforce_rate_limit(
    bucket: dict[str, list[float]],
    key: str,
    max_requests: int,
    window_seconds: int,
    detail: str,
) -> None:
    now = time.monotonic()
    cutoff = now - window_seconds
    with _rate_limit_lock:
        entries = [ts for ts in bucket.get(key, []) if ts > cutoff]
        if len(entries) >= max_requests:
            bucket[key] = entries
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
            )
        entries.append(now)
        bucket[key] = entries


def _get_alarm_manager() -> AlarmManager:
    global alarm_manager
    if alarm_manager is None:
        alarm_manager = AlarmManager()
    return alarm_manager


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    mgr = _get_alarm_manager()
    mgr.sync_reminders(get_all_competitions())
    yield
    mgr.scheduler.shutdown(wait=False)


app = FastAPI(
    title="Jarvis — Hackathon & Competition Assistant API",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=4, max_length=128)


class DiscoverRequest(BaseModel):
    query: str = Field(..., min_length=1)


class CreateCompetitionRequest(BaseModel):
    name: str = Field(..., min_length=1)
    platform: str = ""
    poster_url: str = ""
    registration_deadline: str = "Open / Not Specified"
    event_start_date: str | None = None
    submission_deadline: str = "Open / Not Specified"
    rules_summary: str = ""
    eligibility: str = ""


class ToggleAlarmRequest(BaseModel):
    alarms_active: bool


class AddTaskRequest(BaseModel):
    title: str = Field(..., min_length=1)


class ToggleTaskRequest(BaseModel):
    is_completed: bool | None = None


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def _verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def _create_token(user_id: int, username: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "username": username,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(days=JWT_EXPIRY_DAYS)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token",
        )
    try:
        payload = jwt.decode(
            credentials.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM]
        )
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        ) from exc

    user = get_user_by_id(user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    return user


def _serialize_competition(comp: dict[str, Any], slot_num: int) -> dict[str, Any]:
    tasks = get_tasks(comp["id"])
    return {
        "id": comp["id"],
        "slot": f"EVENT {slot_num:02d}",
        "name": comp["name"],
        "platform": comp.get("platform", ""),
        "poster_url": comp.get("poster_url", ""),
        "registration_deadline": comp.get("registration_deadline", "Open / Not Specified"),
        "event_start_date": comp.get("event_start_date"),
        "submission_deadline": comp.get("submission_deadline", "Open / Not Specified"),
        "alarms_active": bool(comp.get("alarms_active", 1)),
        "rules_summary": comp.get("rules_summary", ""),
        "eligibility": comp.get("eligibility", ""),
        "tasks": [
            {
                "id": t["id"],
                "title": t["title"],
                "is_completed": bool(t["is_completed"]),
            }
            for t in tasks
        ],
    }


@app.api_route("/health", methods=["GET", "HEAD"])
def root_health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/")
def serve_index() -> FileResponse:
    if not INDEX_HTML.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(INDEX_HTML)


@app.get("/api/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/auth/register")
def register_user(payload: AuthRequest, request: Request) -> dict[str, Any]:
    _enforce_rate_limit(
        _login_attempts,
        f"register:{_get_client_ip(request)}",
        max_requests=10,
        window_seconds=300,
        detail="Too many registration attempts. Please try again in a few minutes.",
    )
    try:
        user = create_user(payload.username, _hash_password(payload.password))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    token = _create_token(user["id"], user["username"])
    return {
        "token": token,
        "username": user["username"],
        "user": {"id": user["id"], "username": user["username"]},
    }


@app.post("/api/auth/login")
def login_user(payload: AuthRequest, request: Request) -> dict[str, Any]:
    _enforce_rate_limit(
        _login_attempts,
        f"login:{_get_client_ip(request)}",
        max_requests=10,
        window_seconds=300,
        detail="Too many login attempts. Please try again in a few minutes.",
    )
    user = get_user_by_username(payload.username)
    if user is None or not _verify_password(payload.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )
    token = _create_token(user["id"], user["username"])
    return {
        "token": token,
        "username": user["username"],
        "user": {"id": user["id"], "username": user["username"]},
    }


@app.get("/api/auth/me")
def auth_me(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return {"user": {"id": current_user["id"], "username": current_user["username"]}}


@app.get("/api/competitions")
def list_competitions(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    rows = get_all_competitions(user_id=current_user["id"])
    total = len(rows)
    items = [
        _serialize_competition(row, total - idx)
        for idx, row in enumerate(rows)
    ]
    return {"competitions": items}


@app.post("/api/discover")
def discover_competition(
    payload: DiscoverRequest,
    _current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        result = search_competition(payload.query)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "name": result.get("name", payload.query.strip()),
        "platform": result.get("platform", ""),
        "poster_url": result.get("poster_url", ""),
        "registration_deadline": result.get("registration_deadline", "Open / Not Specified"),
        "event_start_date": result.get("event_start_date", "Open / Not Specified"),
        "submission_deadline": result.get("submission_deadline", "Open / Not Specified"),
        "rules_summary": result.get("rules_summary", ""),
        "eligibility": result.get("eligibility", ""),
        "sources": result.get("sources", []),
    }


@app.post("/api/competitions")
def create_competition(
    payload: CreateCompetitionRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    comp_id = add_competition(
        name=payload.name,
        platform=payload.platform,
        reg_deadline=payload.registration_deadline,
        sub_deadline=payload.submission_deadline,
        eligibility=payload.eligibility,
        summary=payload.rules_summary,
        image_url=payload.poster_url,
        event_start_date=payload.event_start_date,
        user_id=current_user["id"],
    )
    _get_alarm_manager().sync_reminders(get_all_competitions())
    user_rows = get_all_competitions(user_id=current_user["id"])
    created = next((r for r in user_rows if r["id"] == comp_id), None)
    if created is None:
        raise HTTPException(status_code=500, detail="Failed to retrieve created competition")
    return {"competition": _serialize_competition(created, len(user_rows))}


@app.delete("/api/competitions/{comp_id}")
def remove_competition(
    comp_id: int,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    deleted = delete_competition(comp_id, user_id=current_user["id"])
    if not deleted:
        raise HTTPException(status_code=404, detail="Competition not found")
    _get_alarm_manager().sync_reminders(get_all_competitions())
    return {"ok": True}


@app.patch("/api/competitions/{comp_id}/alarm")
def set_competition_alarm(
    comp_id: int,
    payload: ToggleAlarmRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    updated = update_alarms_enabled(
        comp_id, payload.alarms_active, user_id=current_user["id"]
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Competition not found")
    _get_alarm_manager().sync_reminders(get_all_competitions())
    return {"ok": True, "alarms_active": payload.alarms_active}


@app.post("/api/competitions/{comp_id}/tasks")
def create_task(
    comp_id: int,
    payload: AddTaskRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        task_id = add_task(comp_id, payload.title, user_id=current_user["id"])
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "task": {
            "id": task_id,
            "title": payload.title.strip(),
            "is_completed": False,
        }
    }


@app.post("/api/tasks/{task_id}/toggle")
def toggle_task_endpoint(
    task_id: int,
    payload: ToggleTaskRequest | None = None,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    desired = payload.is_completed if payload is not None else None
    try:
        new_state = toggle_task(
            task_id, is_completed=desired, user_id=current_user["id"]
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "is_completed": new_state}


@app.delete("/api/tasks/{task_id}")
def remove_task(
    task_id: int,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    deleted = delete_task(task_id, user_id=current_user["id"])
    if not deleted:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"ok": True}


@app.post("/api/alarm/test")
def test_alarm(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    mgr = _get_alarm_manager()
    mgr.trigger_alarm(
        f"Jarvis Deadline Alert (@{current_user['username']})",
        "Audible winsound alarm & Windows desktop notification test active.",
    )
    return {"ok": True, "active": mgr.get_active_alarm()}


@app.get("/api/alarm/active")
def get_active_alarm(
    _current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    mgr = _get_alarm_manager()
    return {
        "active": mgr.get_active_alarm(),
        "ringing": mgr.is_ringing(),
    }


@app.post("/api/alarm/dismiss")
def dismiss_alarm(
    _current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    _get_alarm_manager().stop_alarm()
    return {"ok": True}


def _get_google_oauth_config() -> tuple[str, str]:
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise HTTPException(
            status_code=500,
            detail="Google OAuth is not configured on the server (missing GOOGLE_CLIENT_ID or GOOGLE_CLIENT_SECRET).",
        )
    return client_id, client_secret


def _build_google_oauth_flow(state: str | None = None) -> Any:
    from google_auth_oauthlib.flow import Flow

    client_id, client_secret = _get_google_oauth_config()
    client_config = {
        "web": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [GMAIL_REDIRECT_URI],
        }
    }
    flow = Flow.from_client_config(
        client_config,
        scopes=GMAIL_SCOPES,
        state=state,
        redirect_uri=GMAIL_REDIRECT_URI,
        autogenerate_code_verifier=False,
    )
    flow.code_verifier = None
    return flow


def _create_oauth_state(user_id: int) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "purpose": "gmail_oauth",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def _decode_oauth_state(state: str) -> int:
    try:
        payload = jwt.decode(state, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        if payload.get("purpose") != "gmail_oauth":
            raise ValueError("Invalid OAuth state purpose")
        return int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail="Invalid or expired OAuth state."
        ) from exc


def _decode_base64_body(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("utf-8")).decode(
        "utf-8", errors="ignore"
    )


def _extract_email_text(payload: dict[str, Any]) -> str:
    """Extract plain-text body from a Gmail message payload, falling back to stripped HTML."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _walk(part: dict[str, Any]) -> None:
        mime = (part.get("mimeType") or "").lower()
        body_data = (part.get("body") or {}).get("data", "")
        if body_data:
            decoded = _decode_base64_body(body_data)
            if mime == "text/plain":
                plain_parts.append(decoded)
            elif mime == "text/html":
                html_parts.append(decoded)
        for sub in part.get("parts") or []:
            _walk(sub)

    _walk(payload)
    if plain_parts:
        text = "\n".join(plain_parts)
    elif html_parts:
        soup = BeautifulSoup("\n".join(html_parts), "html.parser")
        text = soup.get_text(separator=" ", strip=True)
    else:
        text = ""

    text = re.sub(r"\s+", " ", text).strip()
    return text[:2500]


def _extract_competitions_from_emails(
    emails: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Use Gemini to identify registered competitions and extract details + milestones."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="GEMINI_API_KEY is missing on the server.",
        )

    email_blocks = []
    for idx, em in enumerate(emails, start=1):
        email_blocks.append(
            f"--- EMAIL {idx} ---\nSubject: {em['subject']}\nBody: {em['body']}"
        )
    joined_emails = "\n\n".join(email_blocks)

    prompt = f"""Analyze the following emails from a user's Gmail inbox.
Identify ONLY real hackathons or competitions that the user has actually registered for, enrolled in, or received an official confirmation/submission email about.
Ignore marketing newsletters, generic promotions, digests, or unrelated emails.

For each confirmed competition, extract:
- "title": Official competition/hackathon name
- "platform": Hosting platform or organizer (e.g., Devfolio, Unstop, Devpost, Google, etc., or empty string)
- "rules_summary": Concise summary of rules, theme, or submission instructions mentioned
- "eligibility": Who can participate / team details if mentioned, else "See official event page"
- "reg_deadline": "YYYY-MM-DD" if found, else "Open / Not Specified"
- "sub_deadline": "YYYY-MM-DD" if found, else "Open / Not Specified"
- "milestones": An array of 3 to 5 concise, actionable preparation milestone strings tailored to this specific competition

Return ONLY a valid JSON object in this exact shape:
{{
  "competitions": [
    {{
      "title": "...",
      "platform": "...",
      "rules_summary": "...",
      "eligibility": "...",
      "reg_deadline": "Open / Not Specified",
      "sub_deadline": "Open / Not Specified",
      "milestones": ["...", "...", "..."]
    }}
  ]
}}

If no real competition registrations are found, return {{"competitions": []}}.

Emails:
{joined_emails}
"""

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    candidate_models = _select_candidate_models(client)
    config = types.GenerateContentConfig(temperature=0.2)

    last_error: Exception | None = None
    for model_name in candidate_models:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            payload = _extract_json_payload(response.text or "")
            comps = payload.get("competitions", [])
            return comps if isinstance(comps, list) else []
        except Exception as exc:
            last_error = exc
            continue

    raise HTTPException(
        status_code=502,
        detail=f"Gemini failed to analyze emails: {last_error}",
    )


@app.get("/api/gmail/auth-url")
def gmail_auth_url(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, str]:
    state = _create_oauth_state(current_user["id"])
    flow = _build_google_oauth_flow()
    flow.code_verifier = None
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
        state=state,
    )
    return {"auth_url": auth_url}


@app.get("/api/gmail/callback", response_class=HTMLResponse)
def gmail_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    def _error_html(message: str, status_code: int = 400) -> HTMLResponse:
        safe_msg = html.escape(message)
        return HTMLResponse(
            content=f"""<!DOCTYPE html>
<html><head><title>Jarvis Gmail Connection</title></head>
<body style="background:#0f1115;color:#f1f5f9;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;">
  <div style="background:#15181e;border:1px solid #334155;border-radius:12px;padding:32px;max-width:440px;text-align:center;">
    <h2 style="color:#fb7185;margin-top:0;">Gmail Connection Failed</h2>
    <p style="color:#cbd5e1;font-size:14px;">{safe_msg}</p>
  </div>
</body></html>""",
            status_code=status_code,
        )

    if error or not code or not state:
        msg = error or "Missing authorization code or state."
        return _error_html(msg, status_code=400)

    try:
        user_id = _decode_oauth_state(state)
        user = get_user_by_id(user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")

        flow = _build_google_oauth_flow(state=state)
        flow.code_verifier = None
        os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
        flow.fetch_token(code=code)
        creds = flow.credentials

        from googleapiclient.discovery import build

        email_addr = ""
        try:
            oauth2_service = build("oauth2", "v2", credentials=creds, cache_discovery=False)
            userinfo = oauth2_service.userinfo().get().execute()
            email_addr = (userinfo.get("email") or "").strip()
        except Exception:
            pass

        if not email_addr:
            gmail_service = build("gmail", "v1", credentials=creds, cache_discovery=False)
            profile = gmail_service.users().getProfile(userId="me").execute()
            email_addr = (profile.get("emailAddress") or "").strip()

        save_user_gmail_tokens(
            user_id=user_id,
            gmail_email=email_addr,
            refresh_token=creds.refresh_token,
        )

        safe_email = html.escape(email_addr or "your Gmail account")
        return HTMLResponse(
            content=f"""<!DOCTYPE html>
<html><head><title>Gmail Connected — Jarvis</title></head>
<body style="background:#0f1115;color:#f1f5f9;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;">
  <div style="background:#15181e;border:1px solid #0284c7;border-radius:12px;padding:36px;max-width:460px;text-align:center;box-shadow:0 20px 50px rgba(0,0,0,0.5);">
    <div style="width:48px;height:48px;border-radius:50%;background:rgba(16,185,129,0.15);border:1px solid #34d399;color:#34d399;display:inline-flex;align-items:center;justify-content:center;font-size:24px;margin-bottom:16px;">&#10003;</div>
    <h2 style="color:#38bdf8;margin:0 0 10px 0;">Gmail Connected!</h2>
    <p style="color:#cbd5e1;font-size:14px;line-height:1.5;margin:0 0 12px 0;">
      Linked <strong style="color:#ffffff;">{safe_email}</strong> to Jarvis.
    </p>
    <p style="color:#94a3b8;font-size:13px;margin:0;">
      Gmail Connected! You can close this window and return to Jarvis.
    </p>
  </div>
</body></html>"""
        )
    except Exception as e:
        traceback.print_exc()
        err_msg = e.detail if isinstance(e, HTTPException) else str(e)
        err_status = e.status_code if isinstance(e, HTTPException) else 500
        return _error_html(err_msg or "Unexpected error during Gmail connection.", status_code=err_status)


@app.get("/api/gmail/status")
def gmail_status(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    connected = bool(current_user.get("gmail_refresh_token"))
    email = (current_user.get("gmail_email") or "").strip()
    return {"connected": connected, "email": email}


@app.post("/api/gmail/sync")
def gmail_sync(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _enforce_rate_limit(
        _sync_burst_attempts,
        f"sync:{current_user['id']}",
        max_requests=2,
        window_seconds=60,
        detail="Please wait a moment before syncing Gmail again.",
    )
    refresh_token = (current_user.get("gmail_refresh_token") or "").strip()
    if not refresh_token:
        raise HTTPException(
            status_code=400,
            detail="Gmail is not connected. Please connect your Gmail account first.",
        )

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    allowed, sync_count = check_and_increment_daily_sync(
        current_user["id"], today_str, max_per_day=MAX_DAILY_GMAIL_SYNCS
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Daily Gmail sync limit reached ({MAX_DAILY_GMAIL_SYNCS} syncs/day). Try again tomorrow.",
        )

    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    client_id, client_secret = _get_google_oauth_config()
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=GMAIL_SCOPES,
    )
    try:
        creds.refresh(GoogleAuthRequest())
    except Exception as exc:
        raise HTTPException(
            status_code=401,
            detail=f"Gmail authorization expired or revoked. Please reconnect Gmail ({exc}).",
        ) from exc

    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    list_resp = (
        service.users()
        .messages()
        .list(userId="me", q=GMAIL_SEARCH_QUERY, maxResults=25)
        .execute()
    )
    messages = list_resp.get("messages") or []
    message_ids = [m["id"] for m in messages if m.get("id")]

    if not message_ids:
        return {
            "synced": [],
            "scanned_count": 0,
            "skipped_count": 0,
            "daily_sync_count": sync_count,
            "message": "No matching competition emails found.",
        }

    already_processed = get_processed_email_ids(current_user["id"], message_ids)
    new_ids = [mid for mid in message_ids if mid not in already_processed]
    if not new_ids:
        return {
            "synced": [],
            "scanned_count": 0,
            "skipped_count": len(already_processed),
            "daily_sync_count": sync_count,
            "message": "All matching emails have already been scanned.",
        }

    fetched_emails: list[dict[str, str]] = []
    for mid in new_ids:
        msg_data = (
            service.users()
            .messages()
            .get(userId="me", id=mid, format="full")
            .execute()
        )
        payload = msg_data.get("payload") or {}
        headers = payload.get("headers") or []
        subject = next(
            (h.get("value", "") for h in headers if (h.get("name") or "").lower() == "subject"),
            "(No Subject)",
        )
        body = _extract_email_text(payload)
        fetched_emails.append({"id": mid, "subject": subject, "body": body})

    mark_emails_processed(current_user["id"], new_ids)

    extracted = _extract_competitions_from_emails(fetched_emails)
    existing_titles = get_user_competition_titles(current_user["id"])
    created_ids: list[int] = []

    for item in extracted:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title or title.lower() in existing_titles:
            continue

        raw_milestones = item.get("milestones") or []
        milestones = [
            str(m).strip()
            for m in raw_milestones
            if isinstance(m, str) and str(m).strip()
        ][:5]

        comp_id = add_competition(
            name=title,
            platform=str(item.get("platform") or "").strip(),
            reg_deadline=str(item.get("reg_deadline") or "Open / Not Specified").strip(),
            sub_deadline=str(item.get("sub_deadline") or "Open / Not Specified").strip(),
            eligibility=str(item.get("eligibility") or "").strip(),
            summary=str(item.get("rules_summary") or "").strip(),
            user_id=current_user["id"],
            milestones=milestones if len(milestones) >= 1 else None,
        )
        existing_titles.add(title.lower())
        created_ids.append(comp_id)

    synced_items: list[dict[str, Any]] = []
    if created_ids:
        _get_alarm_manager().sync_reminders(get_all_competitions())
        user_rows = get_all_competitions(user_id=current_user["id"])
        total = len(user_rows)
        created_set = set(created_ids)
        for idx, row in enumerate(user_rows):
            if row["id"] in created_set:
                synced_items.append(_serialize_competition(row, total - idx))

    return {
        "synced": synced_items,
        "scanned_count": len(new_ids),
        "skipped_count": len(already_processed),
        "daily_sync_count": sync_count,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=False)
