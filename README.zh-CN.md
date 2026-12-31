# MarketSentinel

[English](README.md) | [简体中文](README.zh-CN.md)

MarketSentinel 用于在 A 股交易时段监控指定场内 ETF 的 IOPV 溢价率。程序优先通过东方财富的定向行情接口获取已配置 ETF 的行情；行情缺失时优先由腾讯补齐，最后回退至 AKShare。当溢价满足你设定的阈值时，向飞书（Lark）自定义机器人 Webhook 发送提醒。

> **免责声明**
> 本项目仅用于信息监控和技术实验，不构成投资建议。公开行情数据可能延迟、缺失、不可用或错误。请勿将本项目用于自动交易。

## 脚本会做什么

每一轮监控会按以下流程执行：

1. 判断当前是否处于上交所 A 股连续交易时段（北京时间 09:30–11:30、13:00–15:00）且为交易日。
2. 优先从东方财富定向读取已配置 ETF 的行情，缺失或无效的行依次由腾讯、可选本地快照、AKShare 补齐。保留有效报价和停牌状态，每轮重新优先查询东方财富。
3. 将上游字段“基金折价率”转换为本项目使用的 IOPV 溢价率：正数表示溢价，负数表示折价。
4. 当某只 ETF 满足 `溢价率 <= 阈值` 时，发送低溢价提醒。
5. 将已提醒时间持久化到本地，避免同一 ETF 在冷却期内重复提醒。
6. 按单独设置的时间间隔发送分组溢价汇总。
7. 记录重试与失败；行情源连续失败达到设定次数后，尝试发送健康告警。

非 A 股交易时段，程序会保持运行，但不会请求行情或发送溢价提醒，仍可能发送日历健康提示。

## 消息类型

| 类型 | 触发时机 | 发送位置 |
|---|---|---|
| 低溢价提醒 | ETF 的 IOPV 溢价率小于或等于阈值，且不在冷却期内 | 主飞书 Webhook |
| 溢价汇总 | 每隔 `summary_interval_seconds` 秒，在有效交易时段发送；设为 `0` 可关闭 | 主飞书 Webhook |
| 健康告警 | 行情源连续失败达到 `failure_alert_after_rounds` 次，或消息发送失败 | 健康告警 Webhook；未设置时用主 Webhook |

一个分组只有一只有效 ETF 时，汇总显示单一溢价率；有多只 ETF 时，显示最低至最高溢价范围。汇总不展示价格、IOPV 或单只 ETF 代码。

## 运行环境

- Python 3.11 或更高版本。
- 一个飞书/Lark 自定义机器人 Webhook。
- 可访问东方财富、腾讯及 AKShare 上游行情和飞书/Lark 的网络。
- macOS 不是必需；仅自启动模板使用 macOS `launchd`。

## 快速开始

```bash
git clone https://github.com/aiiirs/market-sentinel.git
cd market-sentinel
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.toml config.toml
cp .env.example .env
```

然后按下文修改两个本地文件。这两个文件已被 Git 忽略，必须只保存在本机。

只执行一轮监控（不进入常驻模式）：

```bash
./run_market_sentinel.sh --once
```

持续运行：

```bash
./run_market_sentinel.sh
```

前台运行时使用 `Ctrl+C` 停止。

## 首次配置：必须修改什么

### 1. 创建飞书/Lark 自定义机器人 Webhook

在目标群聊中创建“自定义机器人（Incoming Webhook）”，复制其 Webhook 地址。不要把该地址写入源码、`config.toml`、截图、Issue 或 Git 提交。

### 2. 在 `.env` 中填入 Webhook

只在本机编辑 `.env`：

```bash
MARKET_SENTINEL_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/替换为主通知地址
MARKET_SENTINEL_HEALTH_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/替换为健康告警地址
```

`MARKET_SENTINEL_FEISHU_WEBHOOK` 必填。`MARKET_SENTINEL_HEALTH_WEBHOOK` 可选但推荐使用不同的机器人或群聊：主 Webhook 本身失效时，不能可靠地报告自己的故障。

建议限制文件权限：

```bash
chmod 600 .env config.toml
```

### 3. 在 `config.toml` 中定义 ETF 与阈值

示例 ETF 只是占位内容。请改成你需要监控的 ETF 和阈值。

