#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stock Monitor - 多股票监控框架 v4
====================================
功能：
  - 支持多股票同时监控（美股/港股/A股）
  - 内置网页控制台，手机浏览器可查看状态、动态调整价格区间
  - 飞书推送（会出声）+ 终端输出
  - 多数据源自动切换（Finnhub → Yahoo → yfinance）
  - 可扩展架构，预留策略引擎接口

使用方法：
  1. pip install requests plyer
  2. 编辑 config.json 配置监控股票
  3. python stock_monitor.py
  4. 手机浏览器打开 http://<IP>:8088 管理控制台
  5. 按 Ctrl+C 停止

后续扩展：
  - 添加港股/A股：在 config.json 中添加，market 字段设为 "HK" 或 "CN"
  - 大模型策略：在 strategy.py 中实现 StrategyBase 子类
"""

import time
import sys
import json
import os
import random
import threading
from datetime import datetime, timezone, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import socket
import warnings
warnings.filterwarnings("ignore", message="Unverified HTTPS request")

try:
    import requests as http_requests
except ImportError:
    print("❌ 缺少 requests，请运行：pip install requests")
    sys.exit(1)

# ======================== 路径配置 ========================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
# =========================================================

# 随机 User-Agent
_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
]


def _random_headers():
    return {
        "User-Agent": random.choice(_USER_AGENTS),
        "Accept": "application/json,text/html,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }


# ==================== 默认配置 ====================
DEFAULT_CONFIG = {
    "interval_minutes": 15,
    "finnhub_api_key": "d7cgid1r01qv03es9i8gd7cgid1r01qv03es9i90",
    "feishu_app_id": "",
    "feishu_app_secret": "",
    "web_port": 8088,
    # 代理设置（让 Python 走翻墙代理，留空则不走代理）
    # 常见格式: "http://127.0.0.1:7890" 或 "socks5://127.0.0.1:7891"
    "proxy": "",
    # 数据源优先级（美股），可选: finnhub, yahoo, yfinance
    "us_data_sources": ["finnhub", "yahoo", "yfinance"],
    # 强制监控：点击"开始"后从当前时间起监控指定小时数
    # 格式: "2026-04-13T21:00:00" (开始时间) 或 "" (未启用)
    "force_monitor_until": "",
    "stocks": [
        {
            "symbol": "HUT",
            "name": "Hut 8 Mining",
            "market": "US",
            "price_upper": 66.0,
            "price_lower": 60.0,
            "enabled": True
        }
    ]
}


def load_config():
    """加载配置文件，不存在则创建默认配置"""
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
        print("  📝 已生成默认配置文件 config.json")
        return DEFAULT_CONFIG.copy()
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(config):
    """保存配置到文件"""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def setup_proxy(config):
    """根据配置设置全局代理（让 requests 和 yfinance 走代理）"""
    proxy = config.get("proxy", "")
    if proxy:
        os.environ["HTTP_PROXY"] = proxy
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["http_proxy"] = proxy
        os.environ["https_proxy"] = proxy
        print(f"  🌐 代理已设置: {proxy}")
    else:
        # 清除可能存在的代理环境变量
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ.pop(k, None)


# ==================== 开盘时间判断 ====================

# 时区定义
_TZ_US_EASTERN = timezone(timedelta(hours=-4))   # EDT (东四区，夏令时)
_TZ_HK = timezone(timedelta(hours=8))              # HKT (东八区)
_TZ_CN = timezone(timedelta(hours=8))              # CST (东八区，与港股同)

# ==================== 2026 年休市日历 ====================
# 数据来源：NYSE/NASDAQ 官方、沪深北交易所公告、港交所公告
# 每年年初需更新此日历

_US_HOLIDAYS_2026 = {
    # 美股 2026 全天休市日
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
    "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-11-26", "2026-12-25",
}
_US_EARLY_CLOSE_2026 = {
    # 美股 2026 提前收盘日（13:00 ET 收盘）
    "2026-07-02", "2026-11-27", "2026-12-24",
}

_CN_HOLIDAYS_2026 = {
    # A股 2026 休市日（含周末连休）
    # 元旦 1/1-1/3
    "2026-01-01", "2026-01-02", "2026-01-03",
    # 春节 2/15-2/23
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20",
    "2026-02-21", "2026-02-22", "2026-02-23",
    # 清明节 4/4-4/6
    "2026-04-04", "2026-04-05", "2026-04-06",
    # 劳动节 5/1-5/5
    "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    # 端午节 6/19-6/21
    "2026-06-19", "2026-06-20", "2026-06-21",
    # 中秋节 9/25-9/27
    "2026-09-25", "2026-09-26", "2026-09-27",
    # 国庆节 10/1-10/7
    "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04", "2026-10-05",
    "2026-10-06", "2026-10-07",
}

_HK_HOLIDAYS_2026 = {
    # 港股 2026 休市日（含周末连休）
    # 元旦 1/1
    "2026-01-01",
    # 农历新年 2/17-2/19（港股通 2/15-2/23 不服务，但港股本身休 2/17-2/19）
    "2026-02-17", "2026-02-18", "2026-02-19",
    # 耶稣受难节+复活节 4/3-4/7
    "2026-04-03", "2026-04-04", "2026-04-06", "2026-04-07",
    # 清明节 4/5（已在复活节假期中）
    # 劳动节 5/1
    "2026-05-01",
    # 佛诞日 5/25
    "2026-05-25",
    # 端午节 6/19
    "2026-06-19",
    # 香港特区成立纪念日 7/1
    "2026-07-01",
    # 中秋节翌日 9/26（港股通 9/25-9/27 不服务）
    "2026-09-26",
    # 国庆节 10/1
    "2026-10-01",
    # 重阳节 10/19
    "2026-10-19",
    # 圣诞节 12/25
    "2026-12-25",
    # 圣诞节后第一个工作日 12/26
    "2026-12-26",
}


def _is_market_open(market, force_monitor_until=""):
    """判断当前是否为指定市场的开盘时段（含周末/节假日检查）

    如果设置了 force_monitor_until（如 "2026-04-13T21:00:00"），且当前时间未超过该时间，则强制监控
    否则按标准开盘时间判断
    """
    now_utc = datetime.now(timezone.utc)

    # 强制监控：检查当前时间是否在截止时间之前
    if force_monitor_until:
        try:
            # 解析截止时间（本地时间）
            end_time = datetime.fromisoformat(force_monitor_until)
            if datetime.now() < end_time:
                return True
            else:
                # 已过期，自动清除
                return False
        except Exception:
            pass

    if market == "US":
        # 美股：使用 ET 时区
        et_offset = timedelta(hours=-4)
        now_et = now_utc.astimezone(timezone(et_offset))
        # 节假日休市
        date_str = now_et.strftime("%Y-%m-%d")
        if date_str in _US_HOLIDAYS_2026:
            return False
        h = now_et.hour
        m = now_et.minute
        t = h * 60 + m
        weekday = now_et.weekday()

        # 美股交易时段（2026年延长交易时间）：
        # 1. 常规+盘前+盘后：周一~周五 4:00(240) ~ 20:00(1200)
        # 2. 夜盘（券商延长交易）：周日~周四 20:00(1200) ~ 次日 4:00(240)
        #    即：周日晚上20:00 ~ 周五凌晨4:00 连续交易
        # 提前收盘日 13:00(780) 收盘

        if date_str in _US_EARLY_CLOSE_2026:
            # 提前收盘日只有常规时段
            return 240 <= t <= 780

        # 常规+盘前+盘后：4:00~20:00（周一~周五）
        if 240 <= t <= 1200:
            return weekday <= 4  # 周一~周五

        # 夜盘：20:00~24:00 或 0:00~4:00
        # 周日~周四晚上有夜盘（周五晚上没有，因为周六休市）
        if t > 1200:
            # 20:00~24:00，当天是周日~周四则有夜盘
            return weekday <= 3  # 0=周一, 3=周四
        elif t < 240:
            # 0:00~4:00，前一天的晚上是周日~周四则有夜盘
            # 即：当前是周一~周五凌晨
            return weekday >= 0 and weekday <= 4

        return False

    elif market == "HK":
        now_hk = now_utc.astimezone(_TZ_HK)
        # 周末休市
        if now_hk.weekday() >= 5:
            return False
        # 节假日休市
        date_str = now_hk.strftime("%Y-%m-%d")
        if date_str in _HK_HOLIDAYS_2026:
            return False
        h = now_hk.hour
        m = now_hk.minute
        t = h * 60 + m
        # 9:00(540) ~ 16:10(970)
        return 540 <= t <= 970

    elif market == "CN":
        now_cn = now_utc.astimezone(_TZ_CN)
        # 周末休市
        if now_cn.weekday() >= 5:
            return False
        # 节假日休市
        date_str = now_cn.strftime("%Y-%m-%d")
        if date_str in _CN_HOLIDAYS_2026:
            return False
        h = now_cn.hour
        m = now_cn.minute
        t = h * 60 + m
        # 9:15(555) ~ 15:00(900)
        return 555 <= t <= 900

    elif market == "CRYPTO":
        # 加密货币 24/7 交易，始终开盘
        return True

    elif market == "COMMODITY":
        # 大宗商品（黄金/原油等）几乎 24 小时交易
        # 美国商品期货：周日 18:00 ET ~ 周五 17:00 ET，中间有短暂休市
        et_offset = timedelta(hours=-4)
        now_et = now_utc.astimezone(timezone(et_offset))
        if now_et.weekday() >= 5:
            # 周六全天休市，周日 18:00 后开盘
            if now_et.weekday() == 6 and now_et.hour >= 18:
                return True
            return False
        t = now_et.hour * 60 + now_et.minute
        # 周一到周五：00:00~17:00 ET 开盘（17:00-18:00 休市）
        return t <= 1020  # 17:00 = 1020 分钟

    # 未知市场默认监控
    return True


# ==================== 数据源层 ====================

def fetch_finnhub(symbol, api_key):
    """Finnhub API（免费60次/分钟），同时获取公司名称"""
    if not api_key:
        return None, "未配置 API Key"
    url = f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={api_key}"
    try:
        resp = http_requests.get(url, headers=_random_headers(), timeout=10)
        if resp.status_code == 429:
            return None, "频率限制"
        resp.raise_for_status()
        data = resp.json()
        price = data.get("c")
        if price and price > 0:
            # 检查数据时间戳，判断是否为实时数据
            ts = data.get("t", 0)
            if ts:
                from datetime import datetime, timezone
                data_time = datetime.fromtimestamp(ts, tz=timezone.utc)
                now = datetime.now(timezone.utc)
                # 如果数据超过 4 小时，标注为延迟数据
                if (now - data_time).total_seconds() > 14400:
                    return round(float(price), 4), f"Finnhub(收盘价 {data_time.strftime('%m-%d %H:%M')} ET)"
            return round(float(price), 4), "Finnhub"
        return None, "返回无效数据"
    except Exception as e:
        # SSL 错误时尝试禁用验证重试一次（部分网络环境需要）
        err_str = str(e)
        if "SSL" in err_str or "ssl" in err_str:
            try:
                resp = http_requests.get(url, headers=_random_headers(), timeout=10, verify=False)
                resp.raise_for_status()
                data = resp.json()
                price = data.get("c")
                if price and price > 0:
                    ts = data.get("t", 0)
                    if ts:
                        from datetime import datetime, timezone
                        data_time = datetime.fromtimestamp(ts, tz=timezone.utc)
                        now = datetime.now(timezone.utc)
                        if (now - data_time).total_seconds() > 14400:
                            return round(float(price), 4), f"Finnhub(收盘价 {data_time.strftime('%m-%d %H:%M')} ET)"
                    return round(float(price), 4), "Finnhub"
                return None, "返回无效数据"
            except Exception:
                pass
        return None, err_str


def fetch_binance(symbol):
    """Binance API（加密货币实时价格，免费无需认证，国内可访问）

    支持: BTC, ETH 等主流加密货币
    """
    code = symbol.upper().replace(".CRYPTO", "").replace(".crypto", "")
    # Binance 交易对格式：BTCUSDT, ETHUSDT
    pair = f"{code}USDT"
    url = f"https://api.binance.com/api/v3/ticker/price"
    params = {"symbol": pair}
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10)
        if resp.status_code == 429:
            return None, "被限流(稍后重试)"
        resp.raise_for_status()
        data = resp.json()
        price = float(data.get("price", 0))
        if price > 0:
            return round(price, 4), "Binance"
        return None, "无数据"
    except Exception as e:
        err_str = str(e)
        if "SSL" in err_str or "ssl" in err_str:
            try:
                resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10, verify=False)
                data = resp.json()
                price = float(data.get("price", 0))
                if price > 0:
                    return round(price, 4), "Binance"
                return None, "无数据"
            except Exception:
                pass
        return None, err_str


def fetch_okx(symbol):
    """OKX 公开 API（加密货币实时价格，免费无需认证）

    文档: https://www.okx.com/docs-v5/zh/#order-book-trading-market-data-get-ticker
    支持主流加密货币，国内可直接调用
    """
    code = symbol.upper().replace(".CRYPTO", "").replace(".crypto", "")
    # OKX 交易对格式：BTC-USDT, ETH-USDT
    inst_id = f"{code}-USDT"
    url = "https://www.okx.com/api/v5/market/ticker"
    params = {"instId": inst_id}
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10)
        if resp.status_code == 429:
            return None, "被限流(稍后重试)"
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") == "0" and data.get("data"):
            ticker = data["data"][0]
            price = float(ticker.get("last", 0))
            if price > 0:
                return round(price, 2), "OKX"
        return None, "无数据"
    except Exception as e:
        err_str = str(e)
        if "SSL" in err_str or "ssl" in err_str:
            try:
                resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10, verify=False)
                data = resp.json()
                if data.get("code") == "0" and data.get("data"):
                    ticker = data["data"][0]
                    price = float(ticker.get("last", 0))
                    if price > 0:
                        return round(price, 2), "OKX"
                return None, "无数据"
            except Exception:
                pass
        return None, err_str


def fetch_gateio(symbol):
    """Gate.io API（加密货币实时价格，国内可访问，免费无需认证）"""
    code = symbol.upper().replace(".CRYPTO", "").replace(".crypto", "")
    pair = f"{code}_USDT"
    url = "https://api.gateio.ws/api/v4/spot/tickers"
    params = {"currency_pair": pair}
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10)
        if resp.status_code == 429:
            return None, "被限流(稍后重试)"
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and len(data) > 0:
            price = float(data[0].get("last", 0))
            if price > 0:
                return round(price, 4), "Gate.io"
        return None, "无数据"
    except Exception as e:
        return None, str(e)


def fetch_htx(symbol):
    """火币 HTX API（加密货币实时价格，国内可访问，免费无需认证）"""
    code = symbol.upper().replace(".CRYPTO", "").replace(".crypto", "")
    pair = f"{code.lower()}usdt"
    url = "https://api.huobi.pro/market/detail/merged"
    params = {"symbol": pair}
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10)
        if resp.status_code == 429:
            return None, "被限流(稍后重试)"
        resp.raise_for_status()
        data = resp.json()
        tick = data.get("tick")
        if tick:
            price = float(tick.get("close", 0))
            if price > 0:
                return round(price, 4), "HTX"
        return None, "无数据"
    except Exception as e:
        return None, str(e)


def fetch_okx_commodity(symbol):
    """OKX 永续合约价格（黄金/白银实时，原油等无合约则返回 None）

    黄金: XAUUSDT-SWAP, 白银: XAGUSDT-SWAP
    单位: USDT（注意：不是美元/盎司，而是 USDT 计价的合约）
    """
    # 从原始代码查找 OKX 合约
    code = symbol.upper()
    okx_inst = None
    for key, inst in _COMMODITY_OKX_MAP.items():
        if key in code:
            okx_inst = inst
            break
    if not okx_inst:
        return None, "OKX无此合约"

    url = "https://www.okx.com/api/v5/market/ticker"
    params = {"instId": okx_inst}
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10)
        if resp.status_code == 429:
            return None, "被限流(稍后重试)"
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") == "0" and data.get("data"):
            ticker = data["data"][0]
            price = float(ticker.get("last", 0))
            if price > 0:
                return round(price, 2), "OKX合约"
        return None, "无数据"
    except Exception as e:
        err_str = str(e)
        if "SSL" in err_str or "ssl" in err_str:
            try:
                resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10, verify=False)
                data = resp.json()
                if data.get("code") == "0" and data.get("data"):
                    ticker = data["data"][0]
                    price = float(ticker.get("last", 0))
                    if price > 0:
                        return round(price, 2), "OKX合约"
                return None, "无数据"
            except Exception:
                pass
        return None, err_str


def fetch_finnhub_name(symbol, api_key):
    """通过 Finnhub 获取公司名称（美股专用）"""
    if not api_key:
        return None
    url = f"https://finnhub.io/api/v1/stock/profile2?symbol={symbol}&token={api_key}"
    try:
        resp = http_requests.get(url, headers=_random_headers(), timeout=10)
        if resp.status_code != 200:
            return None
        data = resp.json()
        name = data.get("name")
        if name:
            _sina_name_cache[symbol] = name  # 复用名称缓存
            return name
    except Exception:
        pass
    return None


def fetch_yahoo_direct(symbol):
    """Yahoo Finance v8 API（直接 HTTP，支持盘前盘后价格）

    使用 1 分钟 K 线 + includePrePost=true，可获取盘前盘后数据
    """
    try:
        session = http_requests.Session()
        session.headers.update(_random_headers())
        crumb_resp = session.get(
            "https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=10
        )
        if crumb_resp.status_code in (401, 429):
            return None, f"被限流 (HTTP {crumb_resp.status_code})"
        crumb_resp.raise_for_status()
        crumb = crumb_resp.text.strip()
        if not crumb:
            return None, "无法获取 crumb"

        # 使用 1 分钟 K 线 + includePrePost=true（包含盘前盘后数据）
        quote_resp = session.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            f"?interval=1m&range=1d&includePrePost=true&crumb={crumb}",
            timeout=15,
        )
        if quote_resp.status_code == 429:
            return None, "被限流 (HTTP 429)"
        quote_resp.raise_for_status()
        data = quote_resp.json()
        result = data.get("chart", {}).get("result", [])
        if not result:
            return None, "返回数据为空"
        meta = result[0].get("meta", {})
        price = meta.get("regularMarketPrice") or meta.get("previousClose")
        if price and price > 0:
            # 检查数据时间
            timestamps = result[0].get("timestamp", [])
            if timestamps:
                from datetime import datetime, timezone
                last_ts = timestamps[-1]
                data_time = datetime.fromtimestamp(last_ts, tz=timezone.utc)
                now = datetime.now(timezone.utc)
                diff_hours = (now - data_time).total_seconds() / 3600
                if diff_hours > 4:
                    return round(float(price), 4), f"Yahoo(收盘价 {data_time.strftime('%m-%d %H:%M')} UTC)"
            return round(float(price), 4), "Yahoo Direct"
        # 备用：从 K 线取最后一根
        closes = (
            result[0].get("indicators", {}).get("quote", [{}])[0].get("close", [])
        )
        closes = [c for c in closes if c is not None]
        if closes:
            return round(float(closes[-1]), 4), "Yahoo Direct"
        return None, "无法解析价格"
    except Exception as e:
        return None, str(e)


def fetch_yfinance(symbol):
    """yfinance 库（支持盘前盘后价格，夜盘首选）

    prepost=True 会返回 extended hours 数据（盘前 4:00-9:30 + 盘后 16:00-20:00 ET）
    """
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        # 优先用 1 分钟 K 线（包含盘前盘后）
        hist = ticker.history(period="1d", interval="1m", prepost=True)
        if hist is not None and not hist.empty:
            price = hist["Close"].iloc[-1]
            if price and price > 0:
                # 获取数据时间
                last_time = hist.index[-1]
                from datetime import datetime, timezone, timedelta
                now = datetime.now(timezone.utc)
                # 判断数据新鲜度
                if hasattr(last_time, 'tzinfo') and last_time.tzinfo:
                    data_utc = last_time.astimezone(timezone.utc)
                else:
                    data_utc = last_time
                diff_hours = (now - data_utc).total_seconds() / 3600
                if diff_hours > 4:
                    return round(float(price), 4), f"yfinance(收盘价 {last_time.strftime('%m-%d %H:%M')})"
                return round(float(price), 4), "yfinance"
    except ImportError:
        return None, "yfinance 未安装 (pip3 install yfinance)"
    except Exception:
        pass
    # 备用：用 info 获取
    try:
        import yfinance as yf
        info = yf.Ticker(symbol).info
        for key in ["currentPrice", "regularMarketPrice", "previousClose"]:
            price = info.get(key)
            if price and price > 0:
                return round(float(price), 4), "yfinance(info)"
    except Exception:
        pass
    return None, "yfinance 失败"


def fetch_tencent(symbol, market):
    """腾讯财经 API（港股实时行情，比新浪更及时）

    港股代码格式: hk03986
    返回: (price, source_name) 或 (None, error_msg)
    """
    if market == "HK":
        # 港股代码转腾讯格式：3986.HK -> hk03986（补零到5位）
        code = symbol.replace(".HK", "").replace(".hk", "").zfill(5)
        tencent_code = f"hk{code}"
    elif market == "US":
        # 美股：usAAPL
        tencent_code = f"us{symbol}"
    elif market == "CN":
        # A股：sh600519 / sz000858
        if symbol.endswith(".SS"):
            tencent_code = f"sh{symbol[:-3]}"
        elif symbol.endswith(".SZ"):
            tencent_code = f"sz{symbol[:-3]}"
        else:
            return None, "不支持的A股代码格式"
    else:
        return None, "不支持的市场"

    url = f"http://qt.gtimg.cn/q={tencent_code}"
    try:
        resp = http_requests.get(url, headers=_random_headers(), timeout=10)
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        resp.encoding = "gbk"
        text = resp.text.strip()
        if not text or "~" not in text:
            return None, "无数据"
        fields = text.split("~")
        # fields[3]=当前价, fields[1]=名称, fields[30]=时间
        price_str = fields[3]
        if not price_str or price_str == "0.00" or price_str == "-":
            return None, "无有效价格"
        price = float(price_str)
        if price <= 0:
            return None, "价格无效"
        # 缓存名称
        name = fields[1]
        if name:
            _sina_name_cache[symbol] = name
        return round(price, 4), "腾讯财经"
    except Exception as e:
        return None, str(e)


# CoinGecko 币种 ID 映射（常用加密货币）
_COINGECKO_IDS = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "BNB": "binancecoin",
    "SOL": "solana",
    "XRP": "ripple",
    "ADA": "cardano",
    "DOGE": "dogecoin",
    "DOT": "polkadot",
    "MATIC": "matic-network",
    "AVAX": "avalanche-2",
    "SHIB": "shiba-inu",
    "LTC": "litecoin",
    "TRX": "tron",
    "LINK": "chainlink",
    "UNI": "uniswap",
    "ATOM": "cosmos",
    "ETC": "ethereum-classic",
    "FIL": "filecoin",
    "APT": "aptos",
    "ARB": "arbitrum",
}


def fetch_coingecko(symbol):
    """CoinGecko 免费 API（加密货币实时价格，无需认证）

    支持: BTC, ETH 等主流加密货币
    免费 10-30 次/分钟
    """
    # 查找 CoinGecko ID
    code = symbol.upper().replace(".CRYPTO", "").replace(".crypto", "")
    coin_id = _COINGECKO_IDS.get(code)
    if not coin_id:
        # 尝试直接用小写代码
        coin_id = code.lower()

    url = f"https://api.coingecko.com/api/v3/simple/price"
    params = {
        "ids": coin_id,
        "vs_currencies": "usd",
    }
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=15)
        if resp.status_code == 429:
            return None, "被限流(稍后重试)"
        resp.raise_for_status()
        data = resp.json()
        if coin_id in data and "usd" in data[coin_id]:
            price = data[coin_id]["usd"]
            if price and price > 0:
                return round(float(price), 4), "CoinGecko"
        return None, "无数据"
    except Exception as e:
        err_str = str(e)
        if "SSL" in err_str or "ssl" in err_str:
            try:
                resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=15, verify=False)
                if resp.status_code == 429:
                    return None, "被限流(稍后重试)"
                resp.raise_for_status()
                data = resp.json()
                if coin_id in data and "usd" in data[coin_id]:
                    price = data[coin_id]["usd"]
                    if price and price > 0:
                        return round(float(price), 4), "CoinGecko"
                return None, "无数据"
            except Exception:
                pass
        return None, err_str


def fetch_eastmoney_us(symbol):
    """东方财富美股 API（支持盘前盘后，国内可访问）

    美股代码格式: 105.AAPL, 105.HUT
    价格需要除以 1000
    """
    # 东方财富美股 secid 格式: 105.代码
    secid = f"105.{symbol}"
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {
        "secid": secid,
        "fields": "f43,f44,f45,f46,f57,f58,f86",
    }
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10)
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        data = resp.json()
        d = data.get("data")
        if not d:
            return None, "无数据"
        price_raw = d.get("f43", 0)
        if not price_raw or price_raw == "-":
            return None, "无有效价格"
        price = price_raw / 1000.0
        if price <= 0:
            return None, "价格无效"
        # 缓存名称
        name = d.get("f58")
        if name:
            _sina_name_cache[symbol] = name
        return round(price, 4), "东方财富"
    except Exception as e:
        return None, str(e)


def fetch_eastmoney_hk(symbol):
    """东方财富港股 API（国内可访问，延迟约15分钟）

    港股代码格式: 116.03986（5位数字）
    价格需要除以 1000
    """
    # 港股代码补零到5位
    code = symbol.replace(".HK", "").replace(".hk", "").zfill(5)
    secid = f"116.{code}"
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {
        "secid": secid,
        "fields": "f43,f44,f45,f46,f57,f58,f86",
    }
    try:
        resp = http_requests.get(url, params=params, headers=_random_headers(), timeout=10)
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        data = resp.json()
        d = data.get("data")
        if not d:
            return None, "无数据"
        price_raw = d.get("f43", 0)
        if not price_raw or price_raw == "-":
            return None, "无有效价格"
        price = price_raw / 1000.0
        if price <= 0:
            return None, "价格无效"
        # 缓存名称
        name = d.get("f58")
        if name:
            _sina_name_cache[symbol] = name
        return round(price, 4), "东方财富"
    except Exception as e:
        return None, str(e)


def fetch_sina(symbol, market):
    """新浪财经 API（支持 A股/港股/美股，免费无需认证）

    A股代码格式: sh600519(上交所) / sz000858(深交所)
    港股代码格式: hk03968
    美股代码格式: gb_aapl

    返回: (price, source_name) 或 (None, error_msg)
    同时将股票名称存入 _sina_name_cache
    """
    # 将用户输入的代码转换为新浪格式
    sina_code = _to_sina_code(symbol, market)
    if not sina_code:
        return None, "不支持的代码格式"

    url = f"http://hq.sinajs.cn/list={sina_code}"
    try:
        resp = http_requests.get(
            url,
            headers={"Referer": "https://finance.sina.com.cn"},
            timeout=10,
        )
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"

        # 新浪返回 GBK/GB18030 编码，必须强制指定，不能依赖自动检测
        resp.encoding = "gb18030"
        text = resp.text.strip()

        if not text or "FAILED" in text:
            return None, "无数据"

        # 解析返回字符串: var hq_str_xxx="名称,开盘,昨收,现价,..."
        content = text.split('"')[1] if '"' in text else ""
        if not content:
            return None, "解析失败"

        fields = content.split(",")

        # 提取股票名称并缓存
        stock_name = _extract_sina_name(fields, market)
        if stock_name:
            _sina_name_cache[symbol] = stock_name

        if market == "CN":
            # A股: temp[0]=名称, temp[3]=现价
            price = float(fields[3]) if len(fields) > 3 and fields[3] else None
        elif market == "HK":
            # 港股: temp[1]=中文名, temp[6]=当前价
            price = float(fields[6]) if len(fields) > 6 and fields[6] else None
        else:
            # 美股: temp[0]=名称, temp[1]=当前价
            price = float(fields[1]) if len(fields) > 1 and fields[1] else None

        if price and price > 0:
            return round(price, 4), "新浪财经"

        return None, "价格无效"
    except Exception as e:
        return None, str(e)


# 名称缓存：{symbol: name}
_sina_name_cache = {}


def _extract_sina_name(fields, market):
    """从新浪返回字段中提取股票名称"""
    try:
        if market == "CN" and len(fields) > 0:
            # A股: fields[0] = 股票名称
            return fields[0].strip()
        elif market == "HK" and len(fields) > 1:
            # 港股: fields[1] = 中文名称
            return fields[1].strip()
        elif market == "US" and len(fields) > 0:
            # 美股: fields[0] = 名称
            return fields[0].strip()
    except Exception:
        pass
    return None


def get_sina_name(symbol):
    """获取缓存的股票名称"""
    return _sina_name_cache.get(symbol)


def _to_sina_code(symbol, market):
    """将标准代码转换为新浪代码格式

    用户输入格式 -> 新浪格式:
    600519.SS    -> sh600519   (A股上交所)
    000858.SZ    -> sz000858   (A股深交所)
    3968.HK      -> hk03968    (港股)
    AAPL         -> gb_aapl    (美股)
    """
    try:
        if market == "CN":
            # 去掉后缀，加前缀
            code = symbol.replace(".SS", "").replace(".SZ", "")
            if symbol.endswith(".SS") or code.startswith("6"):
                return f"sh{code}"
            elif symbol.endswith(".SZ") or code.startswith(("0", "3")):
                return f"sz{code}"
            else:
                # 默认尝试上交所
                return f"sh{code}"
        elif market == "HK":
            code = symbol.replace(".HK", "").replace(".hk", "")
            # 新浪港股代码需要5位数字，不足补零
            return f"hk{code.zfill(5)}"
        elif market == "US":
            return f"gb_{symbol.lower()}"
    except Exception:
        pass
    return None


# 数据源注册表
DATA_SOURCES_US = [
    ("东方财富", "eastmoney_us"),
    ("Finnhub", "finnhub"),
    ("Yahoo Direct", "yahoo"),
    ("yfinance", "yfinance"),
]

DATA_SOURCES_CN = [
    ("新浪财经", "sina"),
    ("Yahoo Direct", "yahoo"),
    ("yfinance", "yfinance"),
]

DATA_SOURCES_HK = [
    ("腾讯财经", "tencent"),
    ("东方财富", "eastmoney_hk"),
    ("yfinance", "yfinance"),
    ("Yahoo Direct", "yahoo"),
    ("新浪财经", "sina"),
]

DATA_SOURCES_CRYPTO = [
    ("Gate.io", "gateio"),
    ("OKX", "okx"),
    ("HTX", "htx"),
    ("Binance", "binance"),
    ("CoinGecko", "coingecko"),
    ("yfinance", "yfinance"),
]

# 大宗商品友好代码映射
_COMMODITY_NAMES = {
    "GOLD": "黄金",
    "SILVER": "白银",
    "OIL": "原油",
    "CRUDE": "原油",
    "NATURAL_GAS": "天然气",
    "COPPER": "铜",
}

# 大宗商品友好代码 → Yahoo Finance 代码
_COMMODITY_YAHOO_MAP = {
    "GOLD": "GC=F",
    "SILVER": "SI=F",
    "OIL": "CL=F",
    "CRUDE": "CL=F",
    "NATURAL_GAS": "NG=F",
    "COPPER": "HG=F",
}

# 大宗商品友好代码 → OKX 永续合约代码（实时）
_COMMODITY_OKX_MAP = {
    "GOLD": "XAUUSDT-SWAP",
    "SILVER": "XAGUSDT-SWAP",
    # 原油、天然气、铜 OKX 没有永续合约，用 Yahoo
}

DATA_SOURCES_COMMODITY = [
    ("OKX", "okx_commodity"),
    ("Yahoo Direct", "yahoo"),
    ("yfinance", "yfinance"),
]


def _normalize_symbol(symbol, market):
    """统一清理股票代码格式，确保各数据源兼容

    IREN.US  -> IREN   (Finnhub/Yahoo 不认 .US 后缀)
    600968.SS -> 600968.SS  (A股保留后缀，新浪需要)
    3968.HK  -> 3968.HK   (港股保留后缀)
    """
    if market == "US":
        # 美股去掉 .US 后缀
        return symbol.replace(".US", "").replace(".us", "")
    elif market == "CRYPTO":
        # 加密货币保留原始代码（如 BTC.CRYPTO）
        return symbol
    elif market == "COMMODITY":
        # 大宗商品：友好代码转 Yahoo 代码
        code = symbol.upper().replace(".COMMODITY", "").replace(".commodity", "")
        return _COMMODITY_YAHOO_MAP.get(code, code)
    return symbol


def _call_source(source_type, symbol, market, finnhub_key):
    """调用指定数据源"""
    if source_type == "finnhub":
        return fetch_finnhub(symbol, finnhub_key)
    elif source_type == "eastmoney_us":
        return fetch_eastmoney_us(symbol)
    elif source_type == "eastmoney_hk":
        return fetch_eastmoney_hk(symbol)
    elif source_type == "yahoo":
        return fetch_yahoo_direct(symbol)
    elif source_type == "yfinance":
        return fetch_yfinance(symbol)
    elif source_type == "sina":
        return fetch_sina(symbol, market)
    elif source_type == "tencent":
        return fetch_tencent(symbol, market)
    elif source_type == "coingecko":
        return fetch_coingecko(symbol)
    elif source_type == "binance":
        return fetch_binance(symbol)
    elif source_type == "okx":
        return fetch_okx(symbol)
    elif source_type == "gateio":
        return fetch_gateio(symbol)
    elif source_type == "htx":
        return fetch_htx(symbol)
    elif source_type == "binance":
        return fetch_binance(symbol)
    elif source_type == "okx_commodity":
        return fetch_okx_commodity(symbol)
    return None, "未知数据源"


def get_price(symbol, finnhub_key, market="US", config=None):
    """获取股票价格，根据市场智能选择数据源"""
    # 统一代码格式
    symbol = _normalize_symbol(symbol, market)

    # 根据市场选择默认数据源优先级
    _DEFAULT_SOURCES = {
        "CN": DATA_SOURCES_CN,
        "HK": DATA_SOURCES_HK,
        "CRYPTO": DATA_SOURCES_CRYPTO,
        "COMMODITY": DATA_SOURCES_COMMODITY,
        "US": DATA_SOURCES_US,
    }
    sources = list(_DEFAULT_SOURCES.get(market, DATA_SOURCES_US))

    # 从配置读取自定义数据源优先级（支持所有市场）
    cfg = config or {}
    custom_key = f"{market.lower()}_data_sources"
    custom_sources = cfg.get(custom_key, [])
    if custom_sources:
        source_map = {s[1]: s for s in sources}
        ordered = []
        for key in custom_sources:
            if key in source_map:
                ordered.append(source_map[key])
        # 补充未列出的数据源
        for s in sources:
            if s not in ordered:
                ordered.append(s)
        if ordered:
            sources = ordered

    # COMMODITY 特殊处理：友好代码转 Yahoo 代码
    if market == "COMMODITY":
        yahoo_code = _COMMODITY_YAHOO_MAP.get(symbol.upper())
        if yahoo_code:
            symbol = yahoo_code

    for source_name, source_type in sources:
        # Finnhub 需要特殊传参
        if source_type == "finnhub" and not finnhub_key:
            continue

        price, detail = _call_source(source_type, symbol, market, finnhub_key)

        if price is not None:
            return price, source_name

        # 不可恢复错误直接跳过
        if any(kw in detail for kw in ("未配置", "未安装", "429", "限流", "频率", "403")):
            print(f"  ⏭️  [{symbol}-{source_name}] {detail}，跳过")
            continue

        # 可恢复错误，重试一次
        print(f"  🔄 [{symbol}-{source_name}] {detail}，重试中...")
        time.sleep(3 + random.uniform(1, 3))
        price, detail = _call_source(source_type, symbol, market, finnhub_key)
        if price is not None:
            return price, source_name

    return None, None


# ==================== AI 走势预测（豆包） ====================

def predict_stock_trend(symbol, name, market, price, price_lower, price_upper):
    """通过 Selenium 自动访问豆包，获取股票走势预测

    Args:
        symbol: 股票代码
        name: 股票名称
        market: 市场类型
        price: 当前价格
        price_lower: 监控下限
        price_upper: 监控上限

    Returns:
        (success: bool, prediction_text: str)
    """
    try:
        from selenium import webdriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.chrome.options import Options
    except ImportError:
        return False, "请安装 selenium: pip3 install selenium"

    prompt = (
        f"分析{name}({symbol})股票，当前价格{price}。"
        f"请按以下格式回答："
        f"【新闻依据】列出2-3条最近24-48小时影响该股的重大新闻；"
        f"【走势判断】看涨/看跌/震荡；"
        f"【目标价位】未来1-2周目标价；"
        f"【支撑阻力】关键支撑位和阻力位；"
        f"【风险提示】主要风险因素。"
        f"只输出这5部分内容，不要其他废话和免责声明。"
    )

    driver = None
    try:
        # 配置 Chrome
        chrome_options = Options()
        chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--window-size=1920,1080")
        chrome_options.add_argument(
            "user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )

        # 访问豆包不需要代理，临时清除
        old_env = {}
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            if k in os.environ:
                old_env[k] = os.environ.pop(k)

        driver = webdriver.Chrome(options=chrome_options)

        # 1. 打开豆包
        print(f"  🤖 正在连接豆包分析 {name}...")
        driver.get("https://www.doubao.com/chat/")
        time.sleep(3)

        # 记录发送前的页面文本长度
        before_text = driver.find_element(By.TAG_NAME, "body").text
        before_len = len(before_text)

        # 2. 找到输入框
        input_el = None
        for selector in [
            "div[contenteditable='true']",
            "textarea",
            "[placeholder*='发消息']",
        ]:
            try:
                els = driver.find_elements(By.CSS_SELECTOR, selector)
                for el in els:
                    if el.is_displayed():
                        input_el = el
                        break
                if input_el:
                    break
            except Exception:
                continue

        if not input_el:
            return False, "无法找到豆包输入框"

        input_el.click()
        time.sleep(0.5)
        input_el.send_keys(prompt)
        time.sleep(1)

        # 3. 发送（优先按 Enter，最可靠）
        try:
            input_el.send_keys(Keys.ENTER)
        except Exception:
            # 备用：找发送按钮
            for selector in [
                "button[class*='send']",
                "div[role='button'][class*='icon']",
            ]:
                try:
                    btns = driver.find_elements(By.CSS_SELECTOR, selector)
                    for btn in btns:
                        if btn.is_displayed():
                            btn.click()
                            break
                except Exception:
                    continue

        # 4. 处理页面跳转（豆包可能在新标签页打开，也可能直接跳转）
        time.sleep(3)
        try:
            all_windows = driver.window_handles
            if len(all_windows) > 1:
                # 切换到最新打开的标签页
                for w in reversed(all_windows):
                    driver.switch_to.window(w)
                    break
        except Exception:
            pass

        # 5. 等待 AI 回复（关键！必须等到回复真正生成）
        print(f"  🤖 等待豆包回复（可能需要10-30秒）...")
        found_reply = False
        for attempt in range(20):  # 最多等 100 秒
            time.sleep(5)
            try:
                current_text = driver.find_element(By.TAG_NAME, "body").text
                current_len = len(current_text)

                # 检测页面文本是否比发送前显著增加（说明 AI 回复了）
                # 并且页面中出现了豆包自动生成的建议问题（说明回复已完成）
                has_suggestions = any(kw in current_text for kw in [
                    "如何判断", "有哪些方法", "如何结合",
                    "如何设置", "什么是", "为什么",
                ])

                if has_suggestions and current_len > before_len + 50:
                    found_reply = True
                    print(f"  🤖 检测到豆包回复完成（第{attempt*5}秒）")
                    break

                # 备用检测：页面标题变了（豆包会自动给对话命名）
                title = driver.title
                if "豆包" in title and title != "豆包 - 字节跳动旗下 AI 智能助手":
                    # 标题已变化，再等几秒确保回复完成
                    time.sleep(5)
                    found_reply = True
                    print(f"  🤖 检测到对话标题变化，回复可能完成")
                    break

            except Exception:
                continue

        if not found_reply:
            print(f"  ⚠️ 未检测到回复完成标志，尝试提取现有内容...")

        # 额外等待确保内容完全渲染
        time.sleep(3)

        # 6. 提取回复内容
        raw_text = driver.find_element(By.TAG_NAME, "body").text

        # 策略：豆包回复通常在用户消息之后，以【】或特定格式开头
        # 找到 prompt 后的内容，然后提取到"建议问题"之前
        idx = raw_text.find(prompt)
        if idx >= 0:
            after = raw_text[idx + len(prompt):]
        else:
            # 尝试用更短的标记
            short_marker = f"分析{name}"
            idx = raw_text.find(short_marker)
            if idx >= 0:
                after = raw_text[idx:]
                # 跳过 prompt 本身
                lines = after.split("\n")
                # 找到第一个以【开头或包含实质内容的行
                for i, line in enumerate(lines):
                    if line.strip().startswith("【") or (len(line.strip()) > 15 and "股票" not in line and "当前价格" not in line):
                        after = "\n".join(lines[i:])
                        break
            else:
                after = raw_text

        # 找到建议问题之前的内容（那是AI回复的结束）
        end_markers = [
            "智谱(2513.HK)的股价在未来1-2周内可能会受到哪些因素的影响？",
            "如何降低投资智谱",
            "智谱(2513.HK)的股价在未来1-2周内可能会上涨吗？",
            "比特币算力指数波动的原因是什么？",
            "加拿大矿业监管部门发布的区域电力成本调整草案具体内容是什么？",
            "比特币价格回调对Hut 8 Corp（HUT）的影响有多大？",
            "海油发展股票的支撑位和阻力位会随时间变化吗？",
            "海油发展股票的关键风险有哪些具体的应对策略？",
            "油服板块的景气度对海油发展股票走势有多大影响？",
            "首先需要明确",
            "首先需明确",
            "首先需要",
            "首先需要明确的是",
        ]
        for marker in end_markers:
            idx = after.find(marker)
            if idx > 0:
                after = after[:idx]
                break

        # 过滤UI元素和无关内容
        skip_patterns = [
            "下载豆包", "AI 创作", "发消息", "快速", "PPT 生成",
            "图像生成", "帮我写作", "翻译", "编程", "更多",
            "内容由豆包", "本回答由AI生成", "仅供参考",
            "仔细甄别", "谨慎投资", "体验更强大",
            "豆包 - 字节跳动", "字节跳动旗下", "新对话", "发消息...",
            "分析股票", "当前价格", "请按以下格式", "只输出这5部分内容",
            "→",  # 箭头按钮
        ]

        clean_lines = []
        for line in after.split("\n"):
            line = line.strip()
            if not line:
                continue
            # 跳过UI元素
            if any(p in line for p in skip_patterns):
                continue
            # 跳过建议问题（以问号结尾且包含特定关键词）
            if line.endswith("？") or line.endswith("?"):
                if any(kw in line for kw in ["影响", "风险", "策略", "上涨", "下跌", "变化"]):
                    continue
            # 跳过太短的行
            if len(line) < 5:
                continue
            clean_lines.append(line)

        prediction = "\n".join(clean_lines).strip()

        if prediction and len(prediction) > 20:
            print(f"  🤖 豆包分析完成，提取到 {len(prediction)} 字符")
            return True, prediction
        else:
            # 最后的备用方案：打印原始文本帮助调试
            print(f"  ⚠️ 提取内容为空，原始文本长度={len(raw_text)}")
            print(f"  ⚠️ prompt后内容前200字: {after[:200]}")
            return False, "未能获取到有效预测内容，豆包可能未回复或回复被过滤"

    except Exception as e:
        return False, f"预测失败: {str(e)}"
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
        for k, v in old_env.items():
            os.environ[k] = v


# ==================== 通知层 ====================


def _get_feishu_token(app_id, app_secret):
    """获取飞书 tenant_access_token"""
    token_url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    resp = http_requests.post(
        token_url,
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    data = resp.json()
    return data.get("tenant_access_token", "")


def _get_feishu_p2p_chat_id(access_token, app_id):
    """获取机器人与用户的单聊 chat_id（自动发现）"""
    url = "https://open.feishu.cn/open-apis/im/v1/chats"
    params = {"page_size": 20, "user_id_type": "open_id"}
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = http_requests.get(url, params=params, headers=headers, timeout=10)
    data = resp.json()
    if data.get("code") != 0:
        return ""
    for chat in data.get("data", {}).get("items", []):
        # 找到 p2p 类型的聊天（机器人与用户的单聊）
        if chat.get("chat_type") == "p2p":
            return chat.get("chat_id", "")
    # 如果没找到 p2p，返回第一个群聊
    items = data.get("data", {}).get("items", [])
    if items:
        return items[0].get("chat_id", "")
    return ""


def _html_to_feishu_md(html_text):
    """将 HTML 转为飞书卡片 markdown（保留链接）"""
    import re
    # 将 <a href="url">title</a> 转为 [title](url)
    text = re.sub(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r'[\2](\1)', html_text)
    # 将 <b>title</b> 转为 **title**
    text = re.sub(r'<b[^>]*>(.*?)</b>', r'**\1**', text, flags=re.IGNORECASE)
    # 将 <strong>title</strong> 转为 **title**
    text = re.sub(r'<strong[^>]*>(.*?)</strong>', r'**\1**', text, flags=re.IGNORECASE)
    # 将 <br> <br/> 转为换行
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    # 去掉剩余 HTML 标签
    text = re.sub(r'<[^>]+>', '', text)
    # HTML 实体解码
    text = text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>').replace('&quot;', '"')
    return text.strip()


def send_feishu(app_id, app_secret, title, content):
    """飞书应用机器人推送（只需 app_id + app_secret，会出声）"""
    if not app_id or not app_secret:
        return False
    try:
        import json
        text = _html_to_feishu_md(content)

        # 1. 获取 token
        access_token = _get_feishu_token(app_id, app_secret)
        if not access_token:
            print("  📱 飞书获取token失败")
            return False

        # 2. 自动获取 chat_id
        chat_id = _get_feishu_p2p_chat_id(access_token, app_id)
        if not chat_id:
            print("  📱 飞书未找到可用聊天，请先在飞书中给机器人发一条消息")
            return False

        # 3. 发送卡片消息
        msg_url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
        card_content = json.dumps({
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "elements": [
                {"tag": "markdown", "content": text},
            ],
        })
        payload = {
            "receive_id": chat_id,
            "msg_type": "interactive",
            "content": card_content,
        }
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        resp = http_requests.post(msg_url, json=payload, headers=headers, timeout=10)
        data = resp.json()
        if data.get("code") == 0:
            print("  📱 飞书推送成功 ✅（会出声）")
            return True
        else:
            print(f"  📱 飞书推送失败: {data.get('msg', '未知错误')}")
            return False
    except Exception as e:
        print(f"  📱 飞书推送异常: {e}")
        return False


def send_notification(config, title, content):
    """统一通知入口：飞书 + 桌面弹窗"""
    # 飞书（会出声，只需 app_id + app_secret）
    feishu_app_id = config.get("feishu_app_id", "")
    feishu_app_secret = config.get("feishu_app_secret", "")
    if feishu_app_id and feishu_app_secret:
        send_feishu(feishu_app_id, feishu_app_secret, title, content)

    # 桌面弹窗
    send_desktop_notification(title, content)


def send_desktop_notification(title, message):
    """系统桌面通知（Windows 限制 256 字符）"""
    try:
        from plyer import notification
        # Windows 气泡通知限制 256 字符，截断避免报错
        msg = str(message)[:200] if message else ""
        notification.notify(title=str(title)[:100], message=msg, app_name="Stock Monitor", timeout=30)
    except Exception:
        pass


# ==================== 监控引擎 ====================

class StockMonitor:
    """多股票监控引擎"""

    def __init__(self):
        self.config = load_config()
        self.stock_status = {}  # {symbol: {price, source, time, alert_count}}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

    def reload_config(self):
        """重新加载配置（网页修改后调用）"""
        with self._lock:
            self.config = load_config()

    def get_stocks_config(self):
        """获取当前股票配置列表"""
        with self._lock:
            return self.config.get("stocks", [])

    def update_stock_threshold(self, symbol, price_upper=None, price_lower=None, enabled=None):
        """更新某只股票的监控阈值"""
        with self._lock:
            for stock in self.config.get("stocks", []):
                if stock["symbol"] == symbol:
                    if price_upper is not None:
                        stock["price_upper"] = price_upper
                    if price_lower is not None:
                        stock["price_lower"] = price_lower
                    if enabled is not None:
                        stock["enabled"] = enabled
                    break
            save_config(self.config)

    def update_stock_predict(self, symbol, predict):
        """更新某只股票是否参与简报预测"""
        with self._lock:
            for stock in self.config.get("stocks", []):
                if stock["symbol"] == symbol:
                    stock["predict"] = bool(predict)
                    break
            save_config(self.config)

    def update_interval(self, minutes):
        """更新监控频率（分钟）"""
        with self._lock:
            self.config["interval_minutes"] = minutes
            save_config(self.config)

    def get_interval(self):
        """获取当前监控频率"""
        with self._lock:
            return self.config.get("interval_minutes", 15)

    def add_stock(self, symbol, name=None, market=None, price_upper=None, price_lower=None):
        """添加新股票到监控列表"""
        with self._lock:
            # 检查是否已存在
            for s in self.config.get("stocks", []):
                if s["symbol"] == symbol:
                    return False, f"{symbol} 已在监控列表中"

            # 自动识别市场
            if market is None:
                if symbol.endswith(".HK"):
                    market = "HK"
                elif symbol.endswith(".SS") or symbol.endswith(".SZ"):
                    market = "CN"
                elif symbol.endswith(".US"):
                    market = "US"
                elif symbol.endswith(".CRYPTO"):
                    market = "CRYPTO"
                elif symbol.endswith(".COMMODITY"):
                    market = "COMMODITY"
                else:
                    market = "US"

            # 获取当前价格，自动设置 ±10% 区间
            price = None
            if price_upper is None or price_lower is None:
                price, _ = get_price(symbol, self.config.get("finnhub_api_key", ""), market, self.config)
                if price:
                    if price_lower is None:
                        price_lower = round(price * 0.9, 2)
                    if price_upper is None:
                        price_upper = round(price * 1.1, 2)
                else:
                    price_lower = price_lower or 0
                    price_upper = price_upper or 9999

            # 自动获取名称
            auto_name = get_sina_name(symbol)
            if not auto_name and market == "US":
                # 美股：新浪只返回代码，用 Finnhub 获取完整公司名
                auto_name = fetch_finnhub_name(
                    _normalize_symbol(symbol, market),
                    self.config.get("finnhub_api_key", "")
                )
            final_name = auto_name or name or symbol

            new_stock = {
                "symbol": symbol,
                "name": final_name,
                "market": market,
                "price_upper": price_upper,
                "price_lower": price_lower,
                "enabled": True,
            }
            self.config.setdefault("stocks", []).append(new_stock)
            save_config(self.config)

        # 在锁外立即执行一次价格获取，更新状态（这样网页刷新就能看到价格）
        if price is not None:
            self.stock_status[symbol] = {
                "price": price,
                "source": "新浪财经",
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "name": final_name,
                "market": market,
            }

        return True, f"{final_name} ({symbol}) 已添加，区间 ${price_lower} ~ ${price_upper}"

    def remove_stock(self, symbol):
        """从监控列表移除股票"""
        with self._lock:
            stocks = self.config.get("stocks", [])
            for i, s in enumerate(stocks):
                if s["symbol"] == symbol:
                    stocks.pop(i)
                    save_config(self.config)
                    # 清除状态缓存
                    self.stock_status.pop(symbol, None)
                    return True, f"{symbol} 已移除"
            return False, f"{symbol} 不存在"

    def check_single(self, stock_cfg):
        """检查单只股票"""
        symbol = stock_cfg["symbol"]
        if not stock_cfg.get("enabled", True):
            return

        # 检查是否需要监控（开盘时间 或 强制监控）
        market = stock_cfg.get("market", "US")
        force_until = self.config.get("force_monitor_until", "")
        is_open = _is_market_open(market, force_until)
        if not is_open and symbol in self.stock_status:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"  [{now_str}] ⏸️ {symbol} ({market}) 未开盘，跳过")
            return

        price, source = get_price(symbol, self.config.get("finnhub_api_key", ""), stock_cfg.get("market", "US"), self.config)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if price is None:
            print(f"  [{now}] ⚠️ {symbol} 获取价格失败")
            return

        # 更新状态
        self.stock_status[symbol] = {
            "price": price,
            "source": source,
            "time": now,
            "name": stock_cfg.get("name", symbol),
            "market": stock_cfg.get("market", "US"),
        }

        # 检查警报
        alerts = []
        upper = stock_cfg.get("price_upper")
        lower = stock_cfg.get("price_lower")
        # 确保转为 float（JSON 可能存为字符串）
        try:
            upper = float(upper) if upper is not None else None
        except (ValueError, TypeError):
            upper = None
        try:
            lower = float(lower) if lower is not None else None
        except (ValueError, TypeError):
            lower = None
        if upper and price > upper:
            alerts.append(f"📈 {symbol} 价格突破上限！${price} > ${upper}")
        if lower and price < lower:
            alerts.append(f"📉 {symbol} 价格跌破下限！${price} < ${lower}")

        # 打印状态
        status = "正常 ✅"
        if alerts:
            status = "警报 🚨"
        print(f"  [{now}] {symbol}: ${price}  |  区间: ${lower}~${upper}  |  {status}  |  来源: {source}")

        if alerts:
            # 终端醒目输出
            sep = "!" * 50
            print(f"\n{sep}")
            for a in alerts:
                print(f"  {a}")
            print(sep)

            # 飞书推送
            html = f"""
            <h3>🚨 股价警报</h3>
            <p><b>时间：</b>{now}</p>
            <p><b>{stock_cfg.get('name', symbol)} ({symbol})</b></p>
            <p><b>当前价格：</b>${price}</p>
            <p><b>数据来源：</b>{source}</p>
            <p><b>监控区间：</b>${lower} ~ ${upper}</p>
            <hr>
            <p>{'<br>'.join(alerts)}</p>
            <p><small>打开控制台可调整监控区间</small></p>
            """
            send_notification(self.config, f"🚨 {symbol} 股价警报", html)

    def run_once(self):
        """执行一轮检查（所有已启用的股票）"""
        stocks = self.get_stocks_config()
        print(f"\n  {'='*50}")
        print(f"  📊 开始检查 {len(stocks)} 只股票...")
        for stock in stocks:
            self.check_single(stock)
        print(f"  {'='*50}")

    def run(self):
        """主监控循环"""
        interval = self.get_interval()
        print(f"  ⏱️  每 {interval} 分钟检查一次")
        print()

        while not self._stop_event.is_set():
            self.run_once()
            # 每轮动态读取最新的 interval
            interval = self.get_interval()
            self._stop_event.wait(timeout=interval * 60)

    def stop(self):
        self._stop_event.set()


# ==================== 网页控制台 ====================

class WebHandler(BaseHTTPRequestHandler):
    """网页控制台 HTTP 处理器"""

    monitor = None  # 由主程序注入

    def log_message(self, format, *args):
        """抑制 HTTP 日志"""
        pass

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                self._serve_html()
            elif path == "/api/status":
                self._api_status()
            elif path == "/api/config":
                self._api_config()
            else:
                self._respond(404, "Not Found")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/update":
                self._api_update()
            elif parsed.path == "/api/add":
                self._api_add()
            elif parsed.path == "/api/remove":
                self._api_remove()
            elif parsed.path == "/api/briefing":
                self._api_briefing()
            elif parsed.path == "/api/predict":
                self._api_predict()
            else:
                self._respond(404, "Not Found")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_html(self):
        """返回控制台页面"""
        html = self._build_html()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def _api_status(self):
        """返回所有股票的实时状态"""
        status = self.monitor.stock_status.copy()
        self._respond_json(200, {"stocks": status, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})

    def _api_config(self):
        """返回当前配置"""
        stocks = self.monitor.get_stocks_config()
        interval = self.monitor.get_interval()
        config = self.monitor.config
        self._respond_json(200, {
            "stocks": stocks,
            "interval_minutes": interval,
            "us_data_sources": config.get("us_data_sources", ["eastmoney_us", "finnhub", "yahoo", "yfinance"]),
            "hk_data_sources": config.get("hk_data_sources", ["tencent", "eastmoney_hk", "yfinance", "yahoo", "sina"]),
            "cn_data_sources": config.get("cn_data_sources", ["sina", "yahoo", "yfinance"]),
            "crypto_data_sources": config.get("crypto_data_sources", ["gateio", "okx", "htx", "binance", "coingecko", "yfinance"]),
            "commodity_data_sources": config.get("commodity_data_sources", ["okx_commodity", "yahoo", "yfinance"]),
            "proxy": config.get("proxy", ""),
            "force_monitor_until": config.get("force_monitor_until", ""),
        })

    def _api_update(self):
        """更新配置（股票阈值 或 监控频率）"""
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)

            # 支持修改监控频率
            if "interval_minutes" in data:
                minutes = data["interval_minutes"]
                if minutes < 0.083:
                    self._respond_json(400, {"error": "频率不能小于5秒"})
                    return
                self.monitor.update_interval(minutes)
                self._respond_json(200, {"message": f"监控频率已更新为 {minutes} 分钟"})
                return

            # 支持修改数据源优先级（所有市场）
            _VALID_SOURCES = {
                "us_data_sources": ("finnhub", "yahoo", "yfinance", "eastmoney_us"),
                "hk_data_sources": ("tencent", "yfinance", "yahoo", "sina", "eastmoney_hk"),
                "cn_data_sources": ("sina", "yahoo", "yfinance"),
                "crypto_data_sources": ("gateio", "okx", "htx", "binance", "coingecko", "yfinance"),
                "commodity_data_sources": ("okx_commodity", "yahoo", "yfinance"),
            }
            market_labels = {
                "us_data_sources": "美股", "hk_data_sources": "港股",
                "cn_data_sources": "A股", "crypto_data_sources": "加密货币",
                "commodity_data_sources": "大宗商品",
            }
            saved_any = False
            for cfg_key, valid_set in _VALID_SOURCES.items():
                if cfg_key in data:
                    sources = data[cfg_key]
                    valid = [s for s in sources if s in valid_set]
                    if not valid:
                        self._respond_json(400, {"error": f"{market_labels[cfg_key]}数据源无效"})
                        return
                    self.monitor.config[cfg_key] = valid
                    saved_any = True
            if saved_any:
                save_config(self.monitor.config)
                self._respond_json(200, {"message": "数据源优先级已更新"})
                return

            # 支持修改代理设置
            if "proxy" in data:
                self.monitor.config["proxy"] = data["proxy"]
                setup_proxy(self.monitor.config)
                save_config(self.monitor.config)
                proxy_val = data["proxy"] or "无"
                self._respond_json(200, {"message": f"代理已更新: {proxy_val}"})
                return

            # 支持强制监控（开始/停止）
            if "force_monitor_start" in data:
                if data["force_monitor_start"]:
                    hours = data.get("force_monitor_hours", 2)
                    from datetime import timedelta
                    end_time = datetime.now() + timedelta(hours=float(hours))
                    self.monitor.config["force_monitor_until"] = end_time.strftime("%Y-%m-%dT%H:%M:%S")
                    save_config(self.monitor.config)
                    self._respond_json(200, {"message": f"强制监控已开启，将持续 {hours} 小时至 {end_time.strftime('%H:%M')}"})
                else:
                    self.monitor.config["force_monitor_until"] = ""
                    save_config(self.monitor.config)
                    self._respond_json(200, {"message": "强制监控已停止，恢复标准开盘时间"})
                return

            # 支持修改股票阈值
            symbol = data.get("symbol")
            price_upper = data.get("price_upper")
            price_lower = data.get("price_lower")
            enabled = data.get("enabled")

            if not symbol:
                self._respond_json(400, {"error": "缺少 symbol"})
                return

            self.monitor.update_stock_threshold(symbol, price_upper, price_lower, enabled)
            # 支持修改 predict 字段
            if "predict" in data:
                self.monitor.update_stock_predict(symbol, data["predict"])
            self._respond_json(200, {"message": f"{symbol} 已更新"})
        except Exception as e:
            self._respond_json(500, {"error": str(e)})

    def _api_briefing(self):
        """生成 AI 预测汇总简报（逐只调用豆包，汇总后发送飞书）"""
        try:
            config = self.monitor.config
            feishu_app_id = config.get("feishu_app_id", "")
            feishu_app_secret = config.get("feishu_app_secret", "")
            stocks = self.monitor.get_stocks_config()
            status = self.monitor.stock_status

            # 筛选启用了简报的股票
            predict_stocks = [s for s in stocks if s.get("enabled", True) and s.get("predict", False)]
            if not predict_stocks:
                self._respond_json(500, {"error": "没有股票开启了简报预测"})
                return

            print(f"  📋 开始生成 AI 预测汇总简报，共 {len(predict_stocks)} 只股票...")

            # 逐只调用豆包预测
            results = []
            for stock_cfg in predict_stocks:
                symbol = stock_cfg["symbol"]
                name = stock_cfg.get("name", symbol)
                market = stock_cfg.get("market", "US")
                price = status.get(symbol, {}).get("price", 0)
                price_lower = stock_cfg.get("price_lower", 0)
                price_upper = stock_cfg.get("price_upper", 0)

                print(f"  🤖 正在分析 {name}({symbol})...")
                success, text = predict_stock_trend(symbol, name, market, price, price_lower, price_upper)
                if success:
                    results.append({"name": name, "symbol": symbol, "price": price, "prediction": text})
                    print(f"  ✅ {name} 分析完成")
                else:
                    results.append({"name": name, "symbol": symbol, "price": price, "prediction": f"分析失败: {text}"})
                    print(f"  ❌ {name} 分析失败: {text}")

            # 汇总为 HTML 发送飞书
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            date_str = datetime.now().strftime("%Y年%m月%d日")

            html_parts = [
                f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif;max-width:600px;margin:0 auto;padding:16px;background:#fff">',
                f'<h2 style="color:#1a73e8;border-bottom:2px solid #1a73e8;padding-bottom:8px;margin:0 0 8px">🤖 AI走势预测汇总 - {date_str}</h2>',
                f'<p style="color:#666;font-size:13px;margin:0 0 16px">生成时间: {now} | 共 {len(results)} 只股票 | 数据来源: 豆包AI</p>',
            ]

            for i, r in enumerate(results):
                # 处理预测内容，将【】格式的标题加粗
                prediction = r["prediction"]
                # 简单的markdown风格转换
                prediction = prediction.replace("【新闻依据】", "<b>📰 新闻依据</b><br>")
                prediction = prediction.replace("【走势判断】", "<b>📈 走势判断</b><br>")
                prediction = prediction.replace("【目标价位】", "<b>🎯 目标价位</b><br>")
                prediction = prediction.replace("【支撑阻力】", "<b>⚖️ 支撑阻力</b><br>")
                prediction = prediction.replace("【风险提示】", "<b>⚠️ 风险提示</b><br>")
                # 将换行转为<br>
                prediction = prediction.replace("\n", "<br>")

                # 股票卡片，增加阴影和间距
                html_parts.append(
                    f'<div style="margin:16px 0;padding:16px;background:#fff;border-radius:12px;box-shadow:0 2px 8px rgba(0,0,0,0.1);border:1px solid #e0e0e0">'
                    f'<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;padding-bottom:12px;border-bottom:2px solid #1a73e8">'
                    f'<h3 style="margin:0;color:#1a73e8;font-size:18px">{r["name"]} <span style="font-size:14px;color:#666">{r["symbol"]}</span></h3>'
                    f'<span style="font-size:16px;font-weight:bold;color:#333">${r["price"]}</span>'
                    f'</div>'
                    f'<div style="font-size:14px;line-height:1.8;color:#333">{prediction}</div>'
                    f'</div>'
                )
                # 股票之间添加分割线（除了最后一个）
                if i < len(results) - 1:
                    html_parts.append(f'<hr style="border:none;border-top:1px dashed #ccc;margin:20px 0">')

            html_parts.append(
                f'<p style="color:#999;font-size:11px;text-align:center;margin-top:24px;padding-top:16px;border-top:1px solid #eee">'
                f'⚠️ 以上预测由豆包AI生成，仅供参考，不构成投资建议</p></div>'
            )

            full_html = "\n".join(html_parts)

            # 发送飞书
            if feishu_app_id and feishu_app_secret:
                send_notification(config, f"🤖 AI走势预测汇总 - {date_str}", full_html)
                self._respond_json(200, {"message": f"AI预测汇总已生成并发送飞书（{len(results)}只股票）"})
            else:
                self._respond_json(500, {"error": "请先配置飞书 App ID 和 App Secret"})

        except Exception as e:
            self._respond_json(500, {"error": str(e)})

    def _api_predict(self):
        """手动触发单只股票的 AI 走势预测"""
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
        except Exception:
            self._respond_json(400, {"error": "无效的JSON"})
            return
        symbol = data.get("symbol", "")
        if not symbol:
            self._respond_json(400, {"error": "缺少 symbol"})
            return
        # 查找股票配置
        stocks = self.monitor.get_stocks_config()
        stock_cfg = next((s for s in stocks if s["symbol"] == symbol), None)
        if not stock_cfg:
            self._respond_json(404, {"error": f"未找到 {symbol}"})
            return
        name = stock_cfg.get("name", symbol)
        market = stock_cfg.get("market", "US")
        price = self.monitor.stock_status.get(symbol, {}).get("price", 0)
        price_lower = stock_cfg.get("price_lower", 0)
        price_upper = stock_cfg.get("price_upper", 0)
        # 调用豆包预测
        success, text = predict_stock_trend(symbol, name, market, price, price_lower, price_upper)
        if success:
            # 推送到飞书
            try:
                config = self.monitor.config
                feishu_app_id = config.get("feishu_app_id", "")
                feishu_app_secret = config.get("feishu_app_secret", "")
                if feishu_app_id and feishu_app_secret:
                    html = f"""
                    <h3>🤖 AI走势预测 - {name} ({symbol})</h3>
                    <p><b>当前价格：</b>${price}</p>
                    <p><b>监控区间：</b>${price_lower} ~ ${price_upper}</p>
                    <hr>
                    <p style="white-space:pre-wrap">{text}</p>
                    """
                    send_notification(config, f"🤖 {name} AI走势预测", html)
            except Exception:
                pass
            self._respond_json(200, {"prediction": text, "symbol": symbol, "name": name})
        else:
            self._respond_json(500, {"error": text})

    def _api_add(self):
        """添加新股票"""
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            symbol = data.get("symbol", "").strip().upper()
            if not symbol:
                self._respond_json(400, {"error": "请输入股票代码"})
                return
            ok, msg = self.monitor.add_stock(
                symbol,
                name=data.get("name"),
                market=data.get("market"),
                price_upper=data.get("price_upper"),
                price_lower=data.get("price_lower"),
            )
            if ok:
                self._respond_json(200, {"message": msg})
            else:
                self._respond_json(400, {"error": msg})
        except Exception as e:
            self._respond_json(500, {"error": str(e)})

    def _api_remove(self):
        """移除股票"""
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            symbol = data.get("symbol", "").strip().upper()
            if not symbol:
                self._respond_json(400, {"error": "缺少 symbol"})
                return
            ok, msg = self.monitor.remove_stock(symbol)
            if ok:
                self._respond_json(200, {"message": msg})
            else:
                self._respond_json(400, {"error": msg})
        except Exception as e:
            self._respond_json(500, {"error": str(e)})

    def _respond(self, code, text):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(text.encode())

    def _respond_json(self, code, data):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _build_html(self):
        """构建控制台 HTML 页面（移动端适配）"""
        return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Stock Monitor 控制台</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f5f7fa; color: #333; padding: 16px; }
.header { text-align: center; padding: 20px 0; }
.header h1 { font-size: 22px; color: #1a73e8; }
.header p { color: #666; font-size: 13px; margin-top: 6px; }
.card { background: #fff; border-radius: 12px; padding: 16px; margin-bottom: 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.08); }
.card h3 { font-size: 16px; margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center; }
.stock-name { font-weight: 600; }
.stock-price { font-size: 28px; font-weight: 700; margin: 8px 0; }
.stock-meta { font-size: 12px; color: #999; margin-bottom: 12px; }
.alert-active { color: #d93025; }
.alert-normal { color: #1e8e3e; }
.range-bar { height: 8px; background: #e8eaed; border-radius: 4px; position: relative; margin: 12px 0; }
.range-fill { height: 100%; background: linear-gradient(90deg, #d93025, #fbbc04, #1e8e3e); border-radius: 4px; }
.range-labels { display: flex; justify-content: space-between; font-size: 11px; color: #999; }
.form-row { display: flex; gap: 10px; margin-top: 10px; }
.form-group { flex: 1; }
.form-group label { display: block; font-size: 12px; color: #666; margin-bottom: 4px; }
.form-group input { width: 100%; padding: 8px 10px; border: 1px solid #ddd; border-radius: 6px; font-size: 14px; }
.btn { padding: 8px 16px; border: none; border-radius: 6px; font-size: 14px; cursor: pointer; }
.btn-primary { background: #1a73e8; color: #fff; }
.btn-primary:active { background: #1557b0; }
.btn-danger { background: #d93025; color: #fff; font-size: 12px; padding: 4px 10px; }
.toggle { position: relative; width: 44px; height: 24px; }
.toggle input { opacity: 0; width: 0; height: 0; }
.toggle .slider { position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0; background: #ccc; border-radius: 12px; transition: .3s; }
.toggle .slider:before { content: ""; position: absolute; height: 18px; width: 18px; left: 3px; bottom: 3px; background: #fff; border-radius: 50%; transition: .3s; }
.toggle input:checked + .slider { background: #1a73e8; }
.toggle input:checked + .slider:before { transform: translateX(20px); }
.msg { padding: 8px 12px; border-radius: 6px; font-size: 13px; margin-top: 8px; display: none; }
.msg-ok { background: #e6f4ea; color: #1e8e3e; display: block; }
.msg-err { background: #fce8e6; color: #d93025; display: block; }
.refresh-info { text-align: center; font-size: 12px; color: #999; margin-top: 8px; }
</style>
</head>
<body>
<div class="header">
  <h1>📊 Stock Monitor</h1>
  <p id="updateTime">加载中...</p>
</div>
<div id="stockList"></div>
<div class="card" style="margin-top:8px">
  <h3><span class="stock-name">➕ 添加新股票</span></h3>
  <div style="font-size:12px;color:#666;margin-bottom:10px;line-height:1.8">
    <b>代码格式说明：</b><br>
    🇺🇸 美股：直接输入代码，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">AAPL</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">TSLA</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">HUT</code><br>
    🇭🇰 港股：代码 + .HK，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">0700.HK</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">03968.HK</code><br>
    🇨🇳 A股：代码 + .SS(沪) / .SZ(深)，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">600519.SS</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">000858.SZ</code><br>
    🪙 加密货币：代码 + .CRYPTO，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">BTC.CRYPTO</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">ETH.CRYPTO</code><br>
    🛢️ 大宗商品：代码 + .COMMODITY，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">GOLD.COMMODITY</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">OIL.COMMODITY</code><br>
    <span style="color:#999;font-size:11px">支持: GOLD(黄金) SILVER(白银) OIL(原油) NATURAL_GAS(天然气) COPPER(铜)</span><br>
    <span style="color:#999">名称可不填，系统会自动获取</span>
  </div>
  <div class="form-row">
    <div class="form-group" style="flex:2"><label>股票代码</label><input type="text" placeholder="输入代码，如 AAPL" id="newSymbolInput"></div>
    <div class="form-group" style="flex:1"><label>名称(可选)</label><input type="text" placeholder="如 苹果公司" id="newNameInput"></div>
    <div class="form-group" style="flex:0 0 auto;display:flex;align-items:flex-end">
      <button class="btn btn-primary" onclick="addStock()">添加</button>
    </div>
  </div>
  <div class="msg" id="msg-add"></div>
</div>
<div class="card" style="margin-top:8px">
  <h3><span class="stock-name">⏱️ 监控频率设置</span></h3>
  <p style="font-size:13px;color:#666;margin-bottom:10px">调整后立即生效，无需重启</p>
  <div class="form-row">
    <div class="form-group"><label>检查间隔（秒）</label><input type="number" min="5" step="5" value="15" id="intervalInput" placeholder="如 30 或 300"></div>
    <div class="form-group" style="flex:0 0 auto;display:flex;align-items:flex-end">
      <button class="btn btn-primary" onclick="updateInterval()">保存</button>
    </div>
  </div>
  <div class="msg" id="msg-interval"></div>
</div>
<div class="card" style="margin-top:8px">
  <h3><span class="stock-name">🔌 数据源设置</span></h3>
  <p style="font-size:12px;color:#666;margin-bottom:10px">按市场选择数据源优先级，勾选启用，▲▼ 调整顺序（排在前面的优先使用）</p>
  <div id="sourcePanel"></div>
  <button class="btn btn-primary" onclick="updateAllSources()" style="margin-top:8px">保存所有数据源</button>
  <div class="msg" id="msg-source"></div>
</div>
<div class="card" style="margin-top:8px">
  <h3><span class="stock-name">🌐 代理设置</span></h3>
  <p style="font-size:12px;color:#666;margin-bottom:10px">让 Python 走翻墙代理，解决 Yahoo/yfinance/OKX 等无法访问的问题</p>
  <div class="form-group">
    <label>代理地址</label>
    <input type="text" id="proxyInput" placeholder="http://127.0.0.1:7890" style="width:300px">
  </div>
  <button class="btn btn-primary" onclick="updateProxy()">保存代理</button>
  <div class="msg" id="msg-proxy"></div>
</div>
<div class="card" style="margin-top:8px">
  <h3><span class="stock-name">⏰ 强制监控</span></h3>
  <p style="font-size:12px;color:#666;margin-bottom:10px">点击"开始监控"后立即开始监控（含周末/节假日），到时间后自动恢复</p>
  <div class="form-row">
    <div class="form-group"><label>监控时长（小时）</label><input type="number" min="1" max="48" value="2" id="forceHoursInput" style="width:80px"></div>
    <div class="form-group" style="flex:0 0 auto;display:flex;align-items:flex-end;gap:8px">
      <button class="btn btn-primary" onclick="startForceMonitor()" id="forceStartBtn">开始监控</button>
      <button class="btn btn-danger" onclick="stopForceMonitor()" id="forceStopBtn" style="display:none">停止监控</button>
    </div>
  </div>
  <div id="forceStatus" style="font-size:12px;color:#1e8e3e;margin-top:6px;display:none"></div>
  <div class="msg" id="msg-force"></div>
</div>
<div class="refresh-info">每 30 秒自动刷新 | 手动刷新请下拉</div>
<script>
let stocks = [];

async function load() {
  try {
    const [cfgRes, statusRes] = await Promise.all([
      fetch('/api/config'), fetch('/api/status')
    ]);
    const config = await cfgRes.json();
    const status = await statusRes.json();
    document.getElementById('updateTime').textContent = '最后更新: ' + status.time;
    document.getElementById('intervalInput').value = Math.round((config.interval_minutes || 15) * 60);
    // 加载数据源配置（所有市场）
    renderAllSourcePanels(config);
    // 加载代理配置
    document.getElementById('proxyInput').value = config.proxy || '';
    // 加载强制监控状态
    const forceUntil = config.force_monitor_until || '';
    if (forceUntil) {
      const endTime = new Date(forceUntil);
      const now = new Date();
      if (endTime > now) {
        document.getElementById('forceStartBtn').style.display = 'none';
        document.getElementById('forceStopBtn').style.display = '';
        const remain = Math.ceil((endTime - now) / 60000);
        const hours = Math.floor(remain / 60);
        const mins = remain % 60;
        document.getElementById('forceStatus').style.display = '';
        document.getElementById('forceStatus').textContent = '🟢 强制监控中，剩余 ' + hours + '小时' + mins + '分钟（截止 ' + endTime.toLocaleTimeString() + '）';
      }
    }
    render(config.stocks, status.stocks);
  } catch(e) {
    document.getElementById('stockList').innerHTML = '<div class="card"><p>加载失败，请检查连接</p></div>';
  }
}

function render(config, status) {
  const list = document.getElementById('stockList');
  list.innerHTML = config.map(s => {
    const st = status[s.symbol] || {};
    const price = st.price || '--';
    const source = st.source || '--';
    const time = st.time || '--';
    const isAlert = st.price && ((s.price_upper && st.price > s.price_upper) || (s.price_lower && st.price < s.price_lower));
    const pct = s.price_lower && s.price_upper
      ? Math.min(100, Math.max(0, ((st.price - s.price_lower) / (s.price_upper - s.price_lower)) * 100))
      : 50;

    return '<div class="card" id="card-' + s.symbol + '">' +
      '<h3><span class="stock-name">' + (s.name || s.symbol) + ' (' + s.symbol + ')</span>' +
      '<label class="toggle"><input type="checkbox" ' + (s.enabled !== false ? 'checked' : '') +
      ' onchange="toggleStock(\\'' + s.symbol + '\\', this.checked)"><span class="slider"></span></label>' +
      '<button class="btn btn-danger" onclick="removeStock(\\'' + s.symbol + '\\')" style="margin-left:8px">删除</button>' +
      '<button class="btn" style="font-size:12px;padding:2px 8px;margin-left:6px" onclick="aiPredict(\\'' + s.symbol + '\\')" id="predictBtn-' + s.symbol + '">🤖 AI预测</button>' +
      '</h3>' +
      '<div class="stock-price ' + (isAlert ? 'alert-active' : 'alert-normal') + '">$' + price + '</div>' +
      '<div class="stock-meta">来源: ' + source + ' | 更新: ' + time + '</div>' +
      '<div class="range-bar"><div class="range-fill" style="width:' + pct + '%"></div></div>' +
      '<div class="range-labels"><span>下限 $' + (s.price_lower || '--') + '</span><span>上限 $' + (s.price_upper || '--') + '</span></div>' +
      '<div class="form-row">' +
        '<div class="form-group"><label>价格下限</label><input type="number" step="0.01" value="' + s.price_lower + '" id="lower-' + s.symbol + '"></div>' +
        '<div class="form-group"><label>价格上限</label><input type="number" step="0.01" value="' + s.price_upper + '" id="upper-' + s.symbol + '"></div>' +
        '<div class="form-group" style="flex:0 0 auto;display:flex;align-items:flex-end"><button class="btn btn-primary" onclick="updateStock(\\'' + s.symbol + '\\')">保存</button></div>' +
      '</div>' +
      '<div style="margin-top:8px;display:flex;align-items:center;gap:6px">' +
        '<label style="font-size:12px;color:#666"><input type="checkbox" id="predict-' + s.symbol + '" ' + (s.predict ? 'checked' : '') +
        ' onchange="togglePredict(\\'' + s.symbol + '\\', this.checked)"> 📋 加入每日简报预测</label>' +
      '</div>' +
      '<div id="predictResult-' + s.symbol + '" style="display:none;margin-top:6px;padding:8px;background:#f0f7ff;border-radius:6px;font-size:13px;line-height:1.6;white-space:pre-wrap;max-height:300px;overflow-y:auto"></div>' +
      '<div class="msg" id="msg-' + s.symbol + '"></div>' +
    '</div>';
  }).join('');
}

async function updateStock(symbol) {
  const lower = parseFloat(document.getElementById('lower-' + symbol).value);
  const upper = parseFloat(document.getElementById('upper-' + symbol).value);
  const msgEl = document.getElementById('msg-' + symbol);
  if (lower >= upper) { msgEl.className = 'msg msg-err'; msgEl.textContent = '下限必须小于上限'; return; }
  try {
    const res = await fetch('/api/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol, price_lower: lower, price_upper: upper})
    });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ 已保存'; }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}

async function toggleStock(symbol, enabled) {
  try {
    await fetch('/api/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol, enabled})
    });
  } catch(e) {}
}

async function togglePredict(symbol, checked) {
  try {
    await fetch('/api/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol, predict: checked})
    });
    setTimeout(load, 300);
  } catch(e) {}
}

async function aiPredict(symbol) {
  const btn = document.getElementById('predictBtn-' + symbol);
  const resultEl = document.getElementById('predictResult-' + symbol);
  btn.disabled = true;
  btn.textContent = '🤖 分析中...';
  resultEl.style.display = 'none';
  try {
    const res = await fetch('/api/predict', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol: symbol})
    });
    const data = await res.json();
    if (res.ok) {
      resultEl.textContent = data.prediction;
      resultEl.style.display = 'block';
      btn.textContent = '🤖 重新预测';
    } else {
      alert('❌ ' + (data.error || '预测失败'));
      btn.textContent = '🤖 AI走势预测';
    }
  } catch(e) {
    alert('❌ 网络错误');
    btn.textContent = '🤖 AI走势预测';
  }
  btn.disabled = false;
}

async function triggerBriefing() {
  const btn = document.getElementById('briefingBtn');
  const msgEl = document.getElementById('msg-briefing');
  btn.disabled = true;
  btn.textContent = '生成中...';
  msgEl.className = 'msg'; msgEl.textContent = '';
  try {
    const res = await fetch('/api/briefing', { method: 'POST' });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message; }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ 网络错误'; }
  btn.disabled = false;
  btn.textContent = '生成AI预测汇总';
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 5000);
}

async function addStock() {
  let symbol = document.getElementById('newSymbolInput').value.trim().toUpperCase();
  const name = document.getElementById('newNameInput').value.trim();
  const msgEl = document.getElementById('msg-add');
  if (!symbol) { msgEl.className = 'msg msg-err'; msgEl.textContent = '请输入股票代码'; return; }
  try {
    const res = await fetch('/api/add', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol, name: name || undefined})
    });
    const data = await res.json();
    if (res.ok) {
      msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message;
      document.getElementById('newSymbolInput').value = '';
      document.getElementById('newNameInput').value = '';
      setTimeout(load, 500);
    } else {
      msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败');
    }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 4000);
}

async function removeStock(symbol) {
  if (!confirm('确定要移除 ' + symbol + ' 的监控吗？')) return;
  try {
    const res = await fetch('/api/remove', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol})
    });
    const data = await res.json();
    if (res.ok) { setTimeout(load, 300); }
    else { alert(data.error || '删除失败'); }
  } catch(e) { alert('网络错误'); }
}

async function updateInterval() {
  const seconds = parseInt(document.getElementById('intervalInput').value);
  const msgEl = document.getElementById('msg-interval');
  if (!seconds || seconds < 5) { msgEl.className = 'msg msg-err'; msgEl.textContent = '频率不能小于5秒'; return; }
  const minutes = seconds / 60;
  try {
    const res = await fetch('/api/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({interval_minutes: minutes})
    });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message; }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}

const MARKET_SOURCES = {
  us: {
    label: '🇺🇸 美股', cfgKey: 'us_data_sources',
    items: [
      {key: 'eastmoney_us', label: '东方财富', desc: '国内可访问，支持盘前盘后'},
      {key: 'finnhub', label: 'Finnhub', desc: '免费60次/分钟，数据准确'},
      {key: 'yahoo', label: 'Yahoo Direct', desc: '需翻墙，支持盘后数据'},
      {key: 'yfinance', label: 'yfinance', desc: '需安装 pip3 install yfinance'},
    ]
  },
  hk: {
    label: '🇭🇰 港股', cfgKey: 'hk_data_sources',
    items: [
      {key: 'tencent', label: '腾讯财经', desc: '国内可访问，延迟约15分钟'},
      {key: 'eastmoney_hk', label: '东方财富', desc: '国内可访问，延迟约15分钟'},
      {key: 'yfinance', label: 'yfinance', desc: '需翻墙'},
      {key: 'yahoo', label: 'Yahoo Direct', desc: '需翻墙'},
      {key: 'sina', label: '新浪财经', desc: '国内可访问，延迟约15分钟'},
    ]
  },
  cn: {
    label: '🇨🇳 A股', cfgKey: 'cn_data_sources',
    items: [
      {key: 'sina', label: '新浪财经', desc: '国内可访问，实时'},
      {key: 'yahoo', label: 'Yahoo Direct', desc: '需翻墙'},
      {key: 'yfinance', label: 'yfinance', desc: '需安装 pip3 install yfinance'},
    ]
  },
  crypto: {
    label: '🪙 加密货币', cfgKey: 'crypto_data_sources',
    items: [
      {key: 'gateio', label: 'Gate.io', desc: '国内可访问，实时'},
      {key: 'okx', label: 'OKX', desc: '国内可访问，实时'},
      {key: 'htx', label: 'HTX 火币', desc: '国内可访问，实时'},
      {key: 'binance', label: 'Binance 币安', desc: '国内可访问，实时'},
      {key: 'coingecko', label: 'CoinGecko', desc: '可能需翻墙'},
      {key: 'yfinance', label: 'yfinance', desc: '需安装'},
    ]
  },
  commodity: {
    label: '🛢️ 大宗商品', cfgKey: 'commodity_data_sources',
    items: [
      {key: 'okx_commodity', label: 'OKX合约(黄金白银)', desc: '国内可访问，实时（仅黄金白银）'},
      {key: 'yahoo', label: 'Yahoo Finance', desc: '延迟约15分钟（原油/铜等）'},
      {key: 'yfinance', label: 'yfinance', desc: '需安装'},
    ]
  }
};

// 每个市场的当前排序
const marketOrders = {};

function renderAllSourcePanels(config) {
  const panel = document.getElementById('sourcePanel');
  let html = '';
  for (const [marketId, market] of Object.entries(MARKET_SOURCES)) {
    const active = config[market.cfgKey] || market.items.map(i => i.key);
    marketOrders[marketId] = active.slice();
    html += '<div style="margin-bottom:12px;padding:10px;background:#fafafa;border-radius:8px;border:1px solid #eee">';
    html += '<div style="font-size:14px;font-weight:600;margin-bottom:6px">' + market.label + '</div>';
    html += '<div id="sourceList_' + marketId + '">';
    html += renderMarketSourceList(marketId, market);
    html += '</div></div>';
  }
  panel.innerHTML = html;
}

function renderMarketSourceList(marketId, market) {
  const order = marketOrders[marketId] || [];
  return market.items.map(s => {
    const idx = order.indexOf(s.key);
    const checked = idx >= 0 ? 'checked' : '';
    const disabled = idx < 0 ? 'opacity:0.5' : '';
    const upDisabled = idx <= 0 ? 'opacity:0.3;pointer-events:none' : '';
    const downDisabled = idx < 0 || idx >= order.length - 1 ? 'opacity:0.3;pointer-events:none' : '';
    return '<div style="display:flex;align-items:center;gap:6px;padding:4px 0;border-bottom:1px solid #f0f0f0;font-size:13px;' + disabled + '">' +
      '<label style="flex:1;display:flex;align-items:center;gap:6px;cursor:pointer">' +
      '<input type="checkbox" ' + checked + ' onchange="toggleMarketSource(\\'' + marketId + '\\',\\'' + s.key + '\\',this.checked)">' +
      '<span style="font-weight:500">' + s.label + '</span>' +
      '<span style="font-size:11px;color:#999">' + s.desc + '</span></label>' +
      '<span style="cursor:pointer;color:#1a73e8;' + upDisabled + '" onclick="moveMarketSource(\\'' + marketId + '\\',\\'' + s.key + '\\',-1)">▲</span>' +
      '<span style="cursor:pointer;color:#1a73e8;' + downDisabled + '" onclick="moveMarketSource(\\'' + marketId + '\\',\\'' + s.key + '\\',1)">▼</span>' +
      '</div>';
  }).join('');
}

function toggleMarketSource(marketId, key, checked) {
  const order = marketOrders[marketId];
  if (checked) { order.push(key); } else { marketOrders[marketId] = order.filter(k => k !== key); }
  document.getElementById('sourceList_' + marketId).innerHTML = renderMarketSourceList(marketId, MARKET_SOURCES[marketId]);
}

function moveMarketSource(marketId, key, dir) {
  const order = marketOrders[marketId];
  const idx = order.indexOf(key);
  if (idx < 0) return;
  const newIdx = idx + dir;
  if (newIdx < 0 || newIdx >= order.length) return;
  [order[idx], order[newIdx]] = [order[newIdx], order[idx]];
  document.getElementById('sourceList_' + marketId).innerHTML = renderMarketSourceList(marketId, MARKET_SOURCES[marketId]);
}

async function updateAllSources() {
  const msgEl = document.getElementById('msg-source');
  const body = {};
  let hasAny = false;
  for (const [marketId, market] of Object.entries(MARKET_SOURCES)) {
    const order = marketOrders[marketId] || [];
    if (order.length > 0) { body[market.cfgKey] = order; hasAny = true; }
  }
  if (!hasAny) { msgEl.className = 'msg msg-err'; msgEl.textContent = '请至少为一个市场启用一个数据源'; return; }
  try {
    const res = await fetch('/api/update', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message; }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}

async function updateProxy() {
  const msgEl = document.getElementById('msg-proxy');
  const proxy = document.getElementById('proxyInput').value.trim();
  try {
    const res = await fetch('/api/update', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({proxy: proxy})
    });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message; }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}

async function startForceMonitor() {
  const hours = parseInt(document.getElementById('forceHoursInput').value);
  const msgEl = document.getElementById('msg-force');
  if (!hours || hours < 1 || hours > 48) { msgEl.className = 'msg msg-err'; msgEl.textContent = '时长请输入1-48小时'; return; }
  try {
    const res = await fetch('/api/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({force_monitor_start: true, force_monitor_hours: hours})
    });
    const data = await res.json();
    if (res.ok) {
      msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message;
      setTimeout(load, 500);
    } else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}

async function stopForceMonitor() {
  const msgEl = document.getElementById('msg-force');
  try {
    const res = await fetch('/api/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({force_monitor_start: false})
    });
    const data = await res.json();
    if (res.ok) {
      msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message;
      setTimeout(load, 500);
    } else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}

load();
setInterval(load, 30000);
</script>
</body>
</html>"""


