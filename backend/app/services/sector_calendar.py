"""Advisory sector hours. No scheduling or transport side effects."""
from collections import Counter
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

LOCAL = ZoneInfo("America/Sao_Paulo")
CLOCK = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"


class Calendar(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=0, strict=True)
    weekdays: set[int] = Field(min_length=1, max_length=7)
    start: str = Field(pattern=CLOCK)
    end: str = Field(pattern=CLOCK)
    holidays: set[date] = Field(max_length=366)
    minutes: int = Field(ge=1, le=480, strict=True)
    away: str = Field(min_length=1, max_length=400)

    @model_validator(mode="after")
    def valid_hours(self):
        if self.start >= self.end or not self.weekdays.issubset(range(7)):
            raise ValueError("Confira os dias e horários de funcionamento")
        return self


def next_slot(calendar: Calendar, instant: datetime, wait_minutes: int):
    """Return the start estimate in local time, skipping all closed periods."""
    if instant.tzinfo is None or wait_minutes < 0:
        raise ValueError("Expected an aware instant and a nonnegative wait")
    local = instant.astimezone(LOCAL)
    remaining = timedelta(minutes=wait_minutes)
    start, end = time.fromisoformat(calendar.start), time.fromisoformat(calendar.end)
    for offset in range(367):
        day = local.date() + timedelta(days=offset)
        if day.weekday() not in calendar.weekdays or day in calendar.holidays:
            continue
        earliest = max(local, datetime.combine(day, start, LOCAL))
        close = datetime.combine(day, end, LOCAL)
        if earliest >= close:
            continue
        if remaining < close - earliest:
            return earliest + remaining
        remaining -= close - earliest
    return None


def annotate(tickets, sectors, instant, *, ranks=None):
    # The SQL order (queued_at, protocol) is the tie breaker within each queue.
    pending = Counter()
    busy = Counter(t["sector"] for t in tickets if t["owner"])
    calendars = {s.id: Calendar.model_validate(s.service_calendar) for s in sectors if s.service_calendar}
    first = {key: next_slot(cal, instant, 0) for key, cal in calendars.items()}
    for t in tickets:
        key = t["sector"]
        t["position"] = None
        if not t["owner"]:
            pending[key] += 1
            t["position"] = ranks[t["protocol"]][0] if ranks is not None else pending[key]
        if key not in calendars:
            continue
        cal = calendars[key]
        outside = first[key] != instant.astimezone(LOCAL)
        t["outside"] = outside
        if t["position"]:
            # One service slot per active ticket and per earlier pending ticket.
            occupied = ranks[t["protocol"]][1] if ranks is not None else busy[key]
            wait = cal.minutes * (occupied + t["position"] - 1)
            t["estimate"] = next_slot(cal, instant, wait)
            if outside:
                t["preview"] = f"{cal.away} Protocolo {t['protocol']}."