```toml
[monitor]
summary_groups = ["美股指数 ETF", "日本 ETF"]

[etfs."513500"]
name = "示例 ETF"
threshold = 1.0
# 当 IOPV 溢价率 <= 1.00% 时提醒。
group = "美股指数 ETF"

[etfs."513800"]
name = "另一只示例 ETF"
threshold = -2.0
# 负数阈值表示仅在折价达到 2% 或更多时提醒。
group = "日本 ETF"
```

`threshold` 使用百分比，不是小数比例：`1.0` 表示 1%，`0.5` 表示 0.5%，`-2.0` 表示 -2%。

## 完整配置说明

### `[monitor]`

| 字段 | 默认值 | 作用 |
|---|---:|---|
| `poll_seconds` | `300` | 有效交易时段内，两轮行情查询之间的秒数。 |
| `cooldown_seconds` | `1800` | 同一只 ETF 两次低溢价提醒之间的最短秒数。 |
| `summary_interval_seconds` | `1800` | 定时汇总的发送间隔（秒）；设为 `0` 可关闭汇总。 |
| `summary_groups` | `[...]` | 汇总卡片中展示的分组名称及顺序。其他分组仍可触发告警，但不会显示在定时汇总中。 |
| `health_cooldown_seconds` | `3600` | 同类健康告警的最短发送间隔（秒）。 |
| `failure_alert_after_rounds` | `3` | 行情请求失败或数据不全连续达到该次数后，尝试发送健康告警。 |
| `random_delay_min_seconds` | `1` | 行情请求前随机等待的最小秒数。 |
| `random_delay_max_seconds` | `5` | 行情请求前随机等待的最大秒数。 |
| `max_retries` | `3` | 行情请求或 Webhook 请求失败时的最大尝试次数。 |
| `retry_delay_seconds` | `2` | 重试之间的基础等待秒数。 |
| `request_timeout_seconds` | `15` | 单次 HTTP 请求超时时间（秒）。 |
| `state_file` | `data/state.json` | 保存提醒冷却和汇总发送时间的本地 JSON 文件；不要提交或删除。 |
| `log_file` | `logs/market_sentinel.log` | 本地日志文件路径；不要提交日志。 |

### `[calendar]`

| 字段 | 默认值 | 作用 |
|---|---|---|
| `exchange` | `XSHG` | 用于判断 A 股交易日的交易所日历。 |

### `[feishu]`

| 字段 | 作用 |
|---|---|
| `webhook_env` | 保存主通知 Webhook 地址的必填环境变量名称。 |
| `health_webhook_env` | 保存健康告警 Webhook 地址的可选环境变量名称。留空时健康告警改用主 Webhook。 |

### `[etfs."<六位代码>"]`

每只需要监控的 ETF 建立一个配置块。

| 字段 | 作用 |
|---|---|
| `name` | 通知卡片中显示的名称。 |
| `threshold` | 百分比阈值。只有 `溢价率 <= threshold` 才会提醒。 |
| `group` | 逻辑分组名称。加入 `summary_groups` 后才会出现在定时汇总中。 |

## 行情保护与可选跨组提醒

