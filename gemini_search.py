"""Gemini Search grounding client for fetching hackathon/competition details."""

from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

_PROMPT_TEMPLATE = """Search the web for the official details of the following hackathon or competition:
"{query}"

Return ONLY a valid JSON object (no extra commentary) with these exact keys:
{{
  "name": "Official Event Name",
  "platform": "Hosting platform or organizer (e.g., Devpost, Unstop, DoraHacks, Kaggle, Google, etc.)",
  "poster_url": "Direct URL to official event banner/logo image (e.g., og:image) if found, else empty string",
  "registration_deadline": "YYYY-MM-DD (when registration closes) or 'Open / Not Specified'",
  "event_start_date": "YYYY-MM-DD (when hackathon/building starts, or same as submission_deadline if single-day) or 'Open / Not Specified'",
  "submission_deadline": "YYYY-MM-DD (when final project submission closes / event ends) or 'Open / Not Specified'",
  "eligibility": "Concise summary of who can participate and team size rules",
  "rules_summary": "Concise summary of key rules, tracks, and required deliverables",
  "summary_bullets": [
    "Key rule, track, theme, prize, or required deliverable 1",
    "Key rule, track, theme, prize, or required deliverable 2"
  ]
}}

Rules:
- Use YYYY-MM-DD format for dates whenever a specific date is found.
- If a registration deadline is not explicitly stated or is rolling/open, use "Open / Not Specified".
- Keep summary_bullets to 4-7 concise, informative bullet points covering rules, tracks, and required deliverables.
"""


def _extract_json_payload(raw_text: str) -> dict[str, Any]:
    """Parse JSON from model output, handling optional markdown code fences."""
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        brace_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if brace_match:
            cleaned = brace_match.group(0)

    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object from Gemini.")
    return data


