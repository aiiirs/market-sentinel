#!/usr/bin/env python3
"""Monitor A-share QDII ETF IOPV premiums and notify a Feishu bot.

Run with: python3 market_sentinel.py --config config.toml
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 is unsupported.
    import tomli as tomllib


from runtime_support import Heartbeat, check_webhook
from sse_calendar import session_status

SHANGHAI = ZoneInfo("Asia/Shanghai")
LOGGER = logging.getLogger("market_sentinel")


class ConfigurationError(ValueError):
    """Raised for unsafe or incomplete configuration."""


@dataclass(frozen=True)
class EtfConfig:
    code: str
    name: str
    threshold: float
    group: str


@dataclass(frozen=True)
class SpreadRule:
    target: str
    reference: str
    threshold: float
    message: str


@dataclass(frozen=True)
class SpreadConfig:
    enabled: bool
    rules: tuple[SpreadRule, ...]
    cooldown_seconds: int
    repeat_gap: float = 0.5


def parse_rules(raw, groups, enabled):
    rows = raw.get("rules")
    if "rules" not in raw:
        # Older files only describe the Nasdaq/US50 pair. Retire the reverse alert.
        rows = [dict(target="纳斯达克", reference="美国50",
                     threshold=raw.get("to_nasdaq_threshold", 5.0), message="可以转回纳指")]
    if not isinstance(rows, list):
        raise ConfigurationError("Expected [[spread_alerts.rules]]")
    rules = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("enabled", True), bool):
            raise ConfigurationError("Invalid spread rule")
        if not row.get("enabled", True):
            continue
        for field in ("target", "reference", "message"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ConfigurationError(f"Missing spread rule {field}")
        target, reference = row["target"].strip(), row["reference"].strip()
        pair = (target, reference)
        if target == reference or pair in rules or (enabled and not set(pair) <= groups):
            raise ConfigurationError(f"Invalid or duplicate spread pair: {pair}")
        threshold = row.get("threshold")
        if type(threshold) not in (int, float) or not math.isfinite(threshold):
            raise ConfigurationError("Invalid spread threshold")
        rules[pair] = SpreadRule(target, reference, threshold, row["message"].strip())
    return tuple(rules.values())


@dataclass(frozen=True)
class AppConfig:
    etfs: dict[str, EtfConfig]
    poll_seconds: int
    cooldown_seconds: int
    summary_interval_seconds: int
    summary_groups: tuple[str, ...]
    spread_alerts: SpreadConfig
    health_cooldown_seconds: int
    failure_alert_after_rounds: int
    random_delay_min_seconds: float
    random_delay_max_seconds: float
    max_retries: int
    retry_delay_seconds: float
    request_timeout_seconds: float
    state_file: Path
    log_file: Path
    webhook_url: str
    health_webhook_url: str | None
    exchange_calendar: str
    direct_quotes: bool = True


@dataclass(frozen=True)
class Quote:
    code: str
    name: str
    price: float
    iopv: float
    premium_rate: float
    as_of: datetime | None = None


@dataclass(frozen=True)
class UnavailableQuote:
    """An ETF without a usable, current-session premium quote."""

    code: str
    name: str
    reason: str


def _required(mapping: Mapping[str, Any], key: str) -> Any:
    value = mapping.get(key)
    if value is None or value == "":
        raise ConfigurationError(f"Missing configuration value: {key}")
    return value


def _env_value(env_name: str, required: bool = True) -> str | None:
    value = os.getenv(env_name, "").strip()
    if not value and required:
        raise ConfigurationError(f"Environment variable {env_name} is not set")
    return value or None


def load_config(path: Path) -> AppConfig:
    """Load configuration while keeping webhook secrets in environment variables."""
    with path.open("rb") as config_file:
        raw = tomllib.load(config_file)

    monitor = _required(raw, "monitor")
    feishu = _required(raw, "feishu")
    calendar = raw.get("calendar", {})
    raw_etfs = _required(raw, "etfs")
    if not isinstance(raw_etfs, dict) or not raw_etfs:
        raise ConfigurationError("At least one ETF must be configured")

    etfs: dict[str, EtfConfig] = {}
    for code, item in raw_etfs.items():
        normalized_code = str(code).zfill(6)
        threshold = float(_required(item, "threshold"))
        etfs[normalized_code] = EtfConfig(
            code=normalized_code,
            name=str(_required(item, "name")),
            threshold=threshold,
            group=str(item.get("group", "其他")),
        )

    delay_min = float(_required(monitor, "random_delay_min_seconds"))
    delay_max = float(_required(monitor, "random_delay_max_seconds"))
    if delay_min < 0 or delay_max < delay_min:
        raise ConfigurationError("Invalid random delay range")
    summary_interval_seconds = int(_required(monitor, "summary_interval_seconds"))
    if summary_interval_seconds < 0:
        raise ConfigurationError("summary_interval_seconds cannot be negative")
    raw_summary_groups = monitor.get("summary_groups", [])
    if not isinstance(raw_summary_groups, list) or not all(isinstance(group, str) and group for group in raw_summary_groups):
        raise ConfigurationError("summary_groups must be a list of non-empty group names")

    raw_spread = raw.get("spread_alerts", {})
    if not isinstance(raw_spread, dict):
        raise ConfigurationError("spread_alerts must be a table")
    enabled = raw_spread.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigurationError("spread_alerts.enabled must be a boolean")
    rules = parse_rules(raw_spread, {etf.group for etf in etfs.values()}, enabled)
    spread_cooldown = int(raw_spread.get("cooldown_seconds", 1800))
    repeat_gap = float(raw_spread.get("repeat_gap", 0.5))
    direct = monitor.get("direct_quotes", True)
    if not isinstance(direct, bool) or not math.isfinite(repeat_gap) or repeat_gap <= 0:
        raise ConfigurationError("Invalid direct_quotes or repeat_gap")
    if spread_cooldown < 0:
        raise ConfigurationError("spread cooldown_seconds cannot be negative")

    webhook_env = str(_required(feishu, "webhook_env"))
    health_webhook_env = str(feishu.get("health_webhook_env", "")).strip()
    return AppConfig(
        etfs=etfs,
        direct_quotes=direct,
        poll_seconds=int(_required(monitor, "poll_seconds")),
        cooldown_seconds=int(_required(monitor, "cooldown_seconds")),
        summary_interval_seconds=summary_interval_seconds,
        summary_groups=tuple(raw_summary_groups),
        spread_alerts=SpreadConfig(enabled, rules, spread_cooldown, repeat_gap),
        health_cooldown_seconds=int(_required(monitor, "health_cooldown_seconds")),
        failure_alert_after_rounds=int(_required(monitor, "failure_alert_after_rounds")),
        random_delay_min_seconds=delay_min,
        random_delay_max_seconds=delay_max,
        max_retries=int(_required(monitor, "max_retries")),
        retry_delay_seconds=float(_required(monitor, "retry_delay_seconds")),
        request_timeout_seconds=float(_required(monitor, "request_timeout_seconds")),
        state_file=Path(str(_required(monitor, "state_file"))).expanduser(),
        log_file=Path(str(_required(monitor, "log_file"))).expanduser(),
        webhook_url=str(_env_value(webhook_env)),
        health_webhook_url=_env_value(health_webhook_env, required=False)
        if health_webhook_env
        else None,
        exchange_calendar=str(calendar.get("exchange", "XSHG")),
    )


def configure_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(log_file, encoding="utf-8")],
    )


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None  # NaN is not a usable quote.


def premium_rate_from_values(price: float, iopv: float, discount_rate: float | None) -> float:
    """Return premium rate in percent.

    AKShare labels its field ``基金折价率``: a positive number means a discount,
    so it has the opposite sign to this application's IOPV premium rate.
    """
    return -discount_rate if discount_rate is not None else (price - iopv) / iopv * 100


def quote_time_of(timestamp: Any) -> datetime | None:
    try:
        if isinstance(timestamp, (float, int)) or str(timestamp).isdigit():
            seconds = float(timestamp)
            return datetime.fromtimestamp(seconds / 1000 if seconds >= 1e12 else seconds, SHANGHAI)
        value = datetime.fromisoformat(str(timestamp))
        return value.astimezone(SHANGHAI) if value.tzinfo else value.replace(tzinfo=SHANGHAI)
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _quote_or_unavailable(
    code: str, name: str, price: Any, iopv: Any, discount_rate: Any,
    volume: Any, open_price: Any, timestamp: Any, now: datetime,
) -> Quote | UnavailableQuote:
    """A price left over from a halted/pre-open session is not an actionable premium."""
    volume_value = _as_float(volume)
    open_value = _as_float(open_price)
    local = now.astimezone(SHANGHAI)
    stamp = quote_time_of(timestamp)
    if stamp and (stamp.date() != local.date() or not -60 <= (local - stamp).total_seconds() <= 600):
        reason = "行情未更新"
    elif volume_value == 0 and not open_value:
        reason = "停牌中"
    elif stamp is None or not is_trading_time(stamp) or (local.hour >= 13 and stamp.hour < 13):
        reason = "行情未更新"
    elif not volume_value or volume_value < 0 or not open_value or open_value < 0:
        reason = "成交数据缺失"
    else:
        price_value = _as_float(price)
        iopv_value = _as_float(iopv)
        if price_value is not None and iopv_value is not None and price_value > 0 and iopv_value > 0:
            return Quote(code, name, price_value, iopv_value,
                         premium_rate_from_values(price_value, iopv_value, _as_float(discount_rate)), stamp)
        reason = "价格或IOPV不可用"
    LOGGER.warning("Premium unknown for %s: %s", code, reason)
    return UnavailableQuote(code, name, reason)


def is_trading_day(now: datetime, exchange: str) -> bool:
    """Return whether *now* falls on a published session of the exchange."""
    import exchange_calendars as xcals

    try:
        calendar = xcals.get_calendar(exchange)
        return bool(calendar.is_session(now.date()))
    except Exception as error:
        LOGGER.error("Calendar check failed: %s", type(error).__name__)
        return False


def is_trading_time(now: datetime) -> bool:
    """Return whether Shanghai local time falls in an A-share continuous session."""
    local_time = now.astimezone(SHANGHAI).time()
    return (clock_time(9, 30) <= local_time < clock_time(11, 30)) or (
        clock_time(13, 0) <= local_time < clock_time(15, 0)
    )


def should_poll(now: datetime, exchange: str) -> bool:
    return is_trading_time(now) and is_trading_day(now.astimezone(SHANGHAI), exchange)


class StateStore:
    """Small JSON state store that survives process restarts."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"etf_alerts": {}, "health_alerts": {}, "source_failure_rounds": 0}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.data.update(data)
        except (OSError, json.JSONDecodeError) as error:
            LOGGER.warning("Unable to load state file %s: %s", self.path, type(error).__name__)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary_path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        temporary_path.replace(self.path)

    def in_cooldown(self, category: str, key: str, cooldown_seconds: int, now: datetime) -> bool:
        raw_timestamp = self.data.get(category, {}).get(key)
        if not raw_timestamp:
            return False
        try:
            previous = datetime.fromisoformat(raw_timestamp)
        except ValueError:
            return False
        return now - previous < timedelta(seconds=cooldown_seconds)

    def mark_sent(self, category: str, key: str, now: datetime) -> None:
        self.data.setdefault(category, {})[key] = now.isoformat()
        self.save()


