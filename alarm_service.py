"""Background APScheduler reminders, Windows desktop notifications, and winsound alarm."""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger

try:
    import winsound
except ImportError:  # Non-Windows fallback
    winsound = None  # type: ignore[assignment]

try:
    from plyer import notification
except ImportError:
    notification = None  # type: ignore[assignment]

REMINDER_HOUR = 9
REMINDER_MINUTE = 0
ALARM_DURATION_SECONDS = 20


def parse_iso_date(date_str: str) -> date | None:
    """Parse a YYYY-MM-DD date string, returning None if invalid or unspecified."""
    try:
        return datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return None


class AlarmManager:
    """Manages APScheduler reminder jobs, desktop notifications, and audible alarm."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._active_alarm: dict[str, str] | None = None
        self._is_ringing = False
        self._alarm_thread: threading.Thread | None = None

        self.scheduler = BackgroundScheduler()
        self.scheduler.start()

    def get_active_alarm(self) -> dict[str, str] | None:
        """Return the currently active alarm payload, if any."""
        with self._lock:
            return dict(self._active_alarm) if self._active_alarm else None

    def is_ringing(self) -> bool:
        """Return True while the audible alarm loop is playing."""
        with self._lock:
            return self._is_ringing

    def trigger_alarm(self, title: str, message: str) -> None:
        """Show a desktop notification and start the audible alarm loop."""
        self._send_desktop_notification(title, message)

        with self._lock:
            self._stop_event.set()
            # Brief reset for a fresh alarm cycle
            self._stop_event = threading.Event()
            self._active_alarm = {
                "title": title,
                "message": message,
                "triggered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._is_ringing = True
            stop_event = self._stop_event

        thread = threading.Thread(
            target=self._ring_loop,
            args=(stop_event,),
            daemon=True,
        )
        self._alarm_thread = thread
        thread.start()

    def stop_alarm(self) -> None:
        """Silence the audible alarm and clear the active alarm banner."""
        with self._lock:
            self._stop_event.set()
            self._is_ringing = False
            self._active_alarm = None

    def _send_desktop_notification(self, title: str, message: str) -> None:
        if notification is None:
            return
        try:
            notification.notify(
                title=title[:64],
                message=message[:256],
                app_name="Jarvis Competition Assistant",
                timeout=10,
            )
        except Exception:
            # Desktop notifications may fail in headless or restricted sessions
            pass

    def _ring_loop(self, stop_event: threading.Event) -> None:
        deadline = time.monotonic() + ALARM_DURATION_SECONDS
        while not stop_event.is_set() and time.monotonic() < deadline:
            if winsound is not None:
                try:
                    winsound.Beep(1200, 350)
                    if stop_event.is_set():
                        break
                    winsound.Beep(880, 350)
                except RuntimeError:
                    try:
                        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    except Exception:
                        pass
                    stop_event.wait(0.7)
            else:
                stop_event.wait(0.7)
            stop_event.wait(0.15)

        with self._lock:
            if stop_event is self._stop_event:
                self._is_ringing = False

    def sync_reminders(self, competitions: list[dict[str, Any]]) -> None:
        """Rebuild APScheduler jobs for all incomplete competition deadlines."""
        for job in self.scheduler.get_jobs():
            if job.id.startswith("rem_"):
                job.remove()

        now = datetime.now()
        for comp in competitions:
            if not comp.get("alarms_enabled", 1):
                continue
            comp_id = comp["id"]
            name = comp["name"]

            reg_raw = comp.get("registration_deadline") or comp.get("reg_deadline") or ""
            sub_raw = comp.get("submission_deadline") or comp.get("sub_deadline") or ""
            start_raw = comp.get("event_start_date") or ""

            milestones = [
                ("reg", "Registration Deadline", reg_raw, comp.get("reg_completed", 0)),
                ("sub", "Final Submission Due", sub_raw, comp.get("sub_completed", 0)),
            ]
            # Add Hackathon Kickoff if event_start_date is set and distinct from submission_deadline
            start_date = parse_iso_date(start_raw)
            sub_date = parse_iso_date(sub_raw)
            if start_date is not None and start_date != sub_date:
                milestones.insert(
                    1, ("start", "Hackathon Kickoff", start_raw, 0)
                )

            for key, label, raw_date, completed in milestones:
                if completed:
                    continue
                target_date = parse_iso_date(raw_date)
                if target_date is None:
                    continue

                offsets = [
                    ("1d", timedelta(days=1), f"Tomorrow is the {label} for {name} ({raw_date})."),
                    ("0d", timedelta(days=0), f"Today is the {label} for {name} ({raw_date})!"),
                ]
                for suffix, delta, msg in offsets:
                    remind_date = target_date - delta
                    run_dt = datetime.combine(remind_date, dt_time(REMINDER_HOUR, REMINDER_MINUTE))
                    if run_dt <= now:
                        continue
                    job_id = f"rem_{comp_id}_{key}_{suffix}"
                    title = f"Deadline Alert: {name}"
                    self.scheduler.add_job(
                        self.trigger_alarm,
                        trigger=DateTrigger(run_date=run_dt),
                        args=[title, msg],
                        id=job_id,
                        replace_existing=True,
                        misfire_grace_time=3600,
                    )

    def get_scheduled_reminders(self) -> list[dict[str, str]]:
        """Return upcoming scheduled reminder jobs sorted by next run time."""
        jobs = [j for j in self.scheduler.get_jobs() if j.id.startswith("rem_")]
        jobs.sort(key=lambda j: j.next_run_time or datetime.max)
        results: list[dict[str, str]] = []
        for job in jobs:
            run_at = job.next_run_time.strftime("%Y-%m-%d %H:%M") if job.next_run_time else "N/A"
            title = job.args[0] if job.args else job.id
            message = job.args[1] if len(job.args) > 1 else ""
            results.append({"run_at": run_at, "title": title, "message": message})
        return results
