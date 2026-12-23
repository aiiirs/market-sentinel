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

INDICES = (
    ("标普 500", "^GSPC", "sp500_threshold"),
    ("纳斯达克 100", "^NDX", "nasdaq100_threshold"),
    ("道琼斯工业平均指数", "^DJI", "dow_jones_threshold"),
)
SYMBOLS = {name: symbol for name, symbol, _ in INDICES}
SYMBOLS.update({"VIX": "^VIX", "VXN": "^VXN"})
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


def get_json(url, source, **params):
    with requests.Session() as session:
        session.trust_env = os.getenv(f"{source}_DIRECT", "0") != "1"
        response = session.get(url, params=params, headers={"User-Agent": "MarketSentinel/1.0"}, timeout=20)
        response.raise_for_status()
        return response.json()


def hist(symbol):
    result = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}", "YAHOO",
                      period1=473385600, period2=int(time.time()) + 86400, interval="1d")["chart"]["result"][0]
    prices = result["indicators"]["quote"][0]["close"]
    return [(datetime.fromtimestamp(t, NY).date(), float(v))
            for t, v in zip(result["timestamp"], prices, strict=True)
            if v is not None and math.isfinite(v) and v > 0]


def previous_cycle(series, threshold, recovery):
    peak, active, completed = series[0], None, None
    for point in series[1:]:
        if active is None:
            if point[1] >= peak[1]:
                peak = point
            elif point[1] / peak[1] - 1 <= -threshold:
                active = {"p": peak, "t": point}
        else:
            if point[1] < active["t"][1]:
                active["t"] = point
            if point[1] >= active["p"][1] * recovery:
                active["r"] = point
                completed, active, peak = active, None, point
    return completed


def fgi(day, historical=False):
    try:
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        x = get_json(url + (f"/{day}" if historical else ""), "CNN")["fear_and_greed"]
        stamp = datetime.fromisoformat(x["timestamp"].replace("Z", "+00:00"))
        score = float(x["score"])
        if not stamp.tzinfo or stamp.astimezone(NY).date() != day or not 0 <= score <= 100:
            return "暂不可用（来源未返回该日数据）"
        return f"{score:.0f}｜{fgi_stage(score)}"
    except Exception:
        return "暂不可用（不以旧值替代）"


def fgi_stage(score):
    if score < 25:
        return "极度恐惧"
    if score < 45:
        return "恐惧"
    if score <= 55:
        return "中性"
    return "贪婪" if score <= 75 else "极度贪婪"


def stage(value, name):
    limits = (15, 20, 30, 40) if name == "VIX" else (18, 25, 30, 40)
    for limit, label in zip(limits, ("平静", "中性", "紧张", "高波动")):
        if value < limit:
            return label
    return "恐慌"


def build_report(now, day, cycle):
    data = {}
    prior = latest_close(datetime.combine(day, datetime.min.time(), NY))
    for name, symbol in SYMBOLS.items():
        series = [point for point in hist(symbol) if point[0] <= day]
        if [p[0] for p in series[-2:]] != [prior, day]:
            raise ValueError("MisalignedSeries")
        data[name] = series
    lines = [f"**美股收盘日：** {day}", "", "**指数行情**"]
    lows = {}
    cycle = {"dow_jones_threshold": 0.08, **cycle}
    for name, _, key in INDICES:
        series = data[name]
        value, old = series[-1][1], series[-2][1]
        lines.append(f"- **{name.replace(' ', '')}：** {value:,.2f}（{value/old-1:+.2%}）")
        z = previous_cycle(series, float(cycle[key]), float(cycle["recovery_ratio"]))
        if z:
            lines.extend([
                f"- 上轮大跌幅度：{z['t'][1]/z['p'][1]-1:.2%}（{z['t'][0]:%Y-%m}）",
                f"- 当前距上一轮前高：{value/z['p'][1]-1:+.2%}",
                f"- 距离历史高点：{value/max(q[1] for q in series)-1:.2%}",
            ])
            lows.setdefault(z["t"][0], []).append(name.replace(" ", ""))
    lines.extend(["", "**波动与情绪**"])
    for name in ("VIX", "VXN"):
        value, old = data[name][-1][1], data[name][-2][1]
        lines.append(f"**{name}：** {value:.2f}（{value/old-1:+.2%}）｜当前：{stage(value,name)}")
    lines.append("- VIX / VXN 越低：市场越平静、风险偏好通常更高；越高：避险需求与恐慌通常更强。")
    for low, names in lows.items():
        refs = []
        for name in ("VIX", "VXN"):
            value = dict(data[name]).get(low)
            refs.append(f"{name} {value:.2f}（{stage(value, name)}）" if value else f"{name} 暂不可用")
        lines.append(f"- {'、'.join(names)}上一轮低点情绪（{low:%Y-%m}）：" + "｜".join(refs))
    lines.extend(["", f"**CNN Fear & Greed：** {fgi(day)}", "- CNN F&G 越低：市场情绪越恐惧；越高：市场情绪越贪婪。"])
    for low, names in lows.items():
        reference = fgi(low, historical=True)
        if not reference.startswith("暂不可用"):
            lines.append(f"- {'、'.join(names)}上一轮低点情绪参考（{low:%Y-%m}）：CNN F&G {reference}")
    lines.extend(["", f"生成时间：{now:%Y-%m-%d %H:%M}（新加坡时间）"])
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
        report = build_report(now, latest_close(now), settings["cycle"])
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
        report = build_report(now, day, settings["cycle"])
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
