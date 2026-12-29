#!/usr/bin/env python3
"""US close digest. The report date, not the local run date, is the delivery key."""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from runtime_support import Heartbeat, check_webhook, write_json

INDICES = {"标普500": "^GSPC", "纳斯达克100": "^NDX", "道琼斯": "^DJI"}
SYMBOLS = {**INDICES, "VIX": "^VIX", "VXN": "^VXN"}
LOG = logging.getLogger("us_temperature")
NY = ZoneInfo("America/New_York")
RETRY_MINUTES = (0, 5, 15, 30, 60)
# Full closures: https://www.nyse.com/trade/hours-calendars
CLOSED = {
    2026: "0101 0119 0216 0403 0525 0619 0703 0907 1126 1225".split(),
    2027: "0101 0118 0215 0326 0531 0618 0705 0906 1125 1224".split(),
    2028: "0117 0221 0414 0529 0619 0704 0904 1123 1225".split(),
}


def latest_close(now):
    local = now.astimezone(NY)
    day = local.date() - timedelta(days=int(local.hour < 16))
    while True:
        if day.isoformat() in {"2025-12-30", "2025-12-31"}:
            return day  # previous-close comparison for the first session of 2026
        if day.year not in CLOSED:
            raise ValueError("CalendarCoverage")
        if day.weekday() < 5 and day.strftime("%m%d") not in CLOSED[day.year]:
            return day
        day -= timedelta(days=1)


def get_json(url, **params):
    with requests.Session() as session:
        session.trust_env = os.getenv("YAHOO_DIRECT", "0") != "1"
        response = session.get(url, params=params, headers={"User-Agent": "MarketSentinel/1.0"}, timeout=20)
        response.raise_for_status()
        return response.json()


def hist(symbol):
    result = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                      period1=473385600, period2=int(time.time()) + 86400, interval="1d")["chart"]["result"][0]
    prices = result["indicators"]["quote"][0]["close"]
    return [(datetime.fromtimestamp(t, NY).date(), float(v))
            for t, v in zip(result["timestamp"], prices, strict=True)
            if v is not None and math.isfinite(v) and v > 0]


def market_cycles(sp500):
    """Return the last completed window and the start of any ongoing correction."""
    peak = sp500[0]
    active = False
    previous = None
    for point in sp500[1:]:
        if point[1] >= peak[1]:
            if active:
                previous = (peak[0], point[0])
                active = False
            peak = point
        elif point[1] <= peak[1] * 0.90:
            active = True
    return previous, peak[0] if active else None


def drawdown(series, start, end):
    """Select the largest ordered peak-to-trough loss inside the S&P window."""
    window = [p for p in series if start <= p[0] <= end]
    if not window or window[0][0] != start or window[-1][0] != end:
        raise ValueError("IncompleteCycle")
    peak = high = trough = window[0]
    worst = 0.0
    for point in window[1:]:
        if point[1] >= peak[1]:
            peak = point
        loss = point[1] / peak[1] - 1
        if loss < worst:
            worst, high, trough = loss, peak, point
    # Recovery can occur after S&P has already closed this window.
    recovery = next((i for i, (day, price) in enumerate(
        (p for p in series if p[0] > trough[0]), 1) if price >= high[1]), None)
    return {
        "loss": worst, "low_date": trough[0], "high": high[1],
        "days": len(window) - 1, "recovery": recovery if worst else 0,
        "current": window[-1][1] / peak[1] - 1,
        "bounce": window[-1][1] / min(p[1] for p in window) - 1,
    }


def stage(value, name):
    limits = (15, 20, 30, 40) if name == "VIX" else (18, 25, 30, 40)
    for limit, label in zip(limits, ("平静", "中性", "紧张", "高波动")):
        if value < limit:
            return label
    return "恐慌"


