# MarketSentinel

[English](README.md) | [简体中文](README.zh-CN.md)

MarketSentinel monitors the IOPV premium of selected China-listed ETFs during A-share trading sessions. It fetches configured ETF quotes through Eastmoney’s targeted endpoint, with Tencent and then AKShare as fallbacks, and sends Feishu (Lark) incoming-Webhook notifications when a configured premium threshold is met.

> **Disclaimer**
> This project is for information monitoring and technical experimentation only. It is not investment advice. Public market data may be delayed, incomplete, unavailable, or incorrect. Do not use this project for trading automation.

## What it does

For every polling round, MarketSentinel:

1. Checks whether the current time is within the Shanghai A-share continuous sessions (09:30–11:30 and 13:00–15:00, Asia/Shanghai) and is an SSE trading day.
2. Fetches only the configured ETF quotes from Eastmoney first, then fills missing or invalid rows from Tencent, an optional local snapshot and finally AKShare. Valid quotes and inferred halts are retained. Each new round starts with Eastmoney.
3. Converts the upstream `基金折价率` field into this project's IOPV premium convention: positive means premium and negative means discount.
4. Sends a low-premium card when `premium_rate <= threshold` for an ETF.
5. Persists alert timestamps locally, so the same ETF will not be repeated during its cooldown period.
6. Sends a compact group summary at a separate configured interval.
7. Records retries and failures; after repeated source failures it sends a health alert if a health Webhook is configured.

Outside A-share trading sessions, the monitor stays alive but does not fetch quotes or send premium alerts. Calendar health notices may still be sent.

## Notifications

| Type | When it is sent | Destination |
|---|---|---|
| Low-premium alert | An ETF's IOPV premium is less than or equal to its threshold and it is outside cooldown | Main Feishu Webhook |
| Premium summary | Every `summary_interval_seconds` during a valid trading session; use `0` to disable | Main Feishu Webhook |
| Health alert | The quote source fails for `failure_alert_after_rounds` consecutive rounds, or sending fails | `MARKET_SENTINEL_HEALTH_WEBHOOK`, otherwise main Webhook |

A group with one valid ETF displays one premium rate; a group with multiple ETFs displays a minimum-to-maximum range. The summary does not include prices, IOPV values, or individual ETF codes.

## Requirements

- Python 3.11 or later.
- A Feishu/Lark incoming Webhook bot.
- Network access to Eastmoney, Tencent and AKShare upstream data and Feishu/Lark.
- macOS is optional; only the included `launchd` template is macOS-specific.

## Quick start

```bash
git clone https://github.com/aiiirs/market-sentinel.git
cd market-sentinel
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.toml config.toml
cp .env.example .env
```

Then complete the two local files described below. Both are ignored by Git and must remain local.

Run one polling round without starting the long-running process:

```bash
./run_market_sentinel.sh --once
```

Run continuously:

```bash
./run_market_sentinel.sh
```

Stop it with `Ctrl+C` when running in the foreground.

## First-time configuration

### 1. Create a Feishu/Lark incoming Webhook bot

Create an incoming Webhook bot in the target Feishu/Lark chat. Copy its URL, but do not put it in source code, `config.toml`, screenshots, issues, or commits.

### 2. Set Webhook URLs in `.env`

Edit `.env` locally:

```bash
MARKET_SENTINEL_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/replace-with-your-main-webhook
MARKET_SENTINEL_HEALTH_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/replace-with-your-health-webhook
```

`MARKET_SENTINEL_FEISHU_WEBHOOK` is required. `MARKET_SENTINEL_HEALTH_WEBHOOK` is optional but recommended: use a different bot/chat so a failure of the main notification Webhook can still be reported.

Protect this file:

```bash
chmod 600 .env config.toml
```

### 3. Define ETFs and thresholds in `config.toml`

The sample ETF is only a placeholder. Replace it with ETFs and thresholds appropriate for your own use.

