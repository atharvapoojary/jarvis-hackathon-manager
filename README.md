# Jarvis — Hackathon & Competition Assistant

Jarvis is a multi-user competition discovery, deadline alarm, and milestone tracker backed by FastAPI, PostgreSQL (Neon) / SQLite, and Google Gemini, with Web, Windows Desktop (`PyWebView`), and Android (`Capacitor`) frontends.

<img width="955" height="650" alt="clean_by_devriq_tools_desktop_pic_of_jarvis" src="https://github.com/user-attachments/assets/17c1e315-5ae2-4d74-8e70-4a07cacaf5aa" />


## Features

- **AI Competition Discovery**: Uses Google Gemini with Search grounding (`gemini_search.py`) to look up official event details, deadlines, eligibility, and rules.
- **Multi-User Gmail OAuth & AI Sync**: Connects each user's Gmail account (`gmail.readonly`) via Google OAuth 2.0, deduplicates scanned emails (`processed_emails`), and extracts registered competitions with 3–5 tailored preparation milestones.
- **Dual-Deadline Alarms & Milestones**: Tracks registration and submission deadlines (`alarm_service.py`) and per-competition preparation checklists.
- **Cross-Platform Clients**: Web UI (`index.html`), Windows desktop app (`windows-app/`), and Android app (`android-app/`).

## Security Architecture

- **Token Encryption at Rest**: Gmail OAuth refresh tokens are encrypted using `cryptography.fernet` (`ENCRYPTION_KEY`) before being stored in PostgreSQL/SQLite.
- **Signed OAuth State & JWT Auth**: Session tokens and Google OAuth `state` parameters (5-minute expiry) are signed with `JWT_SECRET_KEY`.
- **Password Hashing & Parameterized SQL**: Passwords are salted and hashed with `bcrypt`, and all database queries use parameterized placeholders (`%s` on PostgreSQL, `?` on SQLite).
- **Rate Limiting**: Sliding-window rate limiting on `/api/auth/login` and `/api/auth/register` (10 requests per 5 minutes per IP), plus burst (2/min) and daily quota (5/day per user) limits on `/api/gmail/sync`.

## Quick Start (Local Development)

1. **Clone the repository and create a virtual environment**
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .\.venv\Scripts\Activate.ps1
   # macOS / Linux:
   source .venv/bin/activate
   ```

2. **Install Python dependencies**
   ```bash
   pip install -r requirements.txt
   ```

3. **Configure environment variables from `.env.example`**
   ```bash
   # Windows PowerShell:
   Copy-Item .env.example .env
   # macOS / Linux:
   cp .env.example .env
   ```
   Open `.env` and fill in your own secrets (never commit `.env`).

4. **Run the FastAPI server**
   ```bash
   uvicorn server:app --host 127.0.0.1 --port 8000 --reload
   ```
   Then open `http://127.0.0.1:8000` in your browser.

## Environment Variables (`.env.example`)

| Variable | Required | Description |
| --- | --- | --- |
| `DATABASE_URL` | Optional | PostgreSQL/Neon connection string. Leave blank to use local SQLite (`competitions.db`). |
| `GEMINI_API_KEY` | Yes (for AI) | Google Gemini API key for AI Discovery and Gmail competition extraction. |
| `JWT_SECRET_KEY` | Recommended | Secret key used to sign user JWTs and 5-minute OAuth `state` tokens. |
| `ENCRYPTION_KEY` | Recommended | Fernet key (or passphrase) used to encrypt `gmail_refresh_token` at rest. |
| `GOOGLE_CLIENT_ID` | For Gmail Sync | Google OAuth 2.0 Web Client ID. |
| `GOOGLE_CLIENT_SECRET` | For Gmail Sync | Google OAuth 2.0 Web Client Secret. |
| `GOOGLE_REDIRECT_URI` | For Gmail Sync | OAuth callback URL (e.g. `http://127.0.0.1:8000/api/gmail/callback` locally). |

## Health Check

- `GET /health` and `HEAD /health` return `{"status": "ok"}` without querying the database.
