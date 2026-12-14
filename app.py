"""Hackathon & Competition Assistant (Poster-Driven Streamlit UI)."""

from __future__ import annotations

import html
import re
from datetime import date, datetime
from typing import Any

import streamlit as st
from dotenv import load_dotenv

from alarm_service import AlarmManager, parse_iso_date
from db import (
    add_competition,
    add_preparation_task,
    delete_competition,
    get_all_competitions,
    get_preparations,
    init_db,
    update_completion,
    update_preparation_status,
)
from gemini_search import search_competition

load_dotenv()
init_db()

st.set_page_config(
    page_title="Hackathon & Competition Assistant",
    layout="wide",
)


@st.cache_resource
def get_alarm_manager() -> AlarmManager:
    """Create a single background AlarmManager shared across Streamlit reruns."""
    manager = AlarmManager()
    manager.sync_reminders(get_all_competitions())
    return manager


alarm_manager = get_alarm_manager()

_ORDINAL_DATE_RE = re.compile(
    r"^\s*(\d{1,2})\s*(?:st|nd|rd|th)?\s+([A-Za-z]+)\s+(\d{4})\s*$"
)

_GRADIENT_PALETTES = (
    ("linear-gradient(135deg, #0f172a 0%, #1e3a8a 60%, #1d4ed8 100%)", "#93c5fd"),
    ("linear-gradient(135deg, #111827 0%, #312e81 60%, #4338ca 100%)", "#a5b4fc"),
    ("linear-gradient(135deg, #090d16 0%, #0f766e 65%, #115e59 100%)", "#5eead4"),
    ("linear-gradient(135deg, #18181b 0%, #701a75 60%, #86198f 100%)", "#f0abfc"),
    ("linear-gradient(135deg, #1c1917 0%, #9a3412 60%, #c2410c 100%)", "#fdba74"),
)


def parse_flexible_date(date_str: str) -> str:
    """Convert '12 th december 2026', '12th Dec 2026', or 'YYYY-MM-DD' to 'YYYY-MM-DD'."""
    cleaned = (date_str or "").strip()
    if not cleaned:
        return "Open / Not Specified"

    iso = parse_iso_date(cleaned)
    if iso is not None:
        return iso.strftime("%Y-%m-%d")

    match = _ORDINAL_DATE_RE.match(cleaned)
    if match:
        day_str, month_str, year_str = match.groups()
        for fmt in ("%d %B %Y", "%d %b %Y"):
            try:
                parsed = datetime.strptime(f"{int(day_str)} {month_str} {year_str}", fmt).date()
                return parsed.strftime("%Y-%m-%d")
            except ValueError:
                continue

    return cleaned


def format_ordinal_date(date_str: str) -> str:
    """Format a date as '12 th december 2026', or return as-is if not a valid date."""
    normalized = parse_flexible_date(date_str)
    parsed = parse_iso_date(normalized)
    if parsed is None:
        return date_str.strip() or "Open / Not Specified"
    day = parsed.day
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day} {suffix} {parsed.strftime('%B').lower()} {parsed.year}"


def _format_countdown_badge(label: str, raw_date: str, completed: bool) -> str:
    """Return a clean markdown badge string for a deadline milestone."""
    display_date = format_ordinal_date(raw_date)
    if completed:
        return f":green[**{label}:** Completed ({display_date})]"
    parsed = parse_iso_date(raw_date)
    if parsed is None:
        return f":gray[**{label}:** {display_date}]"

    days_left = (parsed - date.today()).days
    if days_left < 0:
        return f":red[**{label}:** Overdue by {abs(days_left)}d ({display_date})]"
    if days_left == 0:
        return f":red[**{label}:** Today ({display_date})]"
    if days_left == 1:
        return f":orange[**{label}:** Tomorrow ({display_date})]"
    if days_left <= 7:
        return f":orange[**{label}:** {days_left}d left ({display_date})]"
    return f":blue[**{label}:** {days_left}d left ({display_date})]"