def request_with_retry(
    operation: Callable[[], Any], config: AppConfig, description: str
) -> Any:
    """Run an external request with jitter, bounded retries and clear logging."""
    last_error: Exception | None = None
    for attempt in range(1, config.max_retries + 1):
        time.sleep(random.uniform(config.random_delay_min_seconds, config.random_delay_max_seconds))
        try:
            return operation()
        except Exception as error:  # Network and upstream-library exceptions vary by provider.
            last_error = error
            LOGGER.warning("%s failed (%s/%s): %s", description, attempt, config.max_retries, type(error).__name__)
            if attempt < config.max_retries:
                time.sleep(config.retry_delay_seconds * attempt)
    raise RuntimeError(f"{description} failed after {config.max_retries} attempts") from last_error


def failure_kind(error: Exception) -> str:
    # Only classify by exception type; URLs and response bodies can contain credentials.
    cause = error.__cause__ or error
    return type(cause).__name__


def fetch_quotes_from_akshare(config: AppConfig) -> dict[str, Quote | UnavailableQuote]:
    """Fetch all ETF quotes once, then retain only the configured ETF codes."""
    def fetch() -> Any:
        import akshare as ak

        return ak.fund_etf_spot_em()

    dataframe = request_with_retry(fetch, config, "AKShare ETF quote request")
    required_columns = {"代码", "最新价", "IOPV实时估值", "成交量", "开盘价"}
    missing = required_columns.difference(dataframe.columns)
    if missing:
        raise RuntimeError(f"AKShare response is missing required columns: {sorted(missing)}")

    rows = dataframe[dataframe["代码"].astype(str).str.zfill(6).isin(config.etfs)]
    quotes: dict[str, Quote | UnavailableQuote] = {}
    now = datetime.now(SHANGHAI)
    for _, row in rows.iterrows():
        code = str(row["代码"]).zfill(6)
        quotes[code] = _quote_or_unavailable(
            code, config.etfs[code].name, row["最新价"], row["IOPV实时估值"],
            row.get("基金折价率"), row["成交量"], row["开盘价"],
            row.get("更新时间"), now,
        )
    return quotes