def _fetch_og_image(sources: list[dict[str, str]]) -> str:
    """Best-effort extraction of og:image from the first grounding source URL."""
    og_re = re.compile(
        r'<meta[^>]+(?:property=["\']og:image["\']|name=["\']twitter:image["\'])[^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    )
    for src in sources[:2]:
        url = src.get("url", "")
        if not url.startswith("http"):
            continue
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                html_bytes = resp.read(120_000)
            html_text = html_bytes.decode("utf-8", errors="ignore")
            match = og_re.search(html_text)
            if match:
                return match.group(1).strip()
        except Exception:
            continue
    return ""


def _extract_sources(response: Any) -> list[dict[str, str]]:
    """Extract grounding source titles and URIs if present."""
    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        metadata = getattr(candidate, "grounding_metadata", None)
        chunks = getattr(metadata, "grounding_chunks", None) or []
        for chunk in chunks:
            web = getattr(chunk, "web", None)
            if web is None:
                continue
            url = getattr(web, "uri", "") or ""
            title = getattr(web, "title", "") or url
            if url and url not in seen_urls:
                seen_urls.add(url)
                sources.append({"title": title, "url": url})
    return sources


_PREFERRED_MODELS = (
    "gemini-2.5-flash-lite",
    "gemini-3-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
)


def _supports_generate_content(model: Any) -> bool:
    actions = (
        getattr(model, "supported_actions", None)
        or getattr(model, "supported_generation_methods", None)
        or []
    )
    return any("generatecontent" in str(a).lower() for a in actions)


def _is_deprioritized_model(name: str) -> bool:
    lowered = name.lower()
    return "preview" in lowered or "robotics" in lowered


def _select_candidate_models(client: genai.Client) -> list[str]:
    """Query client.models.list() and return generateContent models in preference order."""
    available: list[str] = []
    for m in client.models.list():
        if not _supports_generate_content(m):
            continue
        name = (getattr(m, "name", "") or "").removeprefix("models/")
        if name:
            available.append(name)

    primary_available = [c for c in available if not _is_deprioritized_model(c)]
    last_resort_available = [c for c in available if _is_deprioritized_model(c)]

    ordered: list[str] = []
    seen: set[str] = set()

    for pref in _PREFERRED_MODELS:
        # Exact match first, then prefix match among non-preview/non-robotics models
        for cand in primary_available:
            if cand == pref and cand not in seen:
                ordered.append(cand)
                seen.add(cand)
        for cand in primary_available:
            if cand.startswith(pref) and cand not in seen:
                ordered.append(cand)
                seen.add(cand)

    # Other non-preview/non-robotics Gemini models
    for cand in primary_available:
        if "gemini" in cand.lower() and cand not in seen:
            ordered.append(cand)
            seen.add(cand)

    # Preview/robotics models only as last-resort fallback
    for cand in last_resort_available:
        if "gemini" in cand.lower() and cand not in seen:
            ordered.append(cand)
            seen.add(cand)

    return ordered or list(_PREFERRED_MODELS)


def search_competition(query: str) -> dict[str, Any]:
    """Search the web with dynamically selected Gemini model + Google Search grounding."""
    load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is missing. Please set it in your .env file."
        )

    client = genai.Client(
        api_key=api_key,
        http_options={"api_version": "v1beta"},
    )
    candidate_models = _select_candidate_models(client)
    config = types.GenerateContentConfig(
        tools=[types.Tool(google_search=types.GoogleSearch())],
        temperature=0.2,
    )
    prompt = _PROMPT_TEMPLATE.format(query=query.strip())

    response = None
    first_error: Exception | None = None
    last_error: Exception | None = None
    used_model = candidate_models[0]

    for idx, model_name in enumerate(candidate_models):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            used_model = model_name
            break
        except Exception as exc:
            if idx == 0:
                first_error = exc
            last_error = exc

    if response is None:
        raise RuntimeError(
            f"Primary model '{candidate_models[0]}' failed: {first_error}. "
            f"Last error: {last_error}"
        ) from last_error

    raw_text = response.text or ""
    sources = _extract_sources(response)

    try:
        parsed = _extract_json_payload(raw_text)
    except Exception:
        parsed = {
            "event_name": query.strip(),
            "platform": "Unknown",
            "registration_deadline": "Open / Not Specified",
            "submission_deadline": "Open / Not Specified",
            "eligibility_and_team_size": "Could not parse structured output.",
            "summary_bullets": [raw_text.strip() or "No details returned."],
        }

    bullets = parsed.get("summary_bullets") or []
    if isinstance(bullets, str):
        bullets = [line.strip("-• ").strip() for line in bullets.splitlines() if line.strip()]
    bullets_list = [str(b) for b in bullets if str(b).strip()]

    name = str(parsed.get("name") or parsed.get("event_name") or query.strip())
    eligibility = str(
        parsed.get("eligibility") or parsed.get("eligibility_and_team_size") or "Not Specified"
    )
    rules_summary = str(parsed.get("rules_summary") or "").strip()
    if not rules_summary and bullets_list:
        rules_summary = " ".join(bullets_list)

    poster_url = str(parsed.get("poster_url") or parsed.get("image_url") or "").strip()
    if not poster_url and sources:
        poster_url = _fetch_og_image(sources)

    reg_deadline = str(parsed.get("registration_deadline") or "Open / Not Specified")
    sub_deadline = str(parsed.get("submission_deadline") or "Open / Not Specified")
    event_start_date = str(parsed.get("event_start_date") or sub_deadline)

    return {
        "name": name,
        "event_name": name,
        "platform": str(parsed.get("platform") or "Not Specified"),
        "poster_url": poster_url,
        "image_url": poster_url,
        "registration_deadline": reg_deadline,
        "event_start_date": event_start_date,
        "submission_deadline": sub_deadline,
        "eligibility": eligibility,
        "eligibility_and_team_size": eligibility,
        "rules_summary": rules_summary,
        "summary_bullets": bullets_list,
        "sources": sources,
        "model_used": used_model,
    }