def _compute_initials(name: str) -> str:
    words = [w for w in re.split(r"[^A-Za-z0-9]+", name.strip()) if w]
    if not words:
        return "EV"
    if len(words) == 1:
        return words[0][:3].upper()
    return "".join(w[0].upper() for w in words[:3])


def _poster_deadline_text(comp: dict[str, Any]) -> str:
    """Pick the most relevant upcoming deadline label for the poster badge."""
    sub_raw = comp.get("sub_deadline", "")
    reg_raw = comp.get("reg_deadline", "")
    if not comp.get("reg_completed") and parse_iso_date(reg_raw) is not None:
        return f"Reg: {format_ordinal_date(reg_raw)}"
    if parse_iso_date(sub_raw) is not None:
        return f"Due: {format_ordinal_date(sub_raw)}"
    return format_ordinal_date(sub_raw or reg_raw)


@st.fragment(run_every="3s")
def render_alarm_banner() -> None:
    """Poll active alarm state every 3s and display Stop / Dismiss button when active."""
    active = alarm_manager.get_active_alarm()
    if not active:
        return

    ringing_note = " (Alarm ringing...)" if alarm_manager.is_ringing() else ""
    with st.container(border=True):
        col_msg, col_btn = st.columns([4, 1])
        with col_msg:
            st.error(
                f"**{active['title']}**{ringing_note}\n\n"
                f"{active['message']} *(Triggered at {active['triggered_at']})*"
            )
        with col_btn:
            st.write("")
            if st.button(
                "Stop / Dismiss Alarm",
                type="primary",
                use_container_width=True,
                key="dismiss_alarm_btn",
            ):
                alarm_manager.stop_alarm()
                st.rerun()


def render_sidebar() -> None:
    """Render alarm controls, active alarm status, and upcoming scheduled reminders."""
    with st.sidebar:
        st.header("Alarm & Reminders")
        if st.button("Test Alarm", use_container_width=True):
            alarm_manager.trigger_alarm(
                "Test Alarm — Competition Assistant",
                "This is a test alert. Click 'Stop / Dismiss Alarm' to silence it.",
            )
            st.rerun()

        active = alarm_manager.get_active_alarm()
        if active:
            st.error(f"**Active Alarm:** {active['title']}\n\n{active['message']}")
            if st.button(
                "Stop / Dismiss Alarm",
                type="primary",
                use_container_width=True,
                key="sidebar_stop_alarm",
            ):
                alarm_manager.stop_alarm()
                st.rerun()

        st.divider()
        st.subheader("Upcoming Scheduled Alerts")
        reminders = alarm_manager.get_scheduled_reminders()
        if not reminders:
            st.caption("No upcoming reminders scheduled.")
        else:
            for rem in reminders[:12]:
                st.markdown(f"- **{rem['run_at']}** — {rem['message']}")