```toml
[monitor]
summary_groups = ["US index ETFs", "Japan ETFs"]

[etfs."513500"]
name = "Example ETF"
threshold = 1.0
# Send an alert when its IOPV premium is <= 1.00%.
group = "US index ETFs"

[etfs."513800"]
name = "Another example ETF"
threshold = -2.0
# A negative threshold means alert only at a discount of 2% or more.
group = "Japan ETFs"
```

`threshold` is a percentage, not a decimal fraction: use `1.0` for 1%, `0.5` for 0.5%, and `-2.0` for -2%.

## Complete configuration reference

### `[monitor]`

| Key | Default | Meaning |
|---|---:|---|
| `poll_seconds` | `300` | Seconds between quote polling rounds during trading sessions. |
| `cooldown_seconds` | `1800` | Minimum seconds between low-premium alerts for the same ETF. |
| `summary_interval_seconds` | `1800` | Seconds between periodic summaries. Set `0` to disable summaries. |
| `summary_groups` | `[...]` | Group names, in display order, included in summary cards. ETFs in other groups can still alert but are omitted from summaries. |
| `health_cooldown_seconds` | `3600` | Minimum seconds between identical health alerts. |
| `failure_alert_after_rounds` | `3` | Consecutive failed or incomplete rounds before a health alert is attempted. |
| `random_delay_min_seconds` | `1` | Minimum random delay before a quote request. |
| `random_delay_max_seconds` | `5` | Maximum random delay before a quote request. |
| `max_retries` | `3` | Maximum attempts for a failed quote or Webhook request. |
| `retry_delay_seconds` | `2` | Base delay between retries. |
| `request_timeout_seconds` | `15` | Timeout per HTTP request. |
| `state_file` | `data/state.json` | Local JSON state for alert cooldowns and summary timestamps. Do not commit it. |
| `log_file` | `logs/market_sentinel.log` | Local log file path. Do not commit logs. |

### `[calendar]`

| Key | Default | Meaning |
|---|---|---|
| `exchange` | `XSHG` | Exchange calendar used to decide whether a day is an A-share trading day. |

### `[feishu]`

| Key | Meaning |
|---|---|
| `webhook_env` | Name of the required environment variable that holds the main Webhook URL. |
| `health_webhook_env` | Name of the optional environment variable that holds the health-alert Webhook URL. Leave it empty to use the main Webhook for health alerts. |

### `[etfs."<six-digit-code>"]`

Create one table for each ETF you want to monitor.

| Key | Meaning |
|---|---|
| `name` | Display name used in notification cards. |
| `threshold` | Alert condition in percent. An alert is sent when `premium_rate <= threshold`. |
| `group` | Logical group name. Add it to `summary_groups` to include it in periodic summaries. |

## Quote safeguards and optional spread signals

