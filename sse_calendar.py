"""Extend XSHG coverage using the annual closure table published by SSE."""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from html import unescape

LOGGER = logging.getLogger("market_sentinel")
URL = "https://www.sse.com.cn/disclosure/dealinstruc/closed/"
HOLIDAYS = {
    "元旦": (1,), "春节": (1, 2), "清明节": (4,), "劳动节": (4, 5),
    "端午节": (5, 6), "中秋节": (9, 10), "国庆节": (9, 10),
}
DAY = timedelta(days=1)
DATE = r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日"


def download():
    import requests

    response = requests.get(URL, timeout=(4, 8), allow_redirects=False)
    if response.status_code != 200 or len(response.content) > 1_000_000:
        raise ValueError("Unexpected SSE response")
    return response.content.decode("utf-8")


def extract_table(html):
    match = re.search(r"<strong[^>]*>\s*(\d{4})年休市安排\s*</strong>.*?<table\b[^>]*>(.*?)</table>",
                      html, re.S | re.I)
    if not match:
        raise ValueError("Missing annual table")
    rows = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", match[2], re.S | re.I):
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S | re.I)
        if len(cells) != 2:
            raise ValueError("Unexpected row")
        rows.append([re.sub(r"\s+", "", unescape(re.sub(r"<[^>]*>", "", cell))) for cell in cells])
    return int(match[1]), rows


def closed_dates(year, rows):
    """Validate fresh and persisted data with the same strict rules."""
    seen, closed = set(), set()
    for label, details in rows:
        names = label.rstrip("：:").split("、")
        if len(names) > 1 and set(names) != {"中秋节", "国庆节"}:
            raise ValueError("Unrecognized joint holiday")
        text = re.sub(r"（星期[一二三四五六日天]）", "", details)
        match = re.fullmatch(
            rf"{DATE}(?:至{DATE})?休市，{DATE}起照常开市。"
            r"(?:另外，[^。]+为周末休市。)?", text)
        if not match:
            raise ValueError("Unrecognized closure format")

        def as_date(i):
            return date(int(match[i] or year), int(match[i+1]), int(match[i+2]))

        start = as_date(1)
        end = as_date(4) if match[5] else start
        resume = as_date(7)
        if not (date(year - 1, 12, 29) <= start <= end < resume <= date(year, 12, 31)
                and 0 <= (end - start).days <= 12 and resume.weekday() < 5):
            raise ValueError("Invalid holiday dates")
        next_day = end + DAY
        while next_day.weekday() >= 5:
            next_day += DAY
        if next_day != resume:
            raise ValueError("Unexplained gap before reopening")
        days = {start + DAY * offset for offset in range((end - start).days + 1)}
        if closed & days:
            raise ValueError("Overlapping holidays")
        closed.update(days)
        for name in names:
            if name in seen or not any(d.month in HOLIDAYS.get(name, ()) for d in days):
                raise ValueError("Unexpected holiday")
            seen.add(name)
    weekdays = {day for day in closed if day.year == year and day.weekday() < 5}
    if seen != set(HOLIDAYS) or not 12 <= len(weekdays) <= 25:
        raise ValueError("Incomplete annual table")
    return weekdays


def refresh(now, state, local_end):
    today = now.date()
    saved = state.data.get("sse_calendar", {})
    tables, validated = {}, {}
    if not isinstance(saved, dict):
        saved = {}
    for year in (today.year, today.year + 1):
        rows = saved.get(str(year))
        if rows is not None:
            try:
                validated[year] = closed_dates(year, rows)
                tables[str(year)] = rows
            except (ValueError, TypeError, AttributeError, OverflowError):
                LOGGER.warning("Rejected cached SSE calendar for %d", year)
    horizon = max([local_end] + [date(y, 12, 31) for y in validated])
    remaining = (horizon - today).days
    interval = 1 if remaining < 0 else 6 if remaining <= 7 else 24 if remaining <= 45 else 168
    if saved.get("failed"):
        interval = min(interval, 6)
    checked = saved.get("checked")
    if isinstance(checked, (int, float)) and 0 <= now.timestamp() - checked < interval * 3600:
        return validated

    try:
        year, rows = extract_table(download())
        if year not in (today.year, today.year + 1):
            raise ValueError("No current annual schedule")
        validated[year] = closed_dates(year, rows)
        tables[str(year)] = rows
        LOGGER.info("Verified SSE holiday table for %d", year)
    except Exception as error:
        tables["failed"] = True
        LOGGER.warning("SSE calendar refresh failed: %s", type(error).__name__)
    tables["checked"] = now.timestamp()
    state.data["sse_calendar"] = tables
    try:
        state.save()
    except OSError:
        LOGGER.warning("SSE calendar cache write failed; retaining in memory")
    return validated


def session_status(now, exchange, state):
    today = now.date()
    try:
        import exchange_calendars as xcals
        local = xcals.get_calendar(exchange)
        local_end = local.last_session.date()
    except Exception:
        if exchange != "XSHG":
            raise
        local_end = date.min
    tables = refresh(now, state, local_end) if exchange == "XSHG" else {}
    if today <= local_end:
        trading = local.is_session(today)
    elif today.year in tables:
        trading = today.weekday() < 5 and today not in tables[today.year]
    else:
        raise ValueError("CalendarExpired")
    horizon = max([local_end] + [date(y, 12, 31) for y in tables])
    return trading, horizon