def render_discover_bar() -> None:
    """Render compact Discover search bar and collapsible summary card underneath."""
    with st.form("search_form", clear_on_submit=False):
        col_in, col_btn = st.columns([5, 1.3])
        with col_in:
            query = st.text_input(
                "Discover",
                placeholder="Search any competition or hackathon (e.g., Gemini for Bharat)...",
                label_visibility="collapsed",
            )
        with col_btn:
            submitted = st.form_submit_button(
                "Fetch & Summarize", type="primary", use_container_width=True
            )

    if submitted:
        if not query.strip():
            st.warning("Please enter a competition or hackathon name.")
        else:
            with st.spinner("Searching the web..."):
                try:
                    st.session_state["search_result"] = search_competition(query)
                    for k in (
                        "edit_name",
                        "edit_platform",
                        "edit_reg",
                        "edit_sub",
                        "edit_elig",
                        "edit_summary",
                        "edit_image",
                    ):
                        st.session_state.pop(k, None)
                except Exception as exc:
                    st.error(f"Failed to fetch competition details: {exc}")

    result = st.session_state.get("search_result")
    if not result:
        return

    with st.container(border=True):
        st.markdown("#### Competition Summary")
        c1, c2 = st.columns(2)
        with c1:
            event_name = st.text_input(
                "Official Event Name", value=result["event_name"], key="edit_name"
            )
            reg_deadline = st.text_input(
                "Registration Deadline (e.g., 12 th december 2026 or YYYY-MM-DD)",
                value=format_ordinal_date(result["registration_deadline"]),
                key="edit_reg",
            )
        with c2:
            platform = st.text_input(
                "Platform / Organizer", value=result["platform"], key="edit_platform"
            )
            sub_deadline = st.text_input(
                "Final Submission / Event Deadline (e.g., 12 th december 2026 or YYYY-MM-DD)",
                value=format_ordinal_date(result["submission_deadline"]),
                key="edit_sub",
            )

        c3, c4 = st.columns(2)
        with c3:
            eligibility = st.text_input(
                "Eligibility & Team Size",
                value=result["eligibility_and_team_size"],
                key="edit_elig",
            )
        with c4:
            image_url = st.text_input(
                "Banner / Logo Image URL (optional)",
                value=result.get("image_url", ""),
                key="edit_image",
            )

        bullets_text = "\n".join(f"- {b}" for b in result.get("summary_bullets", []))
        summary_text = st.text_area(
            "Key Rules, Tracks, and Required Deliverables",
            value=bullets_text,
            height=130,
            key="edit_summary",
        )

        sources = result.get("sources") or []
        if sources:
            with st.expander("Sources"):
                for src in sources:
                    st.markdown(f"- [{src['title']}]({src['url']})")

        _, col_dismiss, col_track = st.columns([3.5, 1, 1.3])
        with col_dismiss:
            if st.button("Dismiss", use_container_width=True, key="dismiss_search_btn"):
                st.session_state.pop("search_result", None)
                st.rerun()
        with col_track:
            if st.button("Track Competition", type="primary", use_container_width=True):
                new_id = add_competition(
                    name=event_name,
                    platform=platform,
                    reg_deadline=parse_flexible_date(reg_deadline),
                    sub_deadline=parse_flexible_date(sub_deadline),
                    eligibility=eligibility,
                    summary=summary_text,
                    image_url=image_url,
                )
                alarm_manager.sync_reminders(get_all_competitions())
                st.session_state.pop("search_result", None)
                st.session_state["selected_comp_id"] = new_id
                st.query_params["selected"] = str(new_id)
                st.rerun()


