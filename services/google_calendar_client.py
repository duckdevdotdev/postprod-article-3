import math
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from google.oauth2 import service_account
from googleapiclient.discovery import build

from config import Config


def _salon_tz() -> ZoneInfo:
    return ZoneInfo(Config.SALON_TIMEZONE)


def _to_rfc3339(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse_event_interval(event: dict, salon_tz) -> tuple[datetime, datetime] | None:
    start = event.get("start", {})
    end = event.get("end", {})

    if start.get("dateTime"):
        s = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00"))
        e = datetime.fromisoformat(end.get("dateTime", "").replace("Z", "+00:00"))
    elif start.get("date"):
        # Событие на весь день: интервал [date, end_date) в поясе салона.
        s = datetime.fromisoformat(start["date"]).replace(tzinfo=salon_tz)
        e = datetime.fromisoformat(end["date"]).replace(tzinfo=salon_tz)
    else:
        return None

    if s.tzinfo is None:
        s = s.replace(tzinfo=salon_tz)
    if e.tzinfo is None:
        e = e.replace(tzinfo=salon_tz)

    return s.astimezone(timezone.utc), e.astimezone(timezone.utc)


def _busy_intervals(events: list[dict], ignore_event_id: str | None) -> list[tuple[datetime, datetime]]:
    salon_tz = _salon_tz()
    intervals = []
    for ev in events:
        if ev.get("status") == "cancelled":
            continue
        if ignore_event_id and ev.get("id") == ignore_event_id:
            continue
        # События, помеченные "свободен" (transparent), занятость не создают.
        if ev.get("transparency") == "transparent":
            continue
        iv = _parse_event_interval(ev, salon_tz)
        if iv:
            intervals.append(iv)
    return intervals


def _overlaps(intervals, start_at: datetime, end_at: datetime) -> bool:
    return any(s < end_at and e > start_at for s, e in intervals)


def _ceil_to_step(current: datetime, step_minutes: int, anchor: datetime) -> datetime:
    delta_min = (current - anchor).total_seconds() / 60.0
    steps = math.ceil(delta_min / step_minutes) if delta_min > 0 else 0
    return anchor + timedelta(minutes=steps * step_minutes)


class GoogleCalendarClient:
    def __init__(self):
        self._file = Config.GOOGLE_SERVICE_ACCOUNT_FILE
        self._scopes = ["https://www.googleapis.com/auth/calendar"]
        # googleapiclient/httplib2 не потокобезопасны, поэтому держим отдельный
        # клиент на каждый поток.
        self._local = threading.local()

    @property
    def service(self):
        svc = getattr(self._local, "service", None)
        if svc is None:
            creds = service_account.Credentials.from_service_account_file(
                self._file, scopes=self._scopes,
            )
            svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
            self._local.service = svc
        return svc

    def _list_raw_events(self, calendar_id: str, start_at: datetime, end_at: datetime) -> list[dict]:
        result = self.service.events().list(
            calendarId=calendar_id,
            timeMin=_to_rfc3339(start_at),
            timeMax=_to_rfc3339(end_at),
            singleEvents=True,
            orderBy="startTime",
            maxResults=2500,
        ).execute()
        return result.get("items", [])

    def is_slot_free(
        self,
        calendar_id: str,
        start_at: datetime,
        duration_minutes: int,
        ignore_event_id: str | None = None,
    ) -> bool:
        end_at = start_at + timedelta(minutes=duration_minutes)
        events = self._list_raw_events(calendar_id, start_at, end_at)
        return not _overlaps(_busy_intervals(events, ignore_event_id), start_at, end_at)

    def find_nearest_free_slots(
        self,
        calendar_id: str,
        preferred_start: datetime,
        duration_minutes: int,
        limit: int = 2,
        work_start_hour: int | None = None,
        work_end_hour: int | None = None,
    ) -> list[datetime]:
        salon_tz = _salon_tz()
        ws = Config.WORK_START_HOUR if work_start_hour is None else work_start_hour
        we = Config.WORK_END_HOUR if work_end_hour is None else work_end_hour
        step = Config.SLOT_STEP_MINUTES
        duration = timedelta(minutes=duration_minutes)
        now_utc = datetime.now(timezone.utc)

        preferred_local = preferred_start.astimezone(salon_tz)
        variants: list[datetime] = []

        # Ищем по дням начиная с запрошенного: не опускаемся ниже запрошенного
        # времени, не предлагаем прошедшие слоты, при необходимости переходим
        # на следующий день.
        for day_offset in range(Config.SLOT_SEARCH_DAYS):
            day = preferred_local + timedelta(days=day_offset)
            day_start = day.replace(hour=ws, minute=0, second=0, microsecond=0)
            day_end = day.replace(hour=we, minute=0, second=0, microsecond=0)
            if day_end <= day_start:
                continue

            lower = max(preferred_local, day_start) if day_offset == 0 else day_start
            current = _ceil_to_step(lower, step, day_start)

            # Один запрос событий на весь рабочий день.
            events = self._list_raw_events(
                calendar_id,
                day_start.astimezone(timezone.utc),
                day_end.astimezone(timezone.utc),
            )
            busy = _busy_intervals(events, None)

            while current + duration <= day_end:
                cur_utc = current.astimezone(timezone.utc)
                slot_end = cur_utc + duration
                if cur_utc > now_utc and not _overlaps(busy, cur_utc, slot_end):
                    variants.append(cur_utc)
                    if len(variants) >= limit:
                        return variants
                current += timedelta(minutes=step)

        return variants

    def create_appointment_event(
        self,
        calendar_id: str,
        client_name: str | None,
        client_phone: str,
        service_name: str,
        master_name: str,
        start_at: datetime,
        duration_minutes: int,
    ) -> str:
        salon_tz = _salon_tz()
        start_local = start_at.astimezone(salon_tz)
        end_local = (start_at + timedelta(minutes=duration_minutes)).astimezone(salon_tz)

        event_body = {
            "summary": f"{service_name} — {client_name or client_phone}",
            "description": (
                f"Клиент: {client_name or 'Не указано'}\n"
                f"Телефон: {client_phone}\n"
                f"Услуга: {service_name}\n"
                f"Мастер: {master_name}"
            ),
            "start": {
                "dateTime": start_local.isoformat(),
                "timeZone": Config.SALON_TIMEZONE,
            },
            "end": {
                "dateTime": end_local.isoformat(),
                "timeZone": Config.SALON_TIMEZONE,
            },
        }

        event = self.service.events().insert(
            calendarId=calendar_id,
            body=event_body,
        ).execute()

        return event["id"]

    def update_appointment_event(
        self,
        calendar_id: str,
        event_id: str,
        start_at: datetime,
        duration_minutes: int,
    ) -> None:
        salon_tz = _salon_tz()
        start_local = start_at.astimezone(salon_tz)
        end_local = (start_at + timedelta(minutes=duration_minutes)).astimezone(salon_tz)

        event_body = {
            "start": {
                "dateTime": start_local.isoformat(),
                "timeZone": Config.SALON_TIMEZONE,
            },
            "end": {
                "dateTime": end_local.isoformat(),
                "timeZone": Config.SALON_TIMEZONE,
            },
        }

        self.service.events().patch(
            calendarId=calendar_id,
            eventId=event_id,
            body=event_body,
        ).execute()

    def delete_appointment_event(self, calendar_id: str, event_id: str) -> None:
        self.service.events().delete(
            calendarId=calendar_id,
            eventId=event_id,
        ).execute()