- 每周核对[上交所年度休市表](https://www.sse.com.cn/disclosure/dealinstruc/closed/)，距到期 45 天内改为每天，最后 7 天每 6 小时一次，最后 30 天每日预警。校验通过的表保存在 `state_file` 的 `sse_calendar` 字段，用于补充内置沪市日历。超出覆盖范围且无有效年度表时暂停 ETF 轮询，每小时重试，取得有效日历后自动恢复。年度表可能不包含临时休市。
- 超过 10 分钟、超前超过 60 秒或跨交易时段的行情不参与计算。成交量为零且无开盘价时简写为“停牌中”，不代表交易所已确认停牌。其余缺失显示未知，分组范围只计算有效报价。
- `[monitor].direct_quotes = true` 默认让东方财富和腾讯行情直连，AKShare 回退仍依赖同一上游。可选环境变量 `MARKET_IOPV_SNAPSHOT=data/independent.json` 指定可信独立源提供的本地 JSON，以六位代码为键，每行同时包含数值型 `timestamp`（Unix 秒）、`price`、`iopv`、`open`、`volume`。只补缺，不用昨净值代替实时 IOPV。
- 在 `[spread_alerts]` 打开 `enabled`，每个 `[[spread_alerts.rules]]` 可单独启停。`target` 与 `reference` 必须对应已有 ETF 分组。仅当目标组最低溢价减参考组最高溢价严格小于 `threshold`（百分点）时发送 `message`。示例为纳斯达克－美国50、标普500－道琼斯，各 5 个百分点。停牌和未知报价不参与，任一侧无有效报价只跳过该规则。各规则独立计时，当日差值比上次成功提醒缩小至少 `repeat_gap`（默认 0.5 个百分点）时立即提醒；否则满 `cooldown_seconds`（默认 1800 秒）且仍低于阈值时再次提醒。每次成功发送后更新差值和计时起点。重启保留记录，不自动交易。旧配置未列出规则时仅保留纳指回转提醒，不再发送转入美国50提醒。定时汇总始终列出已启用规则的差值和阈值，无法计算时标注停牌中或未知。

## 美股温度日报

独立脚本 us_market_temperature.py 将纳斯达克100、标普500、道琼斯工业平均指数（^DJI）、VIX、VXN整理为一张飞书 Markdown 卡片。它与 ETF 溢价监控相互独立，拥有独立配置和跨重启去重状态。

将 temperature.example.toml 复制为 temperature.toml，并在 .env 中填写日报 Webhook：

    US_MARKET_TEMPERATURE_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/替换为你的地址

示例默认关闭推送。正式启用时在 `temperature.toml` 设置 `[schedule].send_enabled = true`。新加坡时间 09:00 检查五组行情最近两个收盘日是否一致。整日休市表覆盖 2026–2028 年，到期前需更新。首次失败后第 5、15、30、60 分钟重试，飞书业务码成功才在 `data/us_market_temperature_state.json` 记录收盘日。预览不发送、不改状态。可设置 `YAHOO_DIRECT=1` 直连。

    ./run_us_market_temperature.sh --preview
    ./run_us_market_temperature.sh

标普500收盘价较前高回撤达到 10% 时确认调整，从该前高日算起，完全收复前高才结束。旧版 [cycle] 配置不再生效。三大指数显示收盘、日涨跌幅和距历史高点的幅度；VIX、VXN 仅对照上轮标普低点。调整期间额外展示标普与纳指各自的当前回撤、最大回撤和相对区间最低收盘价的反弹。上轮调整按同一时间窗口分别计算两者的最大峰谷回撤、距对应前高的幅度及从谷底恢复至该前高的交易日数，恢复可跨越窗口结束日。

第一版刻意不展示 PE。免费公开 PE 数据的口径、时效和可用性不一致，展示数值会产生不必要的精确性误导。

## macOS 自动启动

仓库提供 `launchd/com.marketsentinel.monitor.plist.example`。

1. 将文件内所有 `__PROJECT_DIR__` 替换为本地项目的绝对路径。
2. 保存为 `~/Library/LaunchAgents/com.marketsentinel.monitor.plist`。
3. 加载并立即启动：

```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.marketsentinel.monitor.plist
launchctl kickstart -k "gui/$(id -u)/com.marketsentinel.monitor"
```

查看状态：

```bash
launchctl print "gui/$(id -u)/com.marketsentinel.monitor"
```

停止并卸载：

```bash
launchctl bootout "gui/$(id -u)/com.marketsentinel.monitor"
```

## 日志与常见问题

| 现象 | 检查方式 |
|---|---|
| 没有提醒 | 确认当前是 A 股交易日且处于北京时间 09:30–11:30 或 13:00–15:00；检查阈值和冷却期。 |
| 配置报错 | 确认 `.env` 存在、必填 Webhook 变量不为空、`config.toml` 是合法 TOML。 |
| 行情请求失败 | 检查网络和日志；腾讯、AKShare/东方财富上游接口可能超时或发生变更。 |
| Webhook 发送失败 | 确认机器人未被删除且地址仍有效；如 URL 泄露，立即轮换机器人。 |
| 重复提醒 | 不要删除 `state_file`，它保存跨重启的冷却与汇总状态。 |

## 开发与测试

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## 安全

Webhook 地址属于敏感信息。发布配置或报告安全问题前，请阅读 [SECURITY.md](SECURITY.md)。

## 数据来源

本项目优先通过东方财富公开行情接口读取已配置的 ETF 代码；[AKShare](https://github.com/akfamily/akshare) 作为兼容回退。腾讯 qt.gtimg.cn 接口并非正式服务，价格与 IOPV 算出的溢价和接口值偏差超过 0.03 个百分点时拒绝该行。各通道均依赖公开上游数据，请自行确认使用条款和适用性。

## 许可证

MIT，见 [LICENSE](LICENSE)。