def build_report(now, day):
    data = {}
    prior = latest_close(datetime.combine(day, datetime.min.time(), NY))
    for name, symbol in SYMBOLS.items():
        series = sorted({d: v for d, v in hist(symbol) if d <= day}.items())
        if [p[0] for p in series[-2:]] != [prior, day]:
            raise ValueError("MisalignedSeries")
        data[name] = series
    # 飞书可能折叠空行，使用不换行空格占位；普通圆点避免 Markdown 列表影响后续缩进。
    spacer = "\u00a0"
    lines = [f"**美股收盘日：** {day}", spacer, "**📊 指数行情**"]
    for name in INDICES:
        series = data[name]
        value, old = series[-1][1], series[-2][1]
        lines.extend([
            f"**{name}：{value:,.2f}（{value/old-1:+.2%}）**",
            f"　• 距离历史高点：{value/max(p[1] for p in series)-1:.2%}",
        ])

    previous, start = market_cycles(data["标普500"])
    tracked = ("标普500", "纳斯达克100")
    last = {name: drawdown(data[name], *previous) for name in tracked} if previous else {}
    lines.extend([spacer, "**🌡️ 波动与情绪**"])
    for name in ("VIX", "VXN"):
        value, old = data[name][-1][1], data[name][-2][1]
        lines.append(f"**{name}：{value:.2f}（{value/old-1:+.2%}）｜{stage(value, name)}**")
    if previous:
        low = last["标普500"]["low_date"]
        lines.append(f"**上轮标普低点（{low:%Y-%m}）：**")
        for name in ("VIX", "VXN"):
            value = dict(data[name]).get(low)
            label = f"{value:.2f}（{stage(value, name)}）" if value else "暂不可用"
            lines.append(f"　• {name}：{label}")

    if start:
        lines.extend([spacer, "**🔴 当前市场调整**", f"调整周期：{start:%Y-%m} 至今"])
        for name in tracked:
            current = drawdown(data[name], start, day)
            if name == "标普500":
                lines.append(f"已持续：{current['days']} 个交易日")
            lines.extend([
                f"**{name}**",
                f"　• 当前回撤：{current['current']:.2%}",
                f"　• 本轮最大回撤：{current['loss']:.2%}（{current['low_date']:%Y-%m}）",
                f"　• 距离本轮低点：{current['bounce']:+.2%}",
            ])

    lines.extend([spacer, "**📉 上轮市场调整**"])
    if previous:
        lines.append(f"调整周期：{previous[0]:%Y-%m} 至 {previous[1]:%Y-%m}")
        for name, stats in last.items():
            days = stats["recovery"]
            duration = "尚未恢复" if days is None else f"{days} 个交易日"
            lines.extend([
                f"**{name}**",
                f"　• 最大回撤：{stats['loss']:.2%}（{stats['low_date']:%Y-%m}）",
                f"　• 恢复前高耗时：{duration}",
                f"　• 当前距上轮前高：{data[name][-1][1]/stats['high']-1:+.2%}",
            ])
    else:
        lines.append("暂无已完成的市场调整")
    return {"msg_type": "interactive", "card": {
        "header": {"title": {"tag": "plain_text", "content": "美股温度日报"}, "template": "blue"},
        "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
    }}


def deliver(card):
    response = requests.post(os.environ["US_MARKET_TEMPERATURE_FEISHU_WEBHOOK"], json=card, timeout=20)
    check_webhook(response)


def tick(now, settings, state_path, heartbeat, preview=False):
    schedule = settings["schedule"]
    if preview:
        report = build_report(now, latest_close(now))
        print(report["card"]["elements"][0]["content"])
        return
    if not schedule.get("send_enabled", True):
        heartbeat.update("推送未启用")
        return
    if (now.hour, now.minute) < (schedule["hour"], schedule["minute"]):
        heartbeat.update("等待发送时间")
        return
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    today = str(now.date())
    if state.get("date") != today:
        state = {"date": today, "sent": state.get("sent"), "first": now.timestamp(), "tries": 0}
    tries = state["tries"]
    if tries >= len(RETRY_MINUTES):
        heartbeat.update("今日重试已用尽", attempts=tries)
        return
    if now.timestamp() < state["first"] + RETRY_MINUTES[tries] * 60:
        heartbeat.update("等待重试", attempts=tries)
        return
    try:
        day = latest_close(now)
        if state.get("sent") == str(day):
            heartbeat.update("本收盘日已发送", sent=str(day))
            return
        report = build_report(now, day)
        deliver(report)
    except Exception as error:
        state["tries"] += 1
        write_json(state_path, state)
        heartbeat.update("日报失败", False, attempts=state["tries"], error=type(error).__name__)
        LOG.error("日报失败：%s", type(error).__name__)
        if state["tries"] == len(RETRY_MINUTES):
            try:
                deliver({"msg_type": "text", "content": {"text": "美股温度日报多次重试失败，请检查数据源和推送通道。"}})
            except Exception as health_error:
                LOG.error("健康提醒失败：%s", type(health_error).__name__)
        return
    state.update(sent=str(day), tries=0)
    write_json(state_path, state)
    heartbeat.update("已发送", True, sent=str(day), attempts=tries + 1, error=None)
    write_json(state_path.with_name("latest_report.json"), report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("temperature.toml"))
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    settings = tomllib.loads(args.config.read_text())
    schedule = settings["schedule"]
    zone = ZoneInfo(schedule["timezone"])
    heartbeat = Heartbeat()
    while True:
        tick(datetime.now(zone), settings, Path("data/us_market_temperature_state.json"), heartbeat, args.preview)
        if args.preview:
            return
        time.sleep(max(15, min(60, schedule["poll_seconds"])))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        LOG.error("日报进程异常：%s", type(error).__name__)
        raise SystemExit(1) from None