# ==================== 主程序 ====================

def get_local_ip():
    """获取本机局域网 IP"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    print("=" * 55)
    print("  📊 Stock Monitor 多股票监控 v4")
    print("=" * 55)
    print()

    config = load_config()

    # 设置代理
    setup_proxy(config)

    # 显示配置
    stocks = config.get("stocks", [])
    print(f"  监控股票 ({len(stocks)} 只):")
    for s in stocks:
        status = "✅" if s.get("enabled", True) else "⬜"
        print(f"    {status} {s.get('name', s['symbol'])} ({s['symbol']})  "
              f"区间: ${s.get('price_lower', '--')} ~ ${s.get('price_upper', '--')}  "
              f"市场: {s.get('market', 'US')}")
    print()

    # 通知状态
    if config.get("feishu_app_id") and config.get("feishu_app_secret"):
        print("  ✅ 飞书推送已配置（会出声）")
    else:
        print("  ⬜ 飞书推送未配置")
    if config.get("finnhub_api_key"):
        print("  ✅ Finnhub 数据源已配置")
    else:
        print("  ⬜ Finnhub 未配置（推荐注册）")
    print()

    # 创建监控引擎
    monitor = StockMonitor()

    # 启动网页控制台
    port = config.get("web_port", 8088)
    WebHandler.monitor = monitor
    server = HTTPServer(("0.0.0.0", port), WebHandler, bind_and_activate=False)
    server.allow_reuse_address = True
    server.server_bind()
    server.server_activate()
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    local_ip = get_local_ip()
    print(f"  🌐 控制台地址: http://{local_ip}:{port}")
    print(f"     手机请确保与电脑在同一 WiFi 下")
    print()

    # 启动 AI 预测汇总定时调度器
    try:
        briefing_cfg = config.get("briefing", {})
        if briefing_cfg.get("enabled", False):
            morning = briefing_cfg.get("morning_time", "08:00")
            evening = briefing_cfg.get("evening_time", "20:00")

            def _scheduled_briefing():
                """定时执行的 AI 预测汇总"""
                while True:
                    now = datetime.now()
                    target_times = []
                    for t in [morning, evening]:
                        h, m = t.split(":")
                        target_times.append((int(h), int(m)))
                    current = (now.hour, now.minute)
                    # 每分钟检查一次
                    if current in target_times and now.second < 30:
                        print(f"\n  📋 定时触发 AI 预测汇总...")
                        try:
                            # 复用 _api_briefing 的逻辑
                            stocks = monitor.get_stocks_config()
                            status = monitor.stock_status
                            predict_stocks = [s for s in stocks if s.get("enabled", True) and s.get("predict", False)]
                            if predict_stocks:
                                results = []
                                for stock_cfg in predict_stocks:
                                    symbol = stock_cfg["symbol"]
                                    name = stock_cfg.get("name", symbol)
                                    market = stock_cfg.get("market", "US")
                                    price = status.get(symbol, {}).get("price", 0)
                                    price_lower = stock_cfg.get("price_lower", 0)
                                    price_upper = stock_cfg.get("price_upper", 0)
                                    print(f"  🤖 [定时] 分析 {name}({symbol})...")
                                    success, text = predict_stock_trend(symbol, name, market, price, price_lower, price_upper)
                                    if success:
                                        results.append({"name": name, "symbol": symbol, "price": price, "prediction": text})
                                    else:
                                        results.append({"name": name, "symbol": symbol, "price": price, "prediction": f"分析失败"})
                                # 汇总发送飞书
                                if results:
                                    date_str = now.strftime("%Y年%m月%d日")
                                    html_parts = [
                                        f'<div style="font-family:-apple-system,sans-serif;max-width:600px;margin:0 auto;padding:16px;background:#fff">',
                                        f'<h2 style="color:#1a73e8;border-bottom:2px solid #1a73e8;padding-bottom:8px;margin:0 0 8px">🤖 AI走势预测汇总 - {date_str}</h2>',
                                        f'<p style="color:#666;font-size:13px;margin:0 0 16px">定时生成 | 共 {len(results)} 只股票</p>',
                                    ]
                                    for i, r in enumerate(results):
                                        prediction = r["prediction"]
                                        prediction = prediction.replace("【新闻依据】", "<b>📰 新闻依据</b><br>")
                                        prediction = prediction.replace("【走势判断】", "<b>📈 走势判断</b><br>")
                                        prediction = prediction.replace("【目标价位】", "<b>🎯 目标价位</b><br>")
                                        prediction = prediction.replace("【支撑阻力】", "<b>⚖️ 支撑阻力</b><br>")
                                        prediction = prediction.replace("【风险提示】", "<b>⚠️ 风险提示</b><br>")
                                        prediction = prediction.replace("\n", "<br>")
                                        html_parts.append(
                                            f'<div style="margin:16px 0;padding:16px;background:#fff;border-radius:12px;box-shadow:0 2px 8px rgba(0,0,0,0.1);border:1px solid #e0e0e0">'
                                            f'<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;padding-bottom:12px;border-bottom:2px solid #1a73e8">'
                                            f'<h3 style="margin:0;color:#1a73e8;font-size:18px">{r["name"]} <span style="font-size:14px;color:#666">{r["symbol"]}</span></h3>'
                                            f'<span style="font-size:16px;font-weight:bold;color:#333">${r["price"]}</span>'
                                            f'</div>'
                                            f'<div style="font-size:14px;line-height:1.8;color:#333">{prediction}</div>'
                                            f'</div>'
                                        )
                                        if i < len(results) - 1:
                                            html_parts.append(f'<hr style="border:none;border-top:1px dashed #ccc;margin:20px 0">')
                                    html_parts.append('<p style="color:#999;font-size:11px;text-align:center;margin-top:24px;padding-top:16px;border-top:1px solid #eee">⚠️ 豆包AI生成，仅供参考</p></div>')
                                    send_notification(config, f"🤖 AI走势预测汇总 - {date_str}", "\n".join(html_parts))
                                    print(f"  ✅ 定时 AI 预测汇总已发送（{len(results)}只）")
                            else:
                                print("  ⬜ 没有股票开启了预测汇总")
                        except Exception as e:
                            print(f"  ❌ 定时简报失败: {e}")
                    time.sleep(30)  # 每 30 秒检查一次

            t = threading.Thread(target=_scheduled_briefing, daemon=True)
            t.start()
            scheduler = t
            print(f"  🤖 AI预测汇总已启用（定时: {morning} + {evening}）")
        else:
            scheduler = None
            print("  ⬜ AI预测汇总未启用（在 config.json 中配置 briefing.enabled=true）")
    except Exception as e:
        print(f"  ⚠️ AI预测汇总启动失败: {e}")
        scheduler = None
    print()

    print("  按 Ctrl+C 停止监控")
    print("=" * 55)

    try:
        monitor.run()
    except KeyboardInterrupt:
        print("\n\n  👋 监控已停止")
    finally:
        monitor.stop()
        if scheduler:
            scheduler.stop()
        server.shutdown()


if __name__ == "__main__":
    main()
