"""Upload windows use Riyadh time. Persisted timestamps are UTC."""

import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Riyadh")
DEFAULT = {"limit": 5, "minutes": 120, "start": "09:00", "end": "23:00"}


def valid(plan: object) -> bool:
    return (
        isinstance(plan, dict) and plan.keys() == DEFAULT.keys()
        and type(plan["limit"]) is int and 1 <= plan["limit"] <= 100
        and type(plan["minutes"]) is int and 1 <= plan["minutes"] <= 1440
        and all(isinstance(plan[key], str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", plan[key])
                for key in ("start", "end"))
    )


def next_window(at: datetime, plan: dict) -> datetime:
    local = at.astimezone(ZONE)
    start, end = (time.fromisoformat(plan[key]) for key in ("start", "end"))
    clock = local.time()
    if start == end or (start <= clock < end if start < end else clock >= start or clock < end):
        return at
    day = local.date() + timedelta(days=clock >= start)
    return datetime.combine(day, start, ZONE).astimezone(UTC)


def next_upload(now: datetime, plan: dict, recent: list[int],
                cooldown: str = "") -> tuple[datetime, str]:
    """Recent successful uploads are sorted newest first, across the whole channel."""
    at, reason = now, ""
    if recent:
        last = datetime.fromtimestamp(recent[0], UTC)
        if last + timedelta(minutes=plan["minutes"]) > at:
            at = last + timedelta(minutes=plan["minutes"])
            reason = "بانتظار الفاصل المحدّد بين الرفعات."
    if len(recent) >= plan["limit"]:
        available = datetime.fromtimestamp(recent[plan["limit"] - 1], UTC) + timedelta(days=1)
        if available >= at:
            at = available
            reason = "اكتمل عدد الرفعات المحدّد خلال آخر ٢٤ ساعة."
    if cooldown and datetime.fromisoformat(cooldown) > at:
        at = datetime.fromisoformat(cooldown)
        reason = "بلغت القناة حد يوتيوب للرفع. ستُعاد المحاولة تلقائيًا."
    slot = next_window(at, plan)
    if slot > at:
        reason = (reason + " ننتظر بداية ساعات الرفع.").strip()
    return slot, reason
