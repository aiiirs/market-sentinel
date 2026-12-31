# Changelog

## Unreleased

### Changed

- Include spreads and thresholds in periodic summaries. Repeat below-threshold alerts after cooldown or immediately on a further decline (default 0.5 percentage points).

- Replace bidirectional alerts with independent strict below-threshold spread rules. Legacy configurations retain only the Nasdaq return alert.

- Use S&P 500 corrections for both indices, show active and completed windows separately and remove CNN requests.

- Add the Dow Jones Industrial Average to the daily report, with a configurable 8% drawdown threshold and index labels for sentiment references.

- Add Tencent ETF fallback with per-symbol validation and automatic return to Eastmoney on recovery.

- Refresh and validate the SSE annual holiday table periodically, cache it across restarts and resume automatically after a calendar coverage gap.

- Guard the SSE calendar boundary, reject stale quotes, classify inactive ETFs and monitor incomplete rounds.
- Add opt-in Nasdaq-100 / US 50 spread signals, direct quote routing and optional independent IOPV snapshots.
- Check webhook business responses, retry the US close digest, align trading dates and keep preview read-only.
- Preserve standalone Webhook variables, launchers and separate state files.

- Prefer Eastmoney targeted quote requests for configured ETFs, with AKShare retained as a compatibility fallback when the primary request fails.
- Updated English and Simplified Chinese documentation to describe the resilient quote-source flow.

### Added

- Added a standalone US market-temperature daily report for Nasdaq-100, S&P 500, VIX, VXN and best-effort CNN Fear & Greed context, with restart-safe daily deduplication and Feishu/Lark delivery.
- Added separate daily-report configuration, runner, environment-variable template and macOS launchd template.

- Expanded English and Simplified Chinese README files with monitoring behavior, complete configuration reference, setup steps, auto-start guidance, and troubleshooting.

- Added a Simplified Chinese README (`README.zh-CN.md`) and language-switch links between the English and Chinese documentation.

- Initial public-release preparation extracted from the private FeishuSync workspace.
- Generic configuration example, secret-handling guidance, security policy, MIT license, and macOS launchd template.