def fetch_targeted_quotes(config: AppConfig) -> dict[str, Quote | UnavailableQuote]:
    """Fetch only configured ETFs from Eastmoney, avoiding all-market pagination."""
    import requests

    codes = sorted(config.etfs)
    secids = ",".join(
        f"{1 if code.startswith(('5', '6', '9')) else 0}.{code}" for code in codes
    )
    params = {
        "secids": secids,
        "fields": "f2,f5,f12,f14,f17,f124,f152,f402,f441",
        "fltt": "2",
    }

    def fetch() -> Any:
        errors: list[str] = []
        for host in ("push2.eastmoney.com", "82.push2.eastmoney.com", "88.push2.eastmoney.com"):
            try:
                response = session.get(
                    f"https://{host}/api/qt/ulist.np/get",
                    params=params,
                    headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
                    timeout=config.request_timeout_seconds,
                )
                response.raise_for_status()
                payload = response.json()
                rows = payload.get("data", {}).get("diff", [])
                if payload.get("rc") == 0 and rows:
                    return rows
                errors.append(f"{host}: invalid payload")
            except Exception as error:
                errors.append(type(error).__name__)
                LOGGER.warning("Targeted request %s: %s", host, type(error).__name__)
        raise RuntimeError("; ".join(errors))

    with requests.Session() as session:
        session.trust_env = not config.direct_quotes
        # Try the three hosts once, then switch upstream without another retry cycle.
        rows = fetch()
    quotes: dict[str, Quote | UnavailableQuote] = {}
    now = datetime.now(SHANGHAI)
    for row in rows:
        code = str(row.get("f12", "")).zfill(6)
        if code not in config.etfs:
            continue
        quotes[code] = _quote_or_unavailable(
            code, config.etfs[code].name, row.get("f2"), row.get("f441"),
            row.get("f402"), row.get("f5"), row.get("f17"), row.get("f124"), now,
        )
    if not quotes:
        raise RuntimeError("Eastmoney targeted response contained no configured ETF quotes")
    return quotes