- The monitor checks the [SSE annual closure table](https://www.sse.com.cn/disclosure/dealinstruc/closed/) weekly, daily within 45 days of expiry, and every six hours in the final week. It warns daily in the final 30 days. Verified tables are cached under `sse_calendar` in `state_file` and extend the installed XSHG calendar. If coverage lapses, ETF polling pauses and the monitor retries hourly until a valid calendar is available. Annual schedules may not include emergency closures.
- Quotes older than 10 minutes, more than 60 seconds ahead or outside the current session are excluded. Zero volume with no opening price is displayed as `停牌中` (inferred inactivity, not an official halt). Other missing data is unknown. Only valid quotes contribute to group ranges.
- `[monitor].direct_quotes = true` bypasses environment proxies for Eastmoney and Tencent quotes. AKShare uses the same upstream. Optionally set `MARKET_IOPV_SNAPSHOT=data/independent.json` in the environment for a trusted independent source. Supply a JSON object keyed by six-digit code, each value containing numeric `timestamp` (Unix seconds), `price`, `iopv`, `open`, and `volume` from one snapshot. It only fills missing or invalid rows; never substitute previous NAV.
- Set `[spread_alerts].enabled = true` and configure ETF groups matching each enabled `[[spread_alerts.rules]]` entry. Send `message` only when the lowest `target` premium minus the highest `reference` premium is strictly below `threshold` in percentage points. Both example pairs use 5 points. Exclude halted or unavailable quotes; skip only the affected rule if either side is empty. Periodic summaries show enabled spreads and thresholds even without an alert. While below threshold, repeat after `cooldown_seconds` (1800) or immediately if the spread drops by at least `repeat_gap` (default 0.5 points) from the last successful alert. State survives restarts. No trades are placed. Legacy configurations without rules keep only the Nasdaq return alert.

## US market-temperature daily report

The independent us_market_temperature.py task turns Nasdaq-100, S&P 500, Dow Jones Industrial Average (^DJI), VIX, VXN into one Feishu Markdown card. It is separate from ETF-premium monitoring and has its own configuration and restart-safe send state.

Copy temperature.example.toml to temperature.toml and set the daily-report Webhook in .env:

    US_MARKET_TEMPERATURE_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/replace-with-your-webhook

Set `[schedule].send_enabled = true` in `temperature.toml` for live delivery (disabled in the example). At 09:00 Singapore time the script checks all five series against the same two US closes. The full-day closure table covers 2026–2028; renew it before expiry. Failed deliveries retry 5, 15, 30 and 60 minutes after the first attempt. Only a successful Webhook business response records a close in `data/us_market_temperature_state.json`. Preview does not write state or send. Set `YAHOO_DIRECT=1` to bypass environment proxies.

    ./run_us_market_temperature.sh --preview
    ./run_us_market_temperature.sh

The report shows three index closes and distances from record closes, then VIX and VXN with the prior S&P trough as reference. A 10% S&P 500 closing drawdown opens a window backdated to the peak. Full recovery closes it. Active windows show both S&P and Nasdaq drawdowns and rebounds. The last completed window compares each index’s maximum drawdown, distance from its corresponding peak and recovery in trading days, including later recovery. Legacy [cycle] settings are ignored.

The first public version intentionally does not show PE. Free public PE data has inconsistent methodology, timing and availability, so it would give a misleading impression of precision.

## macOS auto-start

The repository includes `launchd/com.marketsentinel.monitor.plist.example`.

1. Replace every `__PROJECT_DIR__` in the file with the absolute path to your clone.
2. Save it as `~/Library/LaunchAgents/com.marketsentinel.monitor.plist`.
3. Load it:

```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.marketsentinel.monitor.plist
launchctl kickstart -k "gui/$(id -u)/com.marketsentinel.monitor"
```

View the service:

```bash
launchctl print "gui/$(id -u)/com.marketsentinel.monitor"
```

Stop and remove it:

```bash
launchctl bootout "gui/$(id -u)/com.marketsentinel.monitor"
```

## Logs and troubleshooting

| Symptom | Check |
|---|---|
| No notification | Confirm it is an A-share trading day and within 09:30–11:30 or 13:00–15:00 Beijing time; check the threshold and cooldown. |
| Configuration error | Confirm `.env` exists, required Webhook variables are non-empty, and `config.toml` is valid TOML. |
| Quote request failure | Check network access and the log file; upstream AKShare/Eastmoney data can time out or change. |
| Webhook failure | Confirm the bot has not been deleted and the URL is valid. Rotate the bot immediately if its URL was exposed. |
| Duplicate alerts | Do not delete `state_file`; it records cooldown and summary state across restarts. |

## Development

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Security

Webhook URLs are secrets. Read [SECURITY.md](SECURITY.md) before reporting security issues or publishing configuration files.

## Data source

The monitor queries only its configured ETF codes through Eastmoney’s public quote endpoint, with [AKShare](https://github.com/akfamily/akshare) retained as a fallback. Tencent’s unofficial qt.gtimg.cn ETF layout is checked against the premium computed from price and IOPV (0.03 percentage-point tolerance). All feeds rely on public market data; verify upstream terms and data suitability for your own use.

## License

MIT. See [LICENSE](LICENSE).