def _resolve_selected_competition(
    competitions: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not competitions:
        return None

    by_id = {c["id"]: c for c in competitions}
    qp_val = st.query_params.get("selected")
    if qp_val is not None:
        try:
            qp_id = int(qp_val)
            if qp_id in by_id:
                st.session_state["selected_comp_id"] = qp_id
                return by_id[qp_id]
        except ValueError:
            pass

    ss_id = st.session_state.get("selected_comp_id")
    if ss_id in by_id:
        return by_id[ss_id]

    first = competitions[0]
    st.session_state["selected_comp_id"] = first["id"]
    return first


def render_poster_carousel(
    competitions: list[dict[str, Any]], selected_id: int | None
) -> None:
    """Render horizontal scrollable poster carousel with clickable cards."""
    st.subheader("Tracked Competitions")
    if not competitions:
        st.info("No competitions tracked yet. Search above and click Track Competition to add one.")
        return

    css = """
    <style>
    .poster-carousel {
        display: flex;
        flex-direction: row;
        overflow-x: auto;
        gap: 16px;
        padding: 8px 4px 16px 4px;
        scroll-behavior: smooth;
    }
    .poster-carousel::-webkit-scrollbar {
        height: 8px;
    }
    .poster-carousel::-webkit-scrollbar-thumb {
        background: rgba(148, 163, 184, 0.35);
        border-radius: 4px;
    }
    .poster-card {
        position: relative;
        flex: 0 0 288px;
        height: 180px;
        border-radius: 12px;
        overflow: hidden;
        text-decoration: none !important;
        color: #f8fafc !important;
        border: 1.5px solid rgba(148, 163, 184, 0.25);
        display: flex;
        flex-direction: column;
        justify-content: space-between;
        padding: 14px 16px;
        box-sizing: border-box;
        transition: transform 0.16s ease, box-shadow 0.16s ease, border-color 0.16s ease;
        background-size: cover;
        background-position: center;
    }
    .poster-card:hover {
        transform: translateY(-3px);
        border-color: #93c5fd;
    }
    .poster-card.selected {
        border: 2px solid #60a5fa;
        box-shadow: 0 0 0 2px rgba(96, 165, 250, 0.35), 0 0 20px rgba(59, 130, 246, 0.45);
    }
    .poster-top {
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        gap: 8px;
        z-index: 1;
    }
    .poster-initials {
        font-size: 20px;
        font-weight: 800;
        letter-spacing: 0.06em;
        padding: 4px 10px;
        border-radius: 8px;
        background: rgba(15, 23, 42, 0.65);
        border: 1px solid rgba(255, 255, 255, 0.16);
    }
    .poster-platform {
        font-size: 11px;
        font-weight: 600;
        text-transform: uppercase;
        letter-spacing: 0.05em;
        color: #cbd5e1;
        background: rgba(15, 23, 42, 0.65);
        padding: 4px 8px;
        border-radius: 6px;
        max-width: 140px;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    .poster-bottom {
        z-index: 1;
        display: flex;
        flex-direction: column;
        gap: 6px;
    }
    .poster-title {
        font-size: 16px;
        font-weight: 700;
        line-height: 1.25;
        color: #ffffff;
        display: -webkit-box;
        -webkit-line-clamp: 2;
        -webkit-box-orient: vertical;
        overflow: hidden;
        text-shadow: 0 1px 4px rgba(0, 0, 0, 0.6);
    }
    .poster-badge {
        align-self: flex-start;
        font-size: 12px;
        font-weight: 600;
        padding: 3px 9px;
        border-radius: 999px;
        background: rgba(15, 23, 42, 0.78);
        border: 1px solid rgba(255, 255, 255, 0.18);
        color: #e2e8f0;
    }
    </style>
    """

    cards_html: list[str] = ['<div class="poster-carousel">']
    for comp in competitions:
        cid = comp["id"]
        is_selected = cid == selected_id
        selected_cls = " selected" if is_selected else ""

        gradient, accent = _GRADIENT_PALETTES[cid % len(_GRADIENT_PALETTES)]
        img_url = (comp.get("image_url") or "").strip()
        if img_url:
            safe_url = html.escape(img_url, quote=True)
            bg_style = (
                f"background-image: linear-gradient(180deg, rgba(15,23,42,0.45) 0%, "
                f"rgba(15,23,42,0.92) 100%), url('{safe_url}');"
            )
        else:
            bg_style = f"background-image: {gradient};"

        initials = html.escape(_compute_initials(comp["name"]))
        title = html.escape(comp["name"])
        platform = html.escape(comp.get("platform") or "Competition")
        deadline_badge = html.escape(_poster_deadline_text(comp))

        cards_html.append(
            f'<a href="?selected={cid}" target="_self" class="poster-card{selected_cls}" style="{bg_style}">'
            f'  <div class="poster-top">'
            f'    <span class="poster-initials" style="color:{accent};">{initials}</span>'
            f'    <span class="poster-platform">{platform}</span>'
            f'  </div>'
            f'  <div class="poster-bottom">'
            f'    <div class="poster-title">{title}</div>'
            f'    <span class="poster-badge">{deadline_badge}</span>'
            f'  </div>'
            f'</a>'
        )
    cards_html.append("</div>")
    st.markdown(css + "\n".join(cards_html), unsafe_allow_html=True)


def render_selected_preparations_view(comp: dict[str, Any] | None) -> None:
    """Render full details, deadlines, and interactive Preparations checklist for selected card."""
    if comp is None:
        return

    comp_id = comp["id"]
    with st.container(border=True):
        header_col, delete_col = st.columns([5, 1.2])
        with header_col:
            platform_tag = f" — {comp['platform']}" if comp["platform"] else ""
            st.markdown(f"### {comp['name']}{platform_tag}")
        with delete_col:
            if st.button(
                "Delete Competition",
                key=f"del_{comp_id}",
                use_container_width=True,
            ):
                delete_competition(comp_id)
                alarm_manager.sync_reminders(get_all_competitions())
                st.session_state.pop("selected_comp_id", None)
                st.query_params.pop("selected", None)
                st.rerun()

        d1, d2 = st.columns(2)
        with d1:
            st.markdown(
                _format_countdown_badge(
                    "Registration", comp["reg_deadline"], bool(comp["reg_completed"])
                )
            )
            reg_done = st.checkbox(
                "Registration Completed",
                value=bool(comp["reg_completed"]),
                key=f"reg_chk_{comp_id}",
            )
            if reg_done != bool(comp["reg_completed"]):
                update_completion(comp_id, "reg_completed", reg_done)
                alarm_manager.sync_reminders(get_all_competitions())
                st.rerun()

        with d2:
            st.markdown(
                _format_countdown_badge(
                    "Final Submission", comp["sub_deadline"], bool(comp["sub_completed"])
                )
            )
            sub_done = st.checkbox(
                "Submission Completed",
                value=bool(comp["sub_completed"]),
                key=f"sub_chk_{comp_id}",
            )
            if sub_done != bool(comp["sub_completed"]):
                update_completion(comp_id, "sub_completed", sub_done)
                alarm_manager.sync_reminders(get_all_competitions())
                st.rerun()

        with st.expander("Competition Details (Eligibility, Rules, Tracks & Deliverables)"):
            if comp["eligibility"]:
                st.markdown(f"**Eligibility & Team Size:** {comp['eligibility']}")
            if comp["summary"]:
                st.markdown("**Key Rules, Tracks & Deliverables:**")
                st.markdown(comp["summary"])

        st.divider()
        st.markdown("#### Preparations Checklist")

        tasks = get_preparations(comp_id)
        total = len(tasks)
        done = sum(1 for t in tasks if t["completed"])
        ratio = (done / total) if total > 0 else 0.0
        st.progress(ratio, text=f"{done}/{total} steps done")

        for task in tasks:
            prep_id = task["id"]
            checked = st.checkbox(
                task["title"],
                value=bool(task["completed"]),
                key=f"prep_chk_{prep_id}",
            )
            if checked != bool(task["completed"]):
                update_preparation_status(prep_id, checked)
                st.rerun()

        with st.form(f"add_prep_form_{comp_id}", clear_on_submit=True):
            c_in, c_btn = st.columns([4.5, 1])
            with c_in:
                new_task = st.text_input(
                    "Add custom preparation task",
                    placeholder="Add a custom preparation task...",
                    label_visibility="collapsed",
                    key=f"new_prep_input_{comp_id}",
                )
            with c_btn:
                added = st.form_submit_button("Add Task", use_container_width=True)
            if added and new_task.strip():
                add_preparation_task(comp_id, new_task)
                st.rerun()


def main() -> None:
    st.title("Hackathon & Competition Assistant")

    render_alarm_banner()
    render_sidebar()

    render_discover_bar()
    st.divider()

    competitions = get_all_competitions()
    selected_comp = _resolve_selected_competition(competitions)
    render_poster_carousel(
        competitions, selected_comp["id"] if selected_comp else None
    )

    if selected_comp is not None:
        render_selected_preparations_view(selected_comp)


if __name__ == "__main__":
    main()