def fill_from_snapshot(config, quotes, path, now):
    """Optional normalized live IOPV feed, never mix price and IOPV from different rows."""
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict):
        raise ValueError("InvalidSnapshot")
    for code, etf in config.etfs.items():
        existing = quotes.get(code)
        if isinstance(existing, Quote) or (existing and existing.reason == "停牌中"):
            continue
        row = snapshot.get(code)
        if not isinstance(row, dict):
            continue
        candidate = _quote_or_unavailable(
            code, etf.name, row.get("price"), row.get("iopv"), None, row.get("volume"),
            row.get("open"), row.get("timestamp"), now)
        if isinstance(candidate, Quote):
            quotes[code] = candidate
            LOGGER.info("Supplemented %s from independent snapshot", code)


def tencent_symbols(codes):
    return {("sh" if code.startswith(("5", "6", "9")) else "sz") + code: code for code in codes}


def parse_tencent(text, symbols, config, now):
    """Unofficial ETF layout. Require a matching independent premium field."""
    result = {}
    for line in text.split(";"):
        key, _, body = line.strip().partition("=")
        code = symbols.get(key.removeprefix("v_"))
        parts = body.strip('"').split("~")
        if not code or len(parts) < 83 or parts[2] != code or parts[61] != "ETF" or parts[82] != "CNY":
            continue
        try:
            stamp = datetime.strptime(parts[30], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
        except ValueError:
            continue
        # [78] intraday reference value, never [81] published NAV.
        quote = _quote_or_unavailable(code, config.etfs[code].name, parts[3], parts[78], None,
                                      parts[6], parts[5], stamp, now)
        if isinstance(quote, Quote):
            reported = _as_float(parts[77])
            if reported is None or abs(quote.premium_rate - reported) > 0.03:
                LOGGER.warning("Tencent premium mismatch for %s", code)
                continue
        result[code] = quote
    return result


def fetch_tencent_quotes(config, codes):
    import requests

    result = {}
    with requests.Session() as session:
        session.trust_env = not config.direct_quotes
        for start in range(0, len(codes), 40):
            symbols = tencent_symbols(codes[start:start + 40])
            try:
                response = session.get("https://qt.gtimg.cn/q=" + ",".join(symbols),
                                       timeout=config.request_timeout_seconds)
                response.raise_for_status()
                result.update(parse_tencent(response.content.decode("gb18030", errors="replace"),
                                            symbols, config, datetime.now(SHANGHAI)))
            except requests.RequestException as error:
                LOGGER.warning("Tencent request failed: %s", type(error).__name__)
    return result


def needs_quote(item):
    return not isinstance(item, Quote) and not (isinstance(item, UnavailableQuote) and item.reason == "停牌中")


def fetch_quotes(config: AppConfig) -> dict[str, Quote | UnavailableQuote]:
    snapshot = os.getenv("MARKET_IOPV_SNAPSHOT")
    try:
        quotes = fetch_targeted_quotes(config)
    except Exception as error:
        LOGGER.warning("Targeted quote request failed: %s", type(error).__name__)
        quotes = {}

    def missing():
        return sorted(code for code in config.etfs if needs_quote(quotes.get(code)))

    def supplement(source, candidates):
        filled = 0
        for code in missing():
            item = candidates.get(code)
            if not needs_quote(item):
                quotes[code] = item
                filled += 1
        LOGGER.info("%s fallback filled %d, still missing %d", source, filled, len(missing()))

    if missing():
        try:
            supplement("Tencent", fetch_tencent_quotes(config, missing()))
        except Exception as error:
            LOGGER.warning("Tencent fallback failed: %s", type(error).__name__)
    if snapshot and missing():
        try:
            fill_from_snapshot(config, quotes, Path(snapshot), datetime.now(SHANGHAI))
        except (OSError, ValueError) as error:
            LOGGER.warning("Independent snapshot unavailable: %s", type(error).__name__)
    if missing():
        try:
            supplement("AKShare", fetch_quotes_from_akshare(config))
        except Exception as error:
            if not quotes:
                raise
            LOGGER.warning("AKShare fallback failed: %s", type(error).__name__)
    now = datetime.now(SHANGHAI)
    for code, item in quotes.items():
        if isinstance(item, Quote) and item.as_of and (
            (now - item.as_of).total_seconds() > 600 or not is_trading_time(now)
            or (now.hour >= 13 and item.as_of.hour < 13)
        ):
            quotes[code] = UnavailableQuote(code, item.name, "行情未更新")
    return quotes


def _card(title: str, lines: list[str], color: str) -> dict[str, Any]:
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
        },
    }


