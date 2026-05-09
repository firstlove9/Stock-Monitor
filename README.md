# Stock Monitor - 股票价格监控与预警系统

实时监控股票价格变动，支持价格突破/跌破阈值时通过飞书/钉钉推送告警，内置 AI 走势预测功能。

## 功能特性

- **多市场支持**：美股、港股、A股、加密货币、大宗商品
- **多数据源**：yfinance、东方财富、新浪财经、腾讯财经、Yahoo Finance、Finnhub 等，可自定义优先级
- **实时告警**：价格突破/跌破设定阈值时，自动推送通知到飞书/钉钉
- **AI 预测**：通过豆包 AI 分析股票走势、新闻、支撑阻力位等
- **每日简报**：早8点/晚8点自动发送市场简报
- **Web 控制台**：手机/电脑浏览器直接管理，无需安装客户端
- **多用户**：每个用户独立配置、独立监控（多用户版）
- **代理支持**：支持配置 HTTP 代理，方便访问海外数据源

## 版本说明

| 文件 | 说明 |
|------|------|
| `stock_monitor.py` | 单用户版，适合个人使用 |
| `stock_monitor_multi.py` | 多用户版，支持注册/登录，适合多人共用 |

## 快速开始

### 环境要求

- Python 3.8+
- 依赖库：`requests`（必需），`yfinance`（推荐）

### 安装

```bash
# 克隆仓库
git clone https://github.com/你的用户名/stock-monitor.git
cd stock-monitor

# 安装依赖
pip3 install requests yfinance

# 可选：安装 selenium（AI 预测功能需要）
pip3 install selenium
```

### 单用户版启动

```bash
python3 stock_monitor.py
```

首次运行会自动生成 `config.json`，用浏览器打开控制台地址即可使用。

### 多用户版启动

```bash
python3 stock_monitor_multi.py
```

默认端口 8088，首次使用需要注册账户（admin/admin123 为默认管理员）。

## 使用说明

### 添加股票

1. 打开 Web 控制台
2. 输入股票代码（如 `AAPL.US`、`0700.HK`、`600519.SS`）点击添加
3. 或通过名称搜索添加（支持中文搜索）

### 设置价格区间

每只股票可设置价格上限和下限，价格突破时自动推送告警。

### 数据源配置

在控制台的"数据源设置"中，可以为每个市场选择数据源优先级。推荐配置：

- **美股**：yfinance（需代理）> 东方财富 > Finnhub
- **港股**：yfinance（需代理）> 腾讯财经 > 东方财富
- **A股**：新浪财经 > yfinance

### 消息推送

支持飞书和钉钉推送，需要在控制台中配置：

- **飞书**：填写 App ID 和 App Secret
- **钉钉**：填写 Webhook 地址和加签密钥

### 代理设置

如果需要访问海外数据源（yfinance、Yahoo Finance），可在控制台配置 HTTP 代理。

## 股票代码格式

| 市场 | 格式 | 示例 |
|------|------|------|
| 美股 | `代码.US` | `AAPL.US`、`TSLA.US` |
| 港股 | `代码.HK` | `0700.HK`、`1810.HK` |
| A股（沪） | `代码.SS` | `600519.SS` |
| A股（深） | `代码.SZ` | `000858.SZ` |
| 加密货币 | `代码.CRYPTO` | `BTC.CRYPTO` |
| 大宗商品 | `代码.COMMODITY` | `GOLD.COMMODITY` |

## 配置文件

首次运行自动生成，包含监控间隔、数据源、推送渠道等配置。

> **注意**：`config.json` 和 `users/` 目录包含敏感信息（密码、API Key），已在 `.gitignore` 中排除，不会提交到 GitHub。

## 技术栈

- **后端**：Python + `http.server`（零依赖 Web 框架）
- **前端**：原生 HTML/CSS/JavaScript（无框架依赖）
- **数据源**：东方财富、新浪财经、腾讯财经、Yahoo Finance、Finnhub、yfinance、Binance、OKX、Gate.io 等
- **AI 预测**：Selenium + 豆包 AI（可选）

## License

MIT