def low_premium_card(quote: Quote, threshold: float, now: datetime) -> dict[str, Any]:
    return _card(
        "QDII ETF 低溢价提醒",
        [
            f"**ETF：** {quote.name}（`{quote.code}`）",
            f"**当前价格：** {quote.price:.4f}",
            f"**IOPV：** {quote.iopv:.4f}",
            f"**当前溢价率：** {quote.premium_rate:.2f}%",
            f"**触发阈值：** ≤ {threshold:.2f}%",
            f"**触发时间：** {now.astimezone(SHANGHAI):%Y-%m-%d %H:%M:%S}（北京时间）",
        ],
        "orange",
    )


def spread_card(rule: SpreadRule, target: Quote, reference: Quote, gap: float, now: datetime) -> dict[str, Any]:
    return _card(
        "MarketSentinel · 跨组溢价差提醒",
        [
            f"**提示：** {rule.message}",
            f"**{rule.target}最低：** {target.name}（`{target.code}`）{target.premium_rate:+.2f}%",
            f"**{rule.reference}最高：** {reference.name}（`{reference.code}`）{reference.premium_rate:+.2f}%",
            f"**{rule.target}－{rule.reference}：** {gap:+.2f} 个百分点（触发条件 小于 {rule.threshold:.2f}）",
            f"**时间：** {now.astimezone(SHANGHAI):%Y-%m-%d %H:%M:%S}（北京时间）",
            "**说明：** 仅比较场内溢价差，未计交易费用、跟踪误差或税费。",
        ],
        "orange",
    )


def health_card(kind: str, details: str, now: datetime) -> dict[str, Any]:
    return _card(
        "MarketSentinel 健康告警",
        [
            f"**类型：** {kind}",
            f"**详情：** {details}",
            f"**时间：** {now.astimezone(SHANGHAI):%Y-%m-%d %H:%M:%S}（北京时间）",
        ],
        "red",
    )


def spread_snapshot(quotes: Mapping[str, Quote | UnavailableQuote], config: AppConfig,
                    rule: SpreadRule) -> tuple[Quote, Quote, float] | str:
    """Use the same eligible quotes and extrema for summaries and alerts."""
    def valid(group):
        rows = [quotes.get(code) for code, etf in config.etfs.items() if etf.group == group]
        if rows and all(isinstance(q, UnavailableQuote) and q.reason == "停牌中" for q in rows):
            return None
        return [q for q in rows if isinstance(q, Quote)]

    targets, references = valid(rule.target), valid(rule.reference)
    if targets is None or references is None:
        return "停牌中"
    if not targets or not references:
        return "未知"
    target = min(targets, key=lambda q: q.premium_rate)
    reference = max(references, key=lambda q: q.premium_rate)
    return target, reference, round(target.premium_rate - reference.premium_rate, 8)


def summary_card(quotes: Mapping[str, Quote | UnavailableQuote], config: AppConfig, now: datetime) -> dict[str, Any]:
    """Show one line per group, excluding unavailable ETFs from premium ranges."""
    grouped_rates: dict[str, list[float]] = {group: [] for group in config.summary_groups}
    grouped_suspended: dict[str, int] = {group: 0 for group in config.summary_groups}
    grouped_unknown: dict[str, int] = {group: 0 for group in config.summary_groups}
    grouped_thresholds: dict[str, set[float]] = {group: set() for group in config.summary_groups}
    for etf in config.etfs.values():
        if etf.group in grouped_thresholds:
            grouped_thresholds[etf.group].add(etf.threshold)
    for code, etf in config.etfs.items():
        group = etf.group
        if group not in grouped_rates:
            continue
        quote = quotes.get(code)
        if isinstance(quote, Quote):
            grouped_rates[group].append(quote.premium_rate)
        elif isinstance(quote, UnavailableQuote):
            if quote.reason == "停牌中":
                grouped_suspended[group] += 1
            else:
                grouped_unknown[group] += 1
        else:
            grouped_unknown[group] += 1

    lines = ["**本轮实时溢价范围：**"]
    for group in config.summary_groups:
        rates = grouped_rates[group]
        thresholds = sorted(grouped_thresholds[group])
        threshold_text = (
            f"≤ {thresholds[0]:.2f}%"
            if len(thresholds) == 1
            else f"≤ {thresholds[0]:.2f}% 至 {thresholds[-1]:.2f}%"
            if thresholds
            else "未配置"
        )
        if len(rates) == 1:
            lines.append(f"- **{group} 溢价：** {rates[0]:+.2f}%｜**告警阈值：** {threshold_text}")
        elif rates:
            lines.append(
                f"- **{group}：** {min(rates):+.2f}% 至 {max(rates):+.2f}%｜"
                f"**告警阈值：** {threshold_text}"
            )
        elif grouped_suspended[group] and not grouped_unknown[group]:
            lines.append(f"- **{group} 溢价：** 停牌中｜**告警阈值：** {threshold_text}")
        else:
            lines.append(f"- **{group} 溢价：** 未知｜**告警阈值：** {threshold_text}")
    if config.spread_alerts.enabled and config.spread_alerts.rules:
        lines.extend(["", "**跨组溢价差（百分点）：**"])
        for rule in config.spread_alerts.rules:
            snapshot = spread_snapshot(quotes, config, rule)
            value = snapshot if isinstance(snapshot, str) else f"{snapshot[2]:+.2f}"
            lines.append(f"- **{rule.target}－{rule.reference}：** {value}｜"
                         f"**告警阈值：** 小于 {rule.threshold:.2f}")
        lines.append("")
    lines.append(f"**更新时间：** {now.astimezone(SHANGHAI):%Y-%m-%d %H:%M:%S}（北京时间）")
    return _card("MarketSentinel · ETF 实时溢价汇总", lines, "blue")


def send_card(url: str, card: dict[str, Any], config: AppConfig) -> None:
    # Keep imports lazy so local configuration and unit tests can run before
    # production dependencies have been installed.
    import requests

    def post() -> None:
        response = requests.post(url, json=card, timeout=config.request_timeout_seconds)
        check_webhook(response)

    request_with_retry(post, config, "Feishu webhook request")


class Monitor:
    def __init__(self, config: AppConfig, state: StateStore) -> None:
        self.config = config
        self.state = state
        self.heartbeat = Heartbeat()
        self.push_failed = False

    def _send_health_alert(self, key: str, details: str, now: datetime) -> None:
        if self.state.in_cooldown("health_alerts", key, self.config.health_cooldown_seconds, now):
            return
        webhook = self.config.health_webhook_url or self.config.webhook_url
        try:
            send_card(webhook, health_card(key, details, now), self.config)
        except Exception as error:
            LOGGER.error("Unable to send health alert (%s): %s", key, type(error).__name__)
            return
        self.state.mark_sent("health_alerts", key, now)

    def _send_summary(self, quotes: Mapping[str, Quote | UnavailableQuote], now: datetime) -> None:
        interval = self.config.summary_interval_seconds
        if interval == 0 or self.state.in_cooldown("summary_alerts", "all", interval, now):
            return
        try:
            send_card(self.config.webhook_url, summary_card(quotes, self.config, now), self.config)
        except Exception as error:
            LOGGER.error("Unable to send ETF premium summary: %s", type(error).__name__)
            self.push_failed = True
            self._send_health_alert("飞书推送异常", f"实时溢价汇总发送失败：{type(error).__name__}", now)
            return
        self.state.mark_sent("summary_alerts", "all", now)
        LOGGER.info("ETF premium summary sent for %s quotes", len(quotes))

    def _send_spread_alert(self, quotes: Mapping[str, Quote | UnavailableQuote], now: datetime) -> None:
        config = self.config.spread_alerts
        if not config.enabled:
            return
        for rule in config.rules:
            snapshot = spread_snapshot(quotes, self.config, rule)
            if isinstance(snapshot, str):
                continue
            target, reference, gap = snapshot
            if gap < rule.threshold:
                self._notify_spread(rule, target, reference, gap, now)

    def _notify_spread(self, rule: SpreadRule, target: Quote, reference: Quote,
                       gap: float, now: datetime) -> None:
        config = self.config.spread_alerts
        direction = json.dumps([rule.target, rule.reference], ensure_ascii=False)
        # Preserve the existing Nasdaq cooldown across upgrades.
        if (rule.target, rule.reference) == ("纳斯达克", "美国50"):
            direction = "to_nasdaq"
        previous = self.state.data.get("spread_alerts", {}).get(direction, "")
        if previous.startswith(now.date().isoformat()):
            last = self.state.data.get("spread_gaps", {}).get(direction)
            improved = last is not None and round(last - gap, 8) >= config.repeat_gap
            if not improved and self.state.in_cooldown("spread_alerts", direction, config.cooldown_seconds, now):
                return
        try:
            send_card(self.config.webhook_url,
                      spread_card(rule, target, reference, gap, now), self.config)
        except Exception as error:
            LOGGER.error("Unable to send spread alert (%s): %s", direction, type(error).__name__)
            self.push_failed = True
            self._send_health_alert("飞书推送异常", f"跨组溢价差提醒发送失败：{type(error).__name__}", now)
            return
        self.state.data.pop("spread_position", None)
        self.state.data.setdefault("spread_gaps", {})[direction] = gap
        self.state.mark_sent("spread_alerts", direction, now)
        LOGGER.info("Spread alert %s sent at %.2f percentage points", direction, gap)

    def run_once(self, now: datetime | None = None) -> None:
        now = now or datetime.now(SHANGHAI)
        self.push_failed = False
        try:
            quotes = fetch_quotes(self.config)
        except Exception as error:
            failures = int(self.state.data.get("source_failure_rounds", 0)) + 1
            self.state.data["source_failure_rounds"] = failures
            self.state.save()
            self.heartbeat.update("行情请求失败", False, error=failure_kind(error))
            LOGGER.error("ETF quote round failed (%s consecutive rounds): %s", failures, failure_kind(error))
            if failures >= self.config.failure_alert_after_rounds:
                self._send_health_alert("数据源异常", f"连续失败 {failures} 轮：{failure_kind(error)}", now)
            return

        unknown = [code for code in self.config.etfs if code not in quotes or
                   (isinstance(quotes[code], UnavailableQuote) and quotes[code].reason != "停牌中")]
        failures = int(self.state.data["source_failure_rounds"]) + 1 if unknown else 0
        if failures != self.state.data["source_failure_rounds"]:
            self.state.data["source_failure_rounds"] = failures
            self.state.save()
        if unknown and failures >= self.config.failure_alert_after_rounds:
            self._send_health_alert("数据源异常", f"连续 {failures} 轮行情不全，本轮未知 {len(unknown)} 只", now)
        self._send_summary(quotes, now)
        self._send_spread_alert(quotes, now)

        for code, quote in quotes.items():
            if isinstance(quote, UnavailableQuote):
                LOGGER.info("No premium alert for %s: %s", code, quote.reason)
                continue
            etf = self.config.etfs[code]
            if quote.premium_rate > etf.threshold:
                continue
            if self.state.in_cooldown("etf_alerts", code, self.config.cooldown_seconds, now):
                LOGGER.info("%s is in notification cooldown", code)
                continue
            try:
                send_card(self.config.webhook_url, low_premium_card(quote, etf.threshold, now), self.config)
            except Exception as error:
                LOGGER.error("Unable to send low-premium alert for %s: %s", code, type(error).__name__)
                self.push_failed = True
                self._send_health_alert("飞书推送异常", f"{code} 的低溢价通知发送失败：{type(error).__name__}", now)
                continue
            self.state.mark_sent("etf_alerts", code, now)
            LOGGER.info("Low-premium alert sent for %s at %.2f%%", code, quote.premium_rate)

        phase = "推送失败" if self.push_failed else "行情不全" if unknown else "轮询完成"
        self.heartbeat.update(phase, not unknown and not self.push_failed, missing=len(unknown), error=None)

    def tick(self, now):
        try:
            trading, last = session_status(now, self.config.exchange_calendar, self.state)
            remaining = (last - now.date()).days
        except Exception as error:
            self.heartbeat.update("日历不可用，暂停", False)
            self._send_health_alert("交易日历不可用", "仅暂停 ETF 轮询，请核查交易日历覆盖范围", now)
            LOGGER.error("Calendar unavailable: %s", type(error).__name__)
            return
        if remaining <= 30 and not self.state.data.get("health_alerts", {}).get("日历即将到期", "").startswith(str(now.date())):
            self._send_health_alert("日历即将到期", f"当前覆盖至 {last}，正在定期检查上交所新日历", now)
        if self.heartbeat.fields.get("phase") == "日历不可用，暂停":
            self.heartbeat.fields["failures"] = 0
        self.heartbeat.update("等待交易时段", calendar_end=str(last))
        if trading and is_trading_time(now):
            self.run_once(now)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"), help="TOML configuration path")
    parser.add_argument("--once", action="store_true", help="Run at most one polling round, then exit")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        config = load_config(args.config)
    except (ConfigurationError, OSError, tomllib.TOMLDecodeError) as error:
        print(f"Configuration error: {type(error).__name__}", file=sys.stderr)
        return 2
    configure_logging(config.log_file)
    if config.direct_quotes:
        # AKShare owns its requests session. Scope bypass to Eastmoney in this child only.
        bypass = os.environ.get("no_proxy", os.environ.get("NO_PROXY", ""))
        os.environ["no_proxy"] = ",".join(filter(None, (bypass, ".eastmoney.com")))
    monitor = Monitor(config, StateStore(config.state_file))
    LOGGER.info("MarketSentinel started with %s configured ETFs", len(config.etfs))
    while True:
        now = datetime.now(SHANGHAI)
        monitor.tick(now)
        if args.once:
            return 0
        time.sleep(config.poll_seconds)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        LOGGER.error("Market service exited: %s", type(error).__name__)
        raise SystemExit(1) from None
