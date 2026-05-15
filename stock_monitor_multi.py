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
import secrets
import hashlib
from datetime import datetime, timezone, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import socket
import warnings

try:
    import yfinance as yf
    _YFINANCE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.yfinance_cache')
    os.makedirs(_YFINANCE_CACHE_DIR, exist_ok=True)
    yf.set_tz_cache_location(_YFINANCE_CACHE_DIR)
except Exception:
    yf = None
warnings.filterwarnings("ignore", message="Unverified HTTPS request")

try:
    import requests as http_requests
except ImportError:
    print("❌ 缺少 requests，请运行：pip install requests")
    sys.exit(1)

# ======================== 路径配置 ========================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
DOUBAO_PROFILE_DIR = os.path.join(BASE_DIR, ".doubao_profile")
os.makedirs(DOUBAO_PROFILE_DIR, exist_ok=True)

def _get_doubao_profile_dir(username=None):
    if username:
        user_hash = hashlib.sha256(username.encode()).hexdigest()[:8]
        pdir = os.path.join(DOUBAO_PROFILE_DIR, f"user_{user_hash}")
    else:
        pdir = DOUBAO_PROFILE_DIR
    os.makedirs(pdir, exist_ok=True)
    return pdir

# 异步预测任务存储
_predict_tasks = {}
_predict_tasks_lock = threading.Lock()
_task_counter = 0

def _new_task_id():
    global _task_counter
    _task_counter += 1
    return f"task_{int(time.time())}_{_task_counter}"

def _store_task_result(task_id, status, result=None, error=None):
    with _predict_tasks_lock:
        _predict_tasks[task_id] = {
            "status": status,  # pending, running, completed, error
            "result": result,
            "error": error,
            "ts": time.time(),
        }

def _get_task_result(task_id):
    with _predict_tasks_lock:
        return _predict_tasks.get(task_id)

def _cleanup_old_tasks():
    with _predict_tasks_lock:
        now = time.time()
        for tid in list(_predict_tasks.keys()):
            t = _predict_tasks[tid]
            if t.get("ts", 0) < now - 600:
                del _predict_tasks[tid]
# =========================================================

# ==================== 多用户管理 ====================
USERS_DIR = os.path.join(BASE_DIR, "users")
os.makedirs(USERS_DIR, exist_ok=True)
SESSION_TIMEOUT_HOURS = 24

class UserManager:
    """用户管理类"""
    def __init__(self):
        self._lock = threading.Lock()
        self._sessions = {}
    
    def _get_user_file(self, username):
        user_hash = hashlib.sha256(username.encode()).hexdigest()[:16]
        return os.path.join(USERS_DIR, f"{user_hash}.json")
    
    def _get_user_meta_file(self, username):
        user_hash = hashlib.sha256(username.encode()).hexdigest()[:16]
        return os.path.join(USERS_DIR, f"{user_hash}_meta.json")
    
    def _hash_password(self, password):
        salt = secrets.token_hex(16)
        key = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
        return salt, key.hex()
    
    def _verify_password(self, password, salt, stored_hash):
        key = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
        return key.hex() == stored_hash
    
    def register(self, username, password):
        with self._lock:
            if not username or not password:
                return False, "用户名和密码不能为空"
            if len(username) < 3 or len(username) > 32:
                return False, "用户名长度需在3-32字符之间"
            if len(password) < 6:
                return False, "密码长度至少6位"
            meta_file = self._get_user_meta_file(username)
            if os.path.exists(meta_file):
                return False, "用户名已存在"
            salt, hash_hex = self._hash_password(password)
            meta = {"username": username, "salt": salt, "password_hash": hash_hex, "created_at": datetime.now().isoformat()}
            with open(meta_file, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            self._create_default_config(username)
            return True, "注册成功"
    
    def _create_default_config(self, username):
        config_file = self._get_user_file(username)
        default_proxy = "http://192.168.31.12:16780"
        default_config = {
            "interval_minutes": 15, "finnhub_api_key": "", "feishu_app_id": "", "feishu_app_secret": "",
            "dingtalk_webhook": "", "dingtalk_secret": "", "push_channels": ["feishu"],
            "web_port": 8088, "proxy": default_proxy,
            "us_data_sources": ["yfinance", "eastmoney_us", "finnhub", "yahoo"],
            "hk_data_sources": ["yfinance", "tencent", "eastmoney_hk", "yahoo", "sina"],
            "cn_data_sources": ["sina", "yfinance", "yahoo"],
            "crypto_data_sources": ["gateio", "okx", "htx", "binance", "coingecko", "yfinance"],
            "commodity_data_sources": ["yfinance", "okx_commodity", "yahoo"],
            "force_monitor_until": "", "stocks": []
        }
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump(default_config, f, ensure_ascii=False, indent=2)
    
    def login(self, username, password):
        with self._lock:
            if not username or not password:
                return False, "用户名和密码不能为空"
            meta_file = self._get_user_meta_file(username)
            if not os.path.exists(meta_file):
                return False, "用户名或密码错误"
            with open(meta_file, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if not self._verify_password(password, meta["salt"], meta["password_hash"]):
                return False, "用户名或密码错误"
            session_id = secrets.token_hex(32)
            expires = datetime.now() + timedelta(hours=SESSION_TIMEOUT_HOURS)
            self._sessions[session_id] = {"username": username, "expires": expires}
            return True, session_id
    
    def logout(self, session_id):
        with self._lock:
            if session_id in self._sessions:
                del self._sessions[session_id]
            return True
    
    def validate_session(self, session_id):
        if not session_id:
            return None
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            if session["expires"] < datetime.now():
                del self._sessions[session_id]
                return None
            return session["username"]
    
    def parse_cookie(self, cookie_header):
        if not cookie_header:
            return None
        for part in cookie_header.split(';'):
            part = part.strip()
            if part.startswith('session_id='):
                return part[11:]
        return None
    
    def get_session_cookie(self, session_id):
        expires = datetime.now() + timedelta(hours=SESSION_TIMEOUT_HOURS)
        return f"session_id={session_id}; Path=/; Expires={expires.strftime('%a, %d %b %Y %H:%M:%S GMT')}; HttpOnly"
    
    def load_user_config(self, username):
        config_file = self._get_user_file(username)
        if not os.path.exists(config_file):
            self._create_default_config(username)
        with open(config_file, "r", encoding="utf-8") as f:
            return json.load(f)
    
    def save_user_config(self, username, config):
        config_file = self._get_user_file(username)
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
    
    def user_exists(self, username):
        return os.path.exists(self._get_user_meta_file(username))

user_manager = UserManager()
monitors = {}
ADMIN_USERNAME = "admin"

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
    """根据配置设置全局代理（让 requests 和 yfinance 走代理）
    只在代理实际改变时才打印日志，避免重复输出
    """
    proxy = config.get("proxy", "")
    current_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""
    
    if proxy:
        if proxy != current_proxy:
            os.environ["HTTP_PROXY"] = proxy
            os.environ["HTTPS_PROXY"] = proxy
            os.environ["http_proxy"] = proxy
            os.environ["https_proxy"] = proxy
            print(f"  🌐 代理已设置: {proxy}")
    else:
        if current_proxy:
            # 清除可能存在的代理环境变量
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                os.environ.pop(k, None)
            print(f"  🌐 代理已清除")


# ==================== 开盘时间判断 ====================

# 时区定义
_TZ_US_EASTERN = timezone(timedelta(hours=-4))   # EDT (东四区，夏令时)
_TZ_HK = timezone(timedelta(hours=8))              # HKT (东八区)
_TZ_CN = timezone(timedelta(hours=8))              # CST (东八区，与港股同)

# ==================== 节假日计算（算法化，自动适配年份至2050年） ====================
# 美股节假日：基于美国联邦假日规则 + NYSE 惯例算法计算
# A股/港股节假日：基于公历固定日期 + lunardate 农历转换算法计算
# 超过 2050 年将发出警告（节假日计算规则可能发生变更）

_MAX_HOLIDAY_YEAR = 2050

# 尝试导入农历日期转换库
_HAS_LUNARDATE = False
try:
    import lunardate
    _HAS_LUNARDATE = True
except ImportError:
    pass


def _check_holiday_year(year):
    """检查年份是否在算法支持的范围内"""
    if year > _MAX_HOLIDAY_YEAR:
        print(f"  [WARNING] 节假日数据仅支持至 {_MAX_HOLIDAY_YEAR} 年，{year} 年后的休市判断可能不准确")
        return False
    return True


def _get_nth_weekday(year, month, weekday, nth):
    """获取某个月第 nth 个星期 weekday 的日期
    weekday: 0=周一~6=周日, nth: 1-based
    """
    first_day = datetime(year, month, 1)
    days_to_first = (weekday - first_day.weekday()) % 7
    day = 1 + days_to_first + (nth - 1) * 7
    return f"{year:04d}-{month:02d}-{day:02d}"


def _get_last_weekday(year, month, weekday):
    """获取某个月最后一个星期 weekday 的日期"""
    if month == 12:
        last_day = datetime(year, 12, 31)
    else:
        last_day = datetime(year, month + 1, 1) - timedelta(days=1)
    days_back = (last_day.weekday() - weekday) % 7
    day = last_day.day - days_back
    return f"{year:04d}-{month:02d}-{day:02d}"


def _calc_easter(year):
    """计算复活节（Easter Sunday），Anonymous Gregorian 算法"""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime(year, month, day)


def _get_observed_us_holiday(date_str):
    """美股假期补休：周六→周五补休，周日→周一补休"""
    d = datetime.strptime(date_str, "%Y-%m-%d")
    if d.weekday() == 5:
        return (d - timedelta(days=1)).strftime("%Y-%m-%d")
    elif d.weekday() == 6:
        return (d + timedelta(days=1)).strftime("%Y-%m-%d")
    return date_str


def _lunar_to_solar(lunar_year, lunar_month, lunar_day):
    """农历转公历，依赖 lunardate 库"""
    if not _HAS_LUNARDATE:
        raise RuntimeError("lunardate \u5e93\u672a\u5b89\u88c5")
    l = lunardate.LunarDate(lunar_year, lunar_month, lunar_day)
    d = l.toSolarDate()
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


# ==================== 美股节假日计算 ====================

def _get_us_holidays(year):
    """算法化计算美股全年休市日（含补休），支持 2023~{_MAX_HOLIDAY_YEAR}"""
    if not _check_holiday_year(year):
        return set()

    holidays = set()

    holidays.add(_get_observed_us_holiday(f"{year}-01-01"))           # 元旦
    holidays.add(_get_nth_weekday(year, 1, 0, 3))                      # MLK日（1月第3周一）
    holidays.add(_get_nth_weekday(year, 2, 0, 3))                      # 总统日（2月第3周一）

    easter = _calc_easter(year)
    holidays.add((easter - timedelta(days=2)).strftime("%Y-%m-%d"))   # 耶稣受难日

    holidays.add(_get_last_weekday(year, 5, 0))                        # 阵亡将士纪念日（5月最后周一）
    holidays.add(_get_observed_us_holiday(f"{year}-06-19"))           # 六月节（6/19，2021年起）
    holidays.add(_get_observed_us_holiday(f"{year}-07-04"))           # 独立日（7/4）
    holidays.add(_get_nth_weekday(year, 9, 0, 1))                      # 劳动节（9月第1周一）
    holidays.add(_get_nth_weekday(year, 11, 3, 4))                     # 感恩节（11月第4周四）
    holidays.add(_get_observed_us_holiday(f"{year}-12-25"))           # 圣诞节

    return holidays


def _get_us_early_close(year):
    """算法化计算美股提前收盘日（13:00 ET），支持 2023~{_MAX_HOLIDAY_YEAR}"""
    if not _check_holiday_year(year):
        return set()

    early_close = set()

    # 黑色星期五（感恩节次日）
    thanksgiving = _get_nth_weekday(year, 11, 3, 4)
    if thanksgiving:
        t = datetime.strptime(thanksgiving, "%Y-%m-%d") + timedelta(days=1)
        early_close.add(t.strftime("%Y-%m-%d"))

    # 圣诞前夜（仅工作日）
    dec24 = datetime(year, 12, 24)
    if dec24.weekday() < 5:
        early_close.add(f"{year}-12-24")

    return early_close


# ==================== A股节假日计算 ====================

def _get_cn_holidays(year):
    """算法化计算A股全年休市日（农历+公历），支持 2023~{_MAX_HOLIDAY_YEAR}"""
    if not _check_holiday_year(year):
        return set()
    if not _HAS_LUNARDATE:
        print("  [WARNING] 未安装 lunardate 库，无法计算农历节假日，请执行: pip install lunardate")
        return set()

    holidays = set()

    # 元旦：1/1~1/3
    for d in range(1, 4):
        holidays.add(f"{year}-01-{d:02d}")

    # 春节：除夕~初六（除夕 = 正月初一 - 1天）
    lny = _lunar_to_solar(year, 1, 1)
    lny_dt = datetime.strptime(lny, "%Y-%m-%d")
    for i in range(-1, 7):
        holidays.add((lny_dt + timedelta(days=i)).strftime("%Y-%m-%d"))

    # 清明节：4/4~4/6
    for d in range(4, 7):
        holidays.add(f"{year}-04-{d:02d}")

    # 劳动节：5/1~5/5
    for d in range(1, 6):
        holidays.add(f"{year}-05-{d:02d}")

    # 端午节：农历五月初五 ± 1天
    try:
        dbw = _lunar_to_solar(year, 5, 5)
        dbw_dt = datetime.strptime(dbw, "%Y-%m-%d")
        for i in range(-1, 2):
            holidays.add((dbw_dt + timedelta(days=i)).strftime("%Y-%m-%d"))
    except Exception:
        pass

    # 中秋节：农历八月十五 ± 1天
    try:
        maf = _lunar_to_solar(year, 8, 15)
        maf_dt = datetime.strptime(maf, "%Y-%m-%d")
        for i in range(-1, 2):
            holidays.add((maf_dt + timedelta(days=i)).strftime("%Y-%m-%d"))
    except Exception:
        pass

    # 国庆节：10/1~10/7
    for d in range(1, 8):
        holidays.add(f"{year}-10-{d:02d}")

    return holidays


# ==================== 港股节假日计算 ====================

def _get_hk_holidays(year):
    """算法化计算港股全年休市日（农历+公历），支持 2023~{_MAX_HOLIDAY_YEAR}"""
    if not _check_holiday_year(year):
        return set()
    if not _HAS_LUNARDATE:
        print("  [WARNING] 未安装 lunardate 库，无法计算农历节假日，请执行: pip install lunardate")
        return set()

    holidays = set()

    holidays.add(f"{year}-01-01")  # 元旦

    # 农历新年：正月初一~初三
    for d in range(1, 4):
        try:
            holidays.add(_lunar_to_solar(year, 1, d))
        except Exception:
            pass

    # 耶稣受难日 + 翌日 + 复活节星期一
    easter = _calc_easter(year)
    good_friday = easter - timedelta(days=2)
    holidays.add(good_friday.strftime("%Y-%m-%d"))
    holidays.add((good_friday + timedelta(days=1)).strftime("%Y-%m-%d"))
    holidays.add((easter + timedelta(days=1)).strftime("%Y-%m-%d"))

    # 清明节（4/5），若与复活节重叠则跳过
    qm = datetime(year, 4, 5)
    qm_str = qm.strftime("%Y-%m-%d")
    easter_range = {(easter + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(-3, 2)}
    if qm_str not in easter_range:
        if qm.weekday() < 5:
            holidays.add(qm_str)
        elif qm.weekday() == 5:
            holidays.add((qm - timedelta(days=1)).strftime("%Y-%m-%d"))
        else:
            holidays.add((qm + timedelta(days=1)).strftime("%Y-%m-%d"))

    holidays.add(f"{year}-05-01")  # 劳动节

    # 佛诞日（农历四月初八）
    try:
        holidays.add(_lunar_to_solar(year, 4, 8))
    except Exception:
        pass

    # 端午节（农历五月初五）
    try:
        holidays.add(_lunar_to_solar(year, 5, 5))
    except Exception:
        pass

    holidays.add(f"{year}-07-01")  # 香港特区成立纪念日

    # 中秋节翌日（农历八月十六）
    try:
        holidays.add(_lunar_to_solar(year, 8, 16))
    except Exception:
        pass

    holidays.add(f"{year}-10-01")  # 国庆节

    # 重阳节（农历九月初九）
    try:
        holidays.add(_lunar_to_solar(year, 9, 9))
    except Exception:
        pass

    holidays.add(f"{year}-12-25")  # 圣诞节
    holidays.add(f"{year}-12-26")  # 节礼日

    return holidays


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
        if date_str in _get_us_holidays(now_et.year):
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

        if date_str in _get_us_early_close(now_et.year):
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
        if date_str in _get_hk_holidays(now_hk.year):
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
        if date_str in _get_cn_holidays(now_cn.year):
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
    港股代码：Yahoo Finance 不认前导零（02513.HK -> 2513.HK），需自动转换
    """
    yahoo_symbol = _strip_hk_leading_zeros(symbol)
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

        quote_resp = session.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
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
    yfinance 通过环境变量 HTTP_PROXY/HTTPS_PROXY 使用代理，不需要显式传递

    港股代码：Yahoo Finance 不认前导零（02513.HK -> 2513.HK），需自动转换
    """
    if yf is None:
        return None, "yfinance 未安装 (pip3 install yfinance)"
    yf_symbol = _strip_hk_leading_zeros(symbol)
    try:
        ticker = yf.Ticker(yf_symbol)
        # 优先用 1 分钟 K 线（包含盘前盘后）
        hist = ticker.history(period="1d", interval="1m", prepost=True)
        if hist is not None and not hist.empty:
            price = hist["Close"].iloc[-1]
            if price and price > 0:
                # 获取数据时间
                last_time = hist.index[-1]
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
    except Exception as e:
        return None, f"yfinance history失败: {e}"
    # 备用：用 info 获取
    try:
        info = yf.Ticker(yf_symbol).info
        for key in ["currentPrice", "regularMarketPrice", "previousClose"]:
            price = info.get(key)
            if price and price > 0:
                return round(float(price), 4), "yfinance(info)"
    except Exception as e:
        return None, f"yfinance info失败: {e}"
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
    # 东方财富美股 secid 格式: 105.代码（去掉 .US 后缀）
    code = symbol.replace(".US", "").replace(".us", "")
    secid = f"105.{code}"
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
            return fields[0].strip()
        elif market == "HK" and len(fields) > 1:
            name = fields[1].strip()
            # 港股如果返回纯英文名（无中文字符），返回None让yfinance接管
            if name and not re.search(r'[\u4e00-\u9fff]', name):
                return None
            return name
        elif market == "US" and len(fields) > 0:
            return fields[0].strip()
    except Exception:
        pass
    return None


def fetch_stock_name(symbol, market, finnhub_api_key=""):
    """获取股票名称：优先新浪，备用yfinance，美股补充Finnhub"""
    # 1. 优先从新浪缓存获取
    sina_name = get_sina_name(symbol)
    if sina_name:
        return sina_name
    # 2. 港股：用yfinance获取中文名
    if market == "HK" and yf is not None:
        try:
            info = yf.Ticker(_strip_hk_leading_zeros(symbol)).info
            name = info.get("shortName") or info.get("longName") or info.get("symbol", "")
            if name and re.search(r'[\u4e00-\u9fff]', name):
                return name
        except Exception:
            pass
    # 3. 美股：用Finnhub获取公司名
    if market == "US":
        try:
            fname = fetch_finnhub_name(_normalize_symbol(symbol, market), finnhub_api_key)
            if fname:
                return fname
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
    ("yfinance", "yfinance"),
    ("东方财富", "eastmoney_us"),
    ("Finnhub", "finnhub"),
    ("Yahoo Direct", "yahoo"),
]

DATA_SOURCES_CN = [
    ("新浪财经", "sina"),
    ("yfinance", "yfinance"),
    ("Yahoo Direct", "yahoo"),
]

DATA_SOURCES_HK = [
    ("yfinance", "yfinance"),
    ("腾讯财经", "tencent"),
    ("东方财富", "eastmoney_hk"),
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


def _strip_hk_leading_zeros(symbol):
    """去掉港股代码的前导零，兼容 Yahoo Finance / yfinance

    02513.HK -> 2513.HK
    00100.HK -> 100.HK
    1810.HK  -> 1810.HK (无变化)
    IREN.US  -> IREN.US (非港股无变化)
    """
    if ".HK" not in symbol.upper():
        return symbol
    idx = symbol.upper().find(".HK")
    code_part = symbol[:idx]
    suffix = symbol[idx:]
    stripped = code_part.lstrip("0")
    if not stripped:
        stripped = "0"
    return stripped + suffix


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


def get_price(symbol, finnhub_key, market="US", config=None, quick=False):
    """获取股票价格，根据市场智能选择数据源
    quick=True 时跳过重试，用于添加股票时快速获取
    """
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

        # 快速模式：不重试，直接尝试下一个数据源
        if quick:
            print(f"  ⏭️  [{symbol}-{source_name}] {detail}，跳过(快速模式)")
            continue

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

def predict_stock_trend(symbol, name, market, price, price_lower, price_upper, username=None):
    """通过 Selenium 自动访问豆包，获取股票走势预测

    Args:
        symbol: 股票代码
        name: 股票名称
        market: 市场类型
        price: 当前价格
        price_lower: 监控下限
        price_upper: 监控上限
        username: 用户名（用于独立浏览器profile）

    Returns:
        (success: bool, prediction_text: str)
    """
    _PREDICT_TIMEOUT = 180
    try:
        from selenium import webdriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.common.exceptions import TimeoutException, StaleElementReferenceException, WebDriverException
    except ImportError:
        return False, "请安装 selenium: pip3 install selenium"

    prompt = (
        f"请对{name}({symbol})股票进行深度分析，当前价格{price}。"
        f"\n\n【新闻分析】（近一周，重点过去48小时）"
        f"请搜索并列出3-5条影响该股的重大新闻，每条包含："
        f"1. 新闻标题（用[标题](URL)格式提供可点击链接）"
        f"2. 新闻摘要（2-3句话）"
        f"3. 对股价的具体影响分析"
        f"\n\n【未来事件影响】"
        f"请分析以下类型事件对该股的潜在影响："
        f"- 即将召开的重大国际会议（如美联储议息、G20等）"
        f"- 该公司即将发布的重要公告（财报、产品发布等）"
        f"- 中美经贸关系动态"
        f"- 行业重大政策变化"
        f"- 宏观经济数据发布"
        f"每项需说明：事件时间、预期内容、对股价的可能影响方向"
        f"\n\n【走势判断】看涨/看跌/震荡，并说明核心理由"
        f"\n\n【目标价位】未来1-2周目标价区间"
        f"\n\n【支撑阻力】关键支撑位和阻力位及突破意义"
        f"\n\n【风险提示】主要风险因素及应对建议"
        f"\n\n要求："
        f"- 新闻必须有真实可点击链接"
        f"- 分析要深入具体，不要泛泛而谈"
        f"- 字数不限，尽可能详细"
        f"- 不要输出免责声明"
    )

    start_time = time.time()
    profile_dir = _get_doubao_profile_dir(username)

    driver = None
    try:
        chrome_options = Options()
        chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--window-size=1920,1080")
        chrome_options.add_argument(f"--user-data-dir={profile_dir}")
        chrome_options.add_argument("--proxy-server=direct://")
        chrome_options.add_argument(
            "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        chrome_options.page_load_strategy = 'eager'

        driver = webdriver.Chrome(options=chrome_options)
        driver.set_page_load_timeout(30)
        driver.set_script_timeout(30)

        print(f"  🤖 正在连接豆包分析 {name}...")
        try:
            driver.get("https://www.doubao.com/chat/")
        except TimeoutException:
            print(f"  ⚠️ 豆包页面加载超时，尝试继续...")

        body_text = None
        for retry in range(3):
            try:
                wait = WebDriverWait(driver, 10)
                body_el = wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
                body_text = body_el.text
                if body_text:
                    break
            except Exception:
                time.sleep(2)

        if not body_text:
            return False, "豆包页面未能加载，请检查网络"

        login_indicators = ["登录", "登 录", "扫码登录", "手机号登录", "注册账号"]
        login_detected = False
        login_count = sum(1 for ind in login_indicators if ind in body_text)
        if login_count >= 2:
            login_detected = True
        if "请输入手机号" in body_text or "验证码登录" in body_text:
            login_detected = True
        if "下载电脑版" in body_text and "登录" in body_text and len(body_text) < 800:
            login_detected = True

        if login_detected:
            print(f"  ⚠️ 豆包未登录！请先用非 headless 模式登录一次。")
            print(f"  ⚠️ 运行以下命令手动登录：")
            print(f"  ⚠️   python {os.path.abspath(__file__)} --doubao-login")
            print(f"  ⚠️ 登录成功后 Cookie 会保存在 {profile_dir}，后续自动复用")
            return False, "豆包未登录，请先运行 `python stock_monitor_multi.py --doubao-login` 手动登录一次"

        before_text = body_text
        before_len = len(before_text)

        if time.time() - start_time > _PREDICT_TIMEOUT:
            return False, "预测超时（准备阶段过长）"

        input_el = None
        for selector in [
            "div[contenteditable='true']",
            "textarea",
            "div[class*='input'] div[contenteditable='true']",
            "div[class*='chat-input'] div[contenteditable='true']",
            "div[data-testid*='input']",
            "[placeholder*='发消息']",
        ]:
            for retry in range(2):
                try:
                    els = driver.find_elements(By.CSS_SELECTOR, selector)
                    for el in els:
                        try:
                            if el.is_displayed():
                                input_el = el
                                break
                        except StaleElementReferenceException:
                            continue
                    if input_el:
                        break
                except Exception:
                    time.sleep(1)
            if input_el:
                break

        if not input_el:
            return False, "无法找到豆包输入框，豆包可能未登录或页面加载异常"

        for retry in range(3):
            try:
                input_el.click()
                time.sleep(0.3)
                input_el.clear()
                input_el.send_keys(prompt)
                time.sleep(0.5)
                break
            except StaleElementReferenceException:
                input_el = driver.find_element(By.CSS_SELECTOR, "div[contenteditable='true']")
                continue
            except Exception:
                break

        sent = False
        for retry in range(3):
            try:
                input_el.send_keys(Keys.ENTER)
                sent = True
                break
            except Exception:
                time.sleep(0.5)
        if not sent:
            for selector in [
                "button[class*='send']",
                "div[role='button'][class*='icon']",
                "button[aria-label*='发送']",
                "div[class*='send-btn']",
            ]:
                try:
                    btns = driver.find_elements(By.CSS_SELECTOR, selector)
                    for btn in btns:
                        try:
                            if btn.is_displayed():
                                btn.click()
                                sent = True
                                break
                        except Exception:
                            continue
                    if sent:
                        break
                except Exception:
                    continue

        time.sleep(2)
        try:
            all_windows = driver.window_handles
            if len(all_windows) > 1:
                driver.switch_to.window(all_windows[-1])
        except Exception:
            pass

        if time.time() - start_time > _PREDICT_TIMEOUT:
            return False, "预测超时（发送阶段过长）"

        print(f"  🤖 等待豆包回复（可能需要10-60秒）...")
        found_reply = False
        max_wait = min(60, _PREDICT_TIMEOUT - int(time.time() - start_time))
        wait_attempts = max_wait // 3
        for attempt in range(wait_attempts):
            if time.time() - start_time > _PREDICT_TIMEOUT:
                break
            time.sleep(3)
            try:
                current_text = driver.find_element(By.TAG_NAME, "body").text
                current_len = len(current_text)

                has_suggestions = any(kw in current_text for kw in [
                    "如何判断", "有哪些方法", "如何结合",
                    "如何设置", "什么是", "为什么",
                    "投资建议", "市场观点", "技术分析",
                ])

                if has_suggestions and current_len > before_len + 200:
                    found_reply = True
                    print(f"  🤖 检测到豆包回复完成（第{attempt*3}秒）")
                    break

                if current_len > before_len + 500:
                    found_reply = True
                    print(f"  🤖 检测到内容增长（第{attempt*3}秒）")
                    break

            except Exception:
                continue

        if not found_reply:
            print(f"  ⚠️ 未检测到回复完成标志，尝试提取现有内容...")

        time.sleep(2)

        raw_text = None
        for retry in range(3):
            try:
                raw_text = driver.find_element(By.TAG_NAME, "body").text
                if raw_text:
                    break
            except Exception:
                time.sleep(1)

        if not raw_text:
            return False, "无法获取页面内容"

        login_indicators_2 = ["登录", "下载电脑版", "注册账号", "验证码登录"]
        if sum(1 for ind in login_indicators_2 if ind in raw_text) >= 2 and len(raw_text) < 1000:
            print(f"  ⚠️ 回复过程中页面跳转到登录页，豆包会话可能已过期")
            return False, "豆包登录已过期，请重新运行 `python stock_monitor_multi.py --doubao-login` 登录"

        idx = raw_text.find(prompt)
        if idx >= 0:
            after = raw_text[idx + len(prompt):]
        else:
            short_marker = f"分析{name}"
            idx = raw_text.find(short_marker)
            if idx >= 0:
                after = raw_text[idx:]
                lines = after.split("\n")
                for i, line in enumerate(lines):
                    if line.strip().startswith("【") or (len(line.strip()) > 15 and "股票" not in line and "当前价格" not in line):
                        after = "\n".join(lines[i:])
                        break
            else:
                after = raw_text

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

        skip_patterns = [
            "下载豆包", "AI 创作", "发消息", "快速", "PPT 生成",
            "图像生成", "帮我写作", "翻译", "编程", "更多",
            "内容由豆包", "本回答由AI生成", "仅供参考",
            "仔细甄别", "谨慎投资", "体验更强大",
            "豆包 - 字节跳动", "字节跳动旗下", "新对话", "发消息...",
            "分析股票", "当前价格", "请按以下格式", "只输出这5部分内容",
            "→",
            "登录", "下载电脑版", "扫码登录", "手机号登录",
            "关于豆包", "历史对话", "注册账号",
        ]

        clean_lines = []
        for line in after.split("\n"):
            line = line.strip()
            if not line:
                continue
            if any(p in line for p in skip_patterns):
                continue
            if line.endswith("？") or line.endswith("?"):
                if any(kw in line for kw in ["影响", "风险", "策略", "上涨", "下跌", "变化"]):
                    continue
            if len(line) < 5:
                continue
            clean_lines.append(line)

        prediction = "\n".join(clean_lines).strip()

        if prediction and len(prediction) > 100:
            print(f"  🤖 豆包分析完成，提取到 {len(prediction)} 字符")
            return True, prediction
        else:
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


def send_dingtalk(webhook, secret, title, content):
    """钉钉群机器人推送
    
    Args:
        webhook: 钉钉机器人 Webhook 地址
        secret: 加签密钥（可选）
    """
    if not webhook:
        return False
    try:
        import json
        import hmac
        import hashlib
        import base64
        import urllib.parse
        
        # 处理加签
        timestamp = str(int(time.time() * 1000))
        if secret:
            string_to_sign = f"{timestamp}\n{secret}"
            hmac_code = hmac.new(secret.encode('utf-8'), string_to_sign.encode('utf-8'), digestmod=hashlib.sha256).digest()
            sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
            webhook_url = f"{webhook}&timestamp={timestamp}&sign={sign}"
        else:
            webhook_url = webhook
        
        # 将 HTML 转为纯文本（钉钉不支持 HTML）
        text_content = content.replace('<br>', '\n').replace('<p>', '').replace('</p>', '\n')
        text_content = text_content.replace('<b>', '**').replace('</b>', '**')
        text_content = text_content.replace('<h2>', '## ').replace('</h2>', '\n')
        text_content = text_content.replace('<h3>', '### ').replace('</h3>', '\n')
        text_content = text_content.replace('<div>', '').replace('</div>', '')
        text_content = text_content.replace('<span>', '').replace('</span>', '')
        # 移除其他 HTML 标签
        import re
        text_content = re.sub(r'<[^>]+>', '', text_content)
        
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": f"**{title}**\n\n{text_content[:15000]}"  # 钉钉限制约20000字符
            }
        }
        
        headers = {"Content-Type": "application/json; charset=utf-8"}
        resp = http_requests.post(webhook_url, json=payload, headers=headers, timeout=10)
        data = resp.json()
        if data.get("errcode") == 0:
            print("  💬 钉钉推送成功 ✅")
            return True
        else:
            print(f"  💬 钉钉推送失败: {data.get('errmsg', '未知错误')}")
            return False
    except Exception as e:
        print(f"  💬 钉钉推送异常: {e}")
        return False


def send_notification(config, title, content):
    """统一通知入口：飞书 + 钉钉 + 桌面弹窗"""
    # 检查推送渠道设置
    push_channels = config.get("push_channels", ["feishu"])  # 默认飞书
    
    # 飞书（会出声，只需 app_id + app_secret）
    if "feishu" in push_channels:
        feishu_app_id = config.get("feishu_app_id", "")
        feishu_app_secret = config.get("feishu_app_secret", "")
        if feishu_app_id and feishu_app_secret:
            send_feishu(feishu_app_id, feishu_app_secret, title, content)
    
    # 钉钉
    if "dingtalk" in push_channels:
        dingtalk_webhook = config.get("dingtalk_webhook", "")
        dingtalk_secret = config.get("dingtalk_secret", "")
        if dingtalk_webhook:
            send_dingtalk(dingtalk_webhook, dingtalk_secret, title, content)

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


# ==================== 共享价格缓存 ====================

class SharedPriceCache:
    """全局共享价格缓存，所有用户共用，避免重复获取

    - 统一管理所有用户关注的股票价格
    - 默认每 5 分钟刷新一次（可配置）
    - 非交易时段保留最近的有效价格
    """
    _instance = None

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        self.cache = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self.interval_minutes = 5
        self._all_symbols = {}

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        print(f"  🔄 共享价格缓存已启动（每 {self.interval_minutes} 分钟刷新）")

    def stop(self):
        self._stop_event.set()

    def register_symbols(self, symbols_config):
        for s in symbols_config:
            sym = s["symbol"]
            with self._lock:
                self._all_symbols[sym] = s

    def _collect_all_symbols(self):
        all_cfgs = {}
        with self._lock:
            all_cfgs.update(self._all_symbols)
        for username, monitor in monitors.items():
            for s in monitor.get_stocks_config():
                if s.get("enabled", True):
                    all_cfgs[s["symbol"]] = s
        with self._lock:
            for sym, cfg in all_cfgs.items():
                self._all_symbols[sym] = cfg
        return all_cfgs

    def _run(self):
        setup_proxy(load_config())
        while not self._stop_event.is_set():
            try:
                all_cfgs = self._collect_all_symbols()
                if all_cfgs:
                    print(f"\n  {'='*50}")
                    print(f"  🔄 共享价格缓存刷新（{len(all_cfgs)} 只股票）...")
                    for sym, cfg in all_cfgs.items():
                        self._fetch_one(sym, cfg)
                    print(f"  {'='*50}")
            except Exception as e:
                print(f"  ⚠️ 共享价格缓存刷新异常: {e}")
            self._stop_event.wait(timeout=self.interval_minutes * 60)

    def _fetch_one(self, symbol, stock_cfg):
        market = stock_cfg.get("market", "US")
        cached = self.cache.get(symbol)
        force_until = load_config().get("force_monitor_until", "")
        is_open = _is_market_open(market, force_until)

        if not is_open and cached:
            last_time = cached.get("time", "")
            if last_time:
                try:
                    last_dt = datetime.strptime(last_time, "%Y-%m-%d %H:%M:%S")
                    if (datetime.now() - last_dt).total_seconds() < 21600:
                        return
                except Exception:
                    pass

        config = load_config()
        price, source = get_price(symbol, config.get("finnhub_api_key", ""), market, config)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if price is not None:
            with self._lock:
                self.cache[symbol] = {
                    "price": price,
                    "source": source,
                    "time": now,
                    "name": stock_cfg.get("name", symbol),
                    "market": market,
                }
            if not is_open:
                print(f"  [{now}] {symbol}: ${price}  |  非交易时段，缓存已更新  |  来源: {source}")
            else:
                print(f"  [{now}] {symbol}: ${price}  |  来源: {source}")
        elif cached and not is_open:
            print(f"  [{now}] ⏸️ {symbol} ({market}) 非交易时段，获取失败，保留旧缓存")
        else:
            print(f"  [{now}] ⚠️ {symbol} 获取价格失败")

    def get_price(self, symbol):
        with self._lock:
            return self.cache.get(symbol)

    def refresh_now(self):
        all_cfgs = self._collect_all_symbols()
        for sym, cfg in all_cfgs.items():
            self._fetch_one(sym, cfg)


shared_cache = SharedPriceCache()


# ==================== 监控引擎 ====================

class StockMonitor:
    """多股票监控引擎"""
    
    def __init__(self, username=None):
        self.username = username
        if username:
            self.config = user_manager.load_user_config(username)
        else:
            self.config = load_config()
        self.stock_status = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
    
    def reload_config(self):
        """重新加载配置（网页修改后调用）"""
        with self._lock:
            if self.username:
                self.config = user_manager.load_user_config(self.username)
            else:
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
            self._save_config()

    def update_stock_predict(self, symbol, predict):
        """更新某只股票是否参与简报预测"""
        with self._lock:
            for stock in self.config.get("stocks", []):
                if stock["symbol"] == symbol:
                    stock["predict"] = bool(predict)
                    break
            self._save_config()

    def update_interval(self, minutes):
        """更新监控频率（分钟）"""
        with self._lock:
            self.config["interval_minutes"] = minutes
            self._save_config()

    def get_interval(self):
        """获取当前监控频率"""
        with self._lock:
            return self.config.get("interval_minutes", 15)
    
    def _save_config(self):
        """保存配置（根据是否多用户选择保存方式）"""
        if self.username:
            user_manager.save_user_config(self.username, self.config)
        else:
            save_config(self.config)
    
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

            # 获取当前价格，自动设置 ±10% 区间（快速模式，不重试）
            price = None
            if price_upper is None or price_lower is None:
                price, price_source = get_price(symbol, self.config.get("finnhub_api_key", ""), market, self.config, quick=True)
                if price:
                    if price_lower is None:
                        price_lower = round(price * 0.9, 2)
                    if price_upper is None:
                        price_upper = round(price * 1.1, 2)
                else:
                    price_lower = price_lower or 0
                    price_upper = price_upper or 9999

            # 自动获取名称
            auto_name = fetch_stock_name(symbol, market, self.config.get("finnhub_api_key", ""))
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
            self._save_config()

        shared_cache.register_symbols([new_stock])

        if price is not None:
            self.stock_status[symbol] = {
                "price": price,
                "source": price_source or "yfinance",
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "name": final_name,
                "market": market,
            }
            shared_cache.cache[symbol] = self.stock_status[symbol].copy()

        return True, f"{final_name} ({symbol}) 已添加，区间 ${price_lower} ~ ${price_upper}"

    def remove_stock(self, symbol):
        """从监控列表移除股票"""
        with self._lock:
            stocks = self.config.get("stocks", [])
            for i, s in enumerate(stocks):
                if s["symbol"] == symbol:
                    stocks.pop(i)
                    self._save_config()
                    # 清除状态缓存
                    self.stock_status.pop(symbol, None)
                    return True, f"{symbol} 已移除"
            return False, f"{symbol} 不存在"

    def check_single(self, stock_cfg):
        """检查单只股票（从共享缓存读取价格，触发告警）"""
        symbol = stock_cfg["symbol"]
        if not stock_cfg.get("enabled", True):
            return

        market = stock_cfg.get("market", "US")

        cached = shared_cache.get_price(symbol)
        if not cached:
            return

        price = cached.get("price")
        source = cached.get("source", "")
        if price is None:
            return

        self.stock_status[symbol] = cached.copy()

        force_until = self.config.get("force_monitor_until", "")
        is_open = _is_market_open(market, force_until)

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if not is_open:
            return

        alerts = []
        upper = stock_cfg.get("price_upper")
        lower = stock_cfg.get("price_lower")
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
        """执行一轮告警检查（从共享缓存读取价格）"""
        stocks = self.get_stocks_config()
        for stock in stocks:
            self.check_single(stock)

    def run(self):
        """主监控循环（仅检查告警，价格由 SharedPriceCache 统一获取）"""
        shared_cache.register_symbols(self.get_stocks_config())

        interval = self.get_interval()
        print(f"  ⏱️  [{self.username or '默认'}] 每 {interval} 分钟检查告警")

        while not self._stop_event.is_set():
            self.run_once()
            interval = self.get_interval()
            self._stop_event.wait(timeout=interval * 60)

    def stop(self):
        self._stop_event.set()


# ==================== 股票搜索 ====================

def search_stock_by_name(keyword):
    """通过东方财富 API 搜索股票名称/代码
    
    Returns:
        list of dict: [{"symbol": "0700.HK", "name": "腾讯控股", "market": "HK", "code": "00700"}, ...]
    """
    import urllib.parse
    results = []
    keyword = keyword.strip()
    if not keyword:
        return results
    
    # 东方财富搜索API（支持中文、拼音、代码搜索）
    try:
        encoded_keyword = urllib.parse.quote(keyword)
        url = f"http://searchapi.eastmoney.com/api/suggest/get?input={encoded_keyword}&type=14&count=20"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if "QuotationCodeTable" in data and "Data" in data["QuotationCodeTable"]:
                for item in data["QuotationCodeTable"]["Data"]:
                    code = item.get("Code", "")
                    name = item.get("Name", "")
                    classify = item.get("Classify", "")
                    security_type = item.get("SecurityType", "")
                    mkt_num = item.get("MktNum", "")
                    
                    if not code or not name:
                        continue
                    
                    # 转换为标准格式
                    symbol, market = _convert_eastmoney_code(code, classify, security_type, mkt_num)
                    if symbol and market:
                        results.append({
                            "symbol": symbol,
                            "name": name,
                            "market": market,
                            "code": code,
                            "type": classify,
                        })
    except Exception as e:
        print(f"  ⚠️ 搜索股票失败: {e}")
    
    return results


def _convert_eastmoney_code(code, classify, security_type, mkt_num=""):
    """将东方财富搜索结果代码转换为标准格式
    
    实际 API 返回的 classify 值: AStock/UsStock/HK/Index/BK 等
    mkt_num: 1=A股, 105/106/107=美股, 116=港股
    security_type: 1=A股, 5=港股, 19=港股, 7/20=美股
    """
    try:
        # 优先用 mkt_num 判断市场（最可靠）
        if mkt_num in ("105", "106", "107"):
            return code + ".US", "US"
        elif mkt_num == "116":
            return code + ".HK", "HK"
        elif mkt_num == "1":
            # A股：根据代码区分沪/深
            if code.startswith("6"):
                return code + ".SS", "CN"
            else:
                return code + ".SZ", "CN"
        
        # 备用：用 classify 判断
        if classify in ("SH", "SZ"):
            suffix = ".SS" if classify == "SH" else ".SZ"
            return code + suffix, "CN"
        elif classify == "HK":
            return code + ".HK", "HK"
        elif classify in ("US", "UsStock"):
            return code + ".US", "US"
        elif classify == "AStock":
            if code.startswith("6"):
                return code + ".SS", "CN"
            else:
                return code + ".SZ", "CN"
        
        # 备用：用 security_type 判断
        if security_type in ("1",):
            if code.startswith("6"):
                return code + ".SS", "CN"
            else:
                return code + ".SZ", "CN"
        elif security_type in ("5", "19"):
            return code + ".HK", "HK"
        elif security_type in ("7", "20", "30"):
            return code + ".US", "US"
    except Exception:
        pass
    return None, None


# ==================== 网页控制台 ====================

LOGIN_PAGE_HTML = '''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Stock Monitor 登录</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); min-height: 100vh; display: flex; align-items: center; justify-content: center; }
.login-card { background: #fff; border-radius: 16px; padding: 40px; width: 90%; max-width: 400px; box-shadow: 0 10px 40px rgba(0,0,0,0.2); }
.login-card h1 { text-align: center; color: #333; margin-bottom: 8px; font-size: 24px; }
.login-card p { text-align: center; color: #666; margin-bottom: 24px; font-size: 14px; }
.tabs { display: flex; margin-bottom: 24px; border-bottom: 2px solid #eee; }
.tab { flex: 1; padding: 12px; text-align: center; cursor: pointer; color: #666; font-weight: 500; border-bottom: 2px solid transparent; margin-bottom: -2px; }
.tab.active { color: #1a73e8; border-bottom-color: #1a73e8; }
.tab-content { display: none; }
.tab-content.active { display: block; }
.form-group { margin-bottom: 16px; }
.form-group label { display: block; font-size: 13px; color: #666; margin-bottom: 6px; }
.form-group input { width: 100%; padding: 12px; border: 1px solid #ddd; border-radius: 8px; font-size: 15px; }
.form-group input:focus { outline: none; border-color: #1a73e8; }
.btn { width: 100%; padding: 14px; border: none; border-radius: 8px; font-size: 16px; cursor: pointer; margin-top: 8px; }
.btn-primary { background: #1a73e8; color: #fff; }
.btn-primary:hover { background: #1557b0; }
.msg { padding: 10px; border-radius: 6px; margin-top: 12px; font-size: 13px; text-align: center; display: none; }
.msg-ok { background: #e6f4ea; color: #1e8e3e; display: block; }
.msg-err { background: #fce8e6; color: #d93025; display: block; }
</style>
</head>
<body>
<div class="login-card">
  <h1>📊 Stock Monitor</h1>
  <p>多用户股票监控系统</p>
  <div class="tabs">
    <div class="tab active" onclick="switchTab('login')">登录</div>
    <div class="tab" onclick="switchTab('register')">注册</div>
  </div>
  <div id="login-tab" class="tab-content active">
    <div class="form-group"><label>用户名</label><input type="text" id="login-username" placeholder="请输入用户名"></div>
    <div class="form-group"><label>密码</label><input type="password" id="login-password" placeholder="请输入密码"></div>
    <button class="btn btn-primary" onclick="doLogin()">登录</button>
    <div class="msg" id="login-msg"></div>
  </div>
  <div id="register-tab" class="tab-content">
    <div class="form-group"><label>用户名</label><input type="text" id="reg-username" placeholder="3-32个字符"></div>
    <div class="form-group"><label>密码</label><input type="password" id="reg-password" placeholder="至少6位"></div>
    <div class="form-group"><label>确认密码</label><input type="password" id="reg-password2" placeholder="再次输入密码"></div>
    <button class="btn btn-primary" onclick="doRegister()">注册</button>
    <div class="msg" id="reg-msg"></div>
  </div>
</div>
<script>
function switchTab(tab) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.tab-content').forEach(t => t.classList.remove('active'));
  event.target.classList.add('active');
  document.getElementById(tab + '-tab').classList.add('active');
}
async function doLogin() {
  const username = document.getElementById('login-username').value.trim();
  const password = document.getElementById('login-password').value;
  const msgEl = document.getElementById('login-msg');
  if (!username || !password) { msgEl.className = 'msg msg-err'; msgEl.textContent = '请输入用户名和密码'; return; }
  try {
    const res = await fetch('/api/login', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({username, password}) });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '登录成功'; setTimeout(() => window.location.href = '/', 500); }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = data.error || '登录失败'; }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
}
async function doRegister() {
  const username = document.getElementById('reg-username').value.trim();
  const password = document.getElementById('reg-password').value;
  const password2 = document.getElementById('reg-password2').value;
  const msgEl = document.getElementById('reg-msg');
  if (!username || !password) { msgEl.className = 'msg msg-err'; msgEl.textContent = '请输入用户名和密码'; return; }
  if (password !== password2) { msgEl.className = 'msg msg-err'; msgEl.textContent = '两次密码不一致'; return; }
  try {
    const res = await fetch('/api/register', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({username, password}) });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '注册成功，请登录'; setTimeout(() => switchTab('login'), 1000); }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = data.error || '注册失败'; }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
}
document.getElementById('login-password').addEventListener('keypress', e => { if (e.key === 'Enter') doLogin(); });
</script>
</body>
</html>'''

class WebHandler(BaseHTTPRequestHandler):
    """网页控制台 HTTP 处理器"""

    monitor = None  # 由主程序注入

    def log_message(self, format, *args):
        """抑制 HTTP 日志"""
        pass
    
    def _get_current_user(self):
        cookie_header = self.headers.get('Cookie', '')
        session_id = user_manager.parse_cookie(cookie_header)
        return user_manager.validate_session(session_id)
    
    def _require_auth(self):
        username = self._get_current_user()
        if not username:
            self._respond_json(401, {"error": "未登录", "redirect": "/login"})
            return None, True
        return username, False
    
    def _send_cookie(self, session_id):
        cookie = user_manager.get_session_cookie(session_id)
        self.send_header('Set-Cookie', cookie)

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/login":
                self._serve_login_page()
            elif path == "/logout":
                self._serve_logout()
            elif path == "/" or path == "/index.html":
                username = self._get_current_user()
                if not username:
                    self.send_response(302)
                    self.send_header('Location', '/login')
                    self.end_headers()
                    return
                self._serve_main_page(username)
            elif path == "/api/status":
                self._api_status()
            elif path == "/api/refresh":
                self._api_refresh()
            elif path == "/api/config":
                self._api_config()
            elif path == "/api/search_stock":
                self._api_search_stock()
            elif path == "/api/predict_status":
                self._api_predict_status()
            else:
                self._respond(404, "Not Found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print(f"Error in do_GET: {e}")

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/login":
                self._api_login()
            elif parsed.path == "/api/register":
                self._api_register()
            elif parsed.path == "/api/logout":
                self._api_logout()
            elif parsed.path == "/api/update":
                self._api_update()
            elif parsed.path == "/api/add":
                self._api_add()
            elif parsed.path == "/api/remove":
                self._api_remove()
            elif parsed.path == "/api/briefing":
                self._api_briefing()
            elif parsed.path == "/api/predict":
                self._api_predict()
            elif parsed.path == "/api/test_feishu":
                self._api_test_feishu()
            elif parsed.path == "/api/test_dingtalk":
                self._api_test_dingtalk()
            elif parsed.path == "/api/search_stock":
                self._api_search_stock()
            else:
                self._respond(404, "Not Found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print(f"Error in do_POST: {e}")
    
    def _serve_login_page(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(LOGIN_PAGE_HTML.encode("utf-8"))
    
    def _serve_logout(self):
        cookie_header = self.headers.get('Cookie', '')
        session_id = user_manager.parse_cookie(cookie_header)
        if session_id:
            user_manager.logout(session_id)
        self.send_response(302)
        self.send_header('Location', '/login')
        self.end_headers()
    
    def _serve_main_page(self, username):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        html = MAIN_PAGE_HTML.replace("{{USERNAME}}", username).replace("{{IS_ADMIN}}", "true" if username == ADMIN_USERNAME else "false")
        self.wfile.write(html.encode("utf-8"))
    
    def _api_login(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            username = data.get("username", "").strip()
            password = data.get("password", "")
            success, result = user_manager.login(username, password)
            if success:
                self.send_response(200)
                self._send_cookie(result)
                self.end_headers()
                self.wfile.write(json.dumps({"message": "登录成功"}).encode("utf-8"))
            else:
                self._respond_json(401, {"error": result})
        except Exception as e:
            self._respond_json(500, {"error": str(e)})
    
    def _api_register(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            username = data.get("username", "").strip()
            password = data.get("password", "")
            success, msg = user_manager.register(username, password)
            if success:
                self._respond_json(200, {"message": msg})
            else:
                self._respond_json(400, {"error": msg})
        except Exception as e:
            self._respond_json(500, {"error": str(e)})
    
    def _api_logout(self):
        cookie_header = self.headers.get('Cookie', '')
        session_id = user_manager.parse_cookie(cookie_header)
        if session_id:
            user_manager.logout(session_id)
        self._respond_json(200, {"message": "已退出"})

    def _serve_html(self):
        """返回控制台页面（已废弃，使用 _serve_main_page）"""
        username = self._get_current_user()
        if not username:
            self.send_response(302)
            self.send_header('Location', '/login')
            self.end_headers()
            return
        self._serve_main_page(username)

    def _get_or_create_monitor(self, username):
        """获取或创建用户的 monitor 实例，首次创建时启动监控线程"""
        monitor = monitors.get(username)
        if not monitor:
            monitor = StockMonitor(username)
            monitors[username] = monitor
            # 启动监控线程
            t = threading.Thread(target=monitor.run, daemon=True)
            t.start()
        return monitor

    def _api_status(self):
        """返回所有股票的实时状态（从共享缓存读取）"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        for s in monitor.get_stocks_config():
            sym = s["symbol"]
            cached = shared_cache.get_price(sym)
            if cached:
                monitor.stock_status[sym] = cached.copy()
        status = monitor.stock_status.copy()
        self._respond_json(200, {"stocks": status, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})

    def _api_refresh(self):
        """立即刷新所有股票价格（触发共享缓存刷新）"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        shared_cache.register_symbols(monitor.get_stocks_config())
        def bg_refresh():
            shared_cache.refresh_now()
            for s in monitor.get_stocks_config():
                sym = s["symbol"]
                cached = shared_cache.get_price(sym)
                if cached:
                    monitor.stock_status[sym] = cached.copy()
        threading.Thread(target=bg_refresh, daemon=True).start()
        status = monitor.stock_status.copy()
        self._respond_json(200, {"stocks": status, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "refreshing": True})

    def _api_config(self):
        """返回当前配置"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        stocks = monitor.get_stocks_config()
        interval = monitor.get_interval()
        config = monitor.config
        self._respond_json(200, {
            "username": username,
            "is_admin": username == ADMIN_USERNAME,
            "stocks": stocks,
            "interval_minutes": interval,
            "us_data_sources": config.get("us_data_sources", ["eastmoney_us", "finnhub", "yahoo", "yfinance"]),
            "hk_data_sources": config.get("hk_data_sources", ["yfinance", "tencent", "eastmoney_hk", "yahoo", "sina"]),
            "cn_data_sources": config.get("cn_data_sources", ["sina", "yahoo", "yfinance"]),
            "crypto_data_sources": config.get("crypto_data_sources", ["gateio", "okx", "htx", "binance", "coingecko", "yfinance"]),
            "commodity_data_sources": config.get("commodity_data_sources", ["okx_commodity", "yahoo", "yfinance"]),
            "proxy": config.get("proxy", ""),
            "force_monitor_until": config.get("force_monitor_until", ""),
            "feishu_app_id": config.get("feishu_app_id", ""),
            "feishu_app_secret": config.get("feishu_app_secret", ""),
            "dingtalk_webhook": config.get("dingtalk_webhook", ""),
            "dingtalk_secret": config.get("dingtalk_secret", ""),
            "push_channels": config.get("push_channels", ["feishu"]),
        })

    def _api_update(self):
        """更新配置（股票阈值 或 监控频率）"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        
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
                monitor.update_interval(minutes)
                self._respond_json(200, {"message": f"监控频率已更新为 {minutes} 分钟"})
                return

            # 支持修改数据源优先级（所有市场）
            _VALID_SOURCES = {
                "us_data_sources": ("finnhub", "yahoo", "yfinance", "eastmoney_us"),
                "hk_data_sources": ("yfinance", "tencent", "yahoo", "sina", "eastmoney_hk"),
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
                    monitor.config[cfg_key] = valid
                    saved_any = True
            if saved_any:
                monitor._save_config()
                self._respond_json(200, {"message": "数据源优先级已更新"})
                return

            # 支持修改代理设置
            if "proxy" in data:
                monitor.config["proxy"] = data["proxy"]
                setup_proxy(monitor.config)
                monitor._save_config()
                proxy_val = data["proxy"] or "无"
                self._respond_json(200, {"message": f"代理已更新: {proxy_val}"})
                return

            # 支持修改飞书配置
            if "feishu_app_id" in data:
                monitor.config["feishu_app_id"] = data["feishu_app_id"]
            if "feishu_app_secret" in data:
                monitor.config["feishu_app_secret"] = data["feishu_app_secret"]
            if "feishu_app_id" in data or "feishu_app_secret" in data:
                monitor._save_config()
                self._respond_json(200, {"message": "飞书配置已保存"})
                return

            # 支持修改钉钉配置
            if "dingtalk_webhook" in data:
                monitor.config["dingtalk_webhook"] = data["dingtalk_webhook"]
            if "dingtalk_secret" in data:
                monitor.config["dingtalk_secret"] = data["dingtalk_secret"]
            if "dingtalk_webhook" in data or "dingtalk_secret" in data:
                monitor._save_config()
                self._respond_json(200, {"message": "钉钉配置已保存"})
                return

            # 支持修改推送渠道
            if "push_channels" in data:
                monitor.config["push_channels"] = data["push_channels"]
                monitor._save_config()
                channels_str = ", ".join(data["push_channels"])
                self._respond_json(200, {"message": f"推送渠道已更新: {channels_str}"})
                return

            # 支持强制监控（开始/停止）
            if "force_monitor_start" in data:
                if data["force_monitor_start"]:
                    hours = data.get("force_monitor_hours", 2)
                    from datetime import timedelta
                    end_time = datetime.now() + timedelta(hours=float(hours))
                    monitor.config["force_monitor_until"] = end_time.strftime("%Y-%m-%dT%H:%M:%S")
                    monitor._save_config()
                    self._respond_json(200, {"message": f"强制监控已开启，将持续 {hours} 小时至 {end_time.strftime('%H:%M')}"})
                else:
                    monitor.config["force_monitor_until"] = ""
                    monitor._save_config()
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

            monitor.update_stock_threshold(symbol, price_upper, price_lower, enabled)
            # 支持修改 predict 字段
            if "predict" in data:
                monitor.update_stock_predict(symbol, data["predict"])
            self._respond_json(200, {"message": f"{symbol} 已更新"})
        except Exception as e:
            self._respond_json(500, {"error": str(e)})

    def _api_briefing(self):
        """生成 AI 预测汇总简报（异步）"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        
        try:
            config = monitor.config
            feishu_app_id = config.get("feishu_app_id", "")
            feishu_app_secret = config.get("feishu_app_secret", "")
            stocks = monitor.get_stocks_config()
            for s in stocks:
                sym = s["symbol"]
                cached = shared_cache.get_price(sym)
                if cached:
                    monitor.stock_status[sym] = cached.copy()
            status = monitor.stock_status

            predict_stocks = [s for s in stocks if s.get("enabled", True) and s.get("predict", False)]
            if not predict_stocks:
                self._respond_json(500, {"error": "没有股票开启了简报预测"})
                return

            task_id = _new_task_id()
            _store_task_result(task_id, "pending", result={"progress": 0, "total": len(predict_stocks), "results": []})

            def _run_briefing():
                _store_task_result(task_id, "running")
                results = []
                for idx, stock_cfg in enumerate(predict_stocks):
                    symbol = stock_cfg["symbol"]
                    name = stock_cfg.get("name", symbol)
                    market = stock_cfg.get("market", "US")
                    price = status.get(symbol, {}).get("price", 0)
                    price_lower = stock_cfg.get("price_lower", 0)
                    price_upper = stock_cfg.get("price_upper", 0)

                    print(f"  🤖 正在分析 {name}({symbol})...")
                    success, text = predict_stock_trend(symbol, name, market, price, price_lower, price_upper, username=username)
                    if success:
                        results.append({"name": name, "symbol": symbol, "price": price, "prediction": text})
                        print(f"  ✅ {name} 分析完成")
                    else:
                        results.append({"name": name, "symbol": symbol, "price": price, "prediction": f"分析失败: {text}"})
                        print(f"  ❌ {name} 分析失败: {text}")
                    _store_task_result(task_id, "running", result={"progress": idx+1, "total": len(predict_stocks), "results": results})

                now = datetime.now().strftime("%Y-%m-%d %H:%M")
                date_str = datetime.now().strftime("%Y年%m月%d日")

                html_parts = [
                    f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif;max-width:600px;margin:0 auto;padding:16px;background:#fff">',
                    f'<h2 style="color:#1a73e8;border-bottom:2px solid #1a73e8;padding-bottom:8px;margin:0 0 8px">🤖 AI走势预测汇总 - {date_str}</h2>',
                    f'<p style="color:#666;font-size:13px;margin:0 0 16px">生成时间: {now} | 共 {len(results)} 只股票 | 数据来源: 豆包AI</p>',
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

                html_parts.append(
                    f'<p style="color:#999;font-size:11px;text-align:center;margin-top:24px;padding-top:16px;border-top:1px solid #eee">'
                    f'⚠️ 以上预测由豆包AI生成，仅供参考，不构成投资建议</p></div>'
                )

                full_html = "\n".join(html_parts)

                feishu_sent = False
                if feishu_app_id and feishu_app_secret:
                    try:
                        send_notification(config, f"🤖 AI走势预测汇总 - {date_str}", full_html)
                        feishu_sent = True
                    except Exception as e:
                        print(f"  📱 飞书推送异常: {e}")

                success_count = sum(1 for r in results if not r["prediction"].startswith("分析失败"))
                msg = f"AI预测汇总已生成（{success_count}/{len(results)}只成功）"
                if not feishu_app_id or not feishu_app_secret:
                    msg += "，飞书未配置，请先在设置中填写飞书 App ID 和 App Secret"
                elif not feishu_sent:
                    msg += "，飞书推送失败"
                else:
                    msg += "，已发送飞书"
                _store_task_result(task_id, "completed", result={"message": msg, "results": results})

            t = threading.Thread(target=_run_briefing, daemon=True)
            t.start()

            self._respond_json(200, {"task_id": task_id, "message": "简报生成已启动，请稍候..."})
        except Exception as e:
            self._respond_json(500, {"error": str(e)})

    def _api_predict(self):
        """手动触发单只股票的 AI 走势预测（异步）"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        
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
        stocks = monitor.get_stocks_config()
        stock_cfg = next((s for s in stocks if s["symbol"] == symbol), None)
        if not stock_cfg:
            self._respond_json(404, {"error": f"未找到 {symbol}"})
            return
        name = stock_cfg.get("name", symbol)
        market = stock_cfg.get("market", "US")
        price = monitor.stock_status.get(symbol, {}).get("price", 0)
        price_lower = stock_cfg.get("price_lower", 0)
        price_upper = stock_cfg.get("price_upper", 0)
        if price <= 0:
            shared_cache.refresh_now()
            cached = shared_cache.get_price(symbol)
            if cached:
                monitor.stock_status[symbol] = cached.copy()
                price = cached.get("price", 0)

        task_id = _new_task_id()
        _store_task_result(task_id, "pending")

        def _run_predict():
            _store_task_result(task_id, "running")
            success, text = predict_stock_trend(symbol, name, market, price, price_lower, price_upper, username=username)
            if success:
                try:
                    config = monitor.config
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
                except Exception as e:
                    print(f"  📱 飞书推送异常: {e}")
                _store_task_result(task_id, "completed", result={"prediction": text, "symbol": symbol, "name": name})
            else:
                _store_task_result(task_id, "error", error=text)

        t = threading.Thread(target=_run_predict, daemon=True)
        t.start()

        self._respond_json(200, {"task_id": task_id, "message": "预测任务已启动，请稍候..."})

    def _api_predict_status(self):
        """查询异步预测任务状态"""
        username, has_error = self._require_auth()
        if has_error:
            return
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        task_id = params.get("task_id", [None])[0]
        if not task_id:
            self._respond_json(400, {"error": "缺少 task_id"})
            return
        task = _get_task_result(task_id)
        if not task:
            self._respond_json(404, {"error": "任务不存在或已过期"})
            return
        self._respond_json(200, task)

    def _api_test_feishu(self):
        """测试飞书推送"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        config = monitor.config
        feishu_app_id = config.get("feishu_app_id", "")
        feishu_app_secret = config.get("feishu_app_secret", "")
        if not feishu_app_id or not feishu_app_secret:
            self._respond_json(400, {"error": "请先配置飞书 App ID 和 App Secret"})
            return
        try:
            send_feishu(feishu_app_id, feishu_app_secret, "📊 Stock Monitor 测试", "<p>✅ 飞书推送测试成功！</p><p>如果您看到这条消息，说明飞书配置正确。</p>")
            self._respond_json(200, {"message": "测试消息已发送，请检查飞书"})
        except Exception as e:
            self._respond_json(500, {"error": f"推送失败: {str(e)}"})

    def _api_test_dingtalk(self):
        """测试钉钉推送"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        config = monitor.config
        dingtalk_webhook = config.get("dingtalk_webhook", "")
        dingtalk_secret = config.get("dingtalk_secret", "")
        if not dingtalk_webhook:
            self._respond_json(400, {"error": "请先配置钉钉 Webhook"})
            return
        try:
            send_dingtalk(dingtalk_webhook, dingtalk_secret, "📊 Stock Monitor 测试", "✅ 钉钉推送测试成功！\n\n如果您看到这条消息，说明钉钉配置正确。")
            self._respond_json(200, {"message": "测试消息已发送，请检查钉钉"})
        except Exception as e:
            self._respond_json(500, {"error": f"推送失败: {str(e)}"})

    def _api_search_stock(self):
        """搜索股票（按名称或代码）"""
        username, has_error = self._require_auth()
        if has_error:
            return
        from urllib.parse import urlparse, parse_qs
        query = urlparse(self.path).query
        params = parse_qs(query)
        keyword = params.get("q", [""])[0].strip()
        if not keyword:
            self._respond_json(400, {"error": "请输入搜索关键词"})
            return
        results = search_stock_by_name(keyword)
        # 只返回股票类型（排除基金等）
        stock_results = [r for r in results if r["market"] in ("CN", "HK", "US")]
        self._respond_json(200, {"results": stock_results[:20]})

    def _api_add(self):
        """添加新股票"""
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        # 确保代理环境变量是最新的
        setup_proxy(monitor.config)
        
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            symbol = data.get("symbol", "").strip().upper()
            if not symbol:
                self._respond_json(400, {"error": "请输入股票代码"})
                return
            ok, msg = monitor.add_stock(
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
        username, has_error = self._require_auth()
        if has_error:
            return
        monitor = self._get_or_create_monitor(username)
        
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            symbol = data.get("symbol", "").strip().upper()
            if not symbol:
                self._respond_json(400, {"error": "缺少 symbol"})
                return
            ok, msg = monitor.remove_stock(symbol)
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
        """构建控制台 HTML 页面（移动端适配）- 已废弃"""
        return MAIN_PAGE_HTML.replace("{{USERNAME}}", "user").replace("{{IS_ADMIN}}", "false")


MAIN_PAGE_HTML = """<!DOCTYPE html>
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
.user-info { text-align: center; font-size: 12px; color: #666; margin-bottom: 10px; }
.user-info a { color: #1a73e8; text-decoration: none; }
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
.modal { position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.5); z-index: 1000; display: none; align-items: center; justify-content: center; }
.modal.active { display: flex; }
.modal-content { background: #fff; border-radius: 12px; padding: 24px; width: 90%; max-width: 400px; box-shadow: 0 4px 20px rgba(0,0,0,0.2); }
.modal-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
.modal-header h3 { margin: 0; font-size: 18px; }
.modal-close { font-size: 24px; cursor: pointer; color: #999; }
.modal-close:hover { color: #333; }
.feishu-help p { margin: 12px 0; font-size: 13px; line-height: 1.6; }
.feishu-help a { color: #1a73e8; }
.search-list { max-height: 300px; overflow-y: auto; border: 1px solid #eee; border-radius: 8px; }
.search-item { padding: 10px 12px; border-bottom: 1px solid #f0f0f0; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }
.search-item:hover { background: #f0f7ff; }
.search-item:last-child { border-bottom: none; }
.search-item-name { font-weight: 600; font-size: 14px; }
.search-item-code { font-size: 12px; color: #666; }
.search-item-market { font-size: 11px; color: #999; background: #f0f0f0; padding: 2px 6px; border-radius: 4px; }
.search-item-add { font-size: 12px; color: #1a73e8; font-weight: 500; }
.search-empty { padding: 16px; text-align: center; color: #999; font-size: 13px; }
/* 移动端响应式适配 */
@media (max-width: 480px) {
  body { padding: 12px; }
  .header h1 { font-size: 18px; }
  .header { padding: 12px 0; }
  .card { padding: 12px; margin-bottom: 12px; }
  .card h3 { font-size: 15px; }
  .stock-price { font-size: 24px; }
  .form-row { flex-direction: column; gap: 8px; }
  .form-group input { font-size: 16px; padding: 10px; } /* 防止iOS缩放 */
  .btn { padding: 10px 14px; font-size: 14px; min-height: 40px; }
  .modal-content { padding: 20px; width: 95%; max-width: none; margin: 20px; }
  .search-list { max-height: 250px; }
  .search-item { padding: 12px; }
  .search-item-name { font-size: 15px; }
}
/* 小屏手机额外适配 */
@media (max-width: 360px) {
  body { padding: 8px; }
  .header h1 { font-size: 16px; }
  .card { padding: 10px; }
  .btn { font-size: 13px; padding: 8px 12px; }
}
/* 平板适配 */
@media (min-width: 768px) and (max-width: 1024px) {
  body { padding: 20px; max-width: 720px; margin: 0 auto; }
}
</style>
</head>
<body>
<div class="header">
  <h1>📊 Stock Monitor</h1>
  <p id="updateTime">加载中...</p>
</div>
<div class="user-info">用户: {{USERNAME}} | <a href="/logout">退出</a></div>
<div id="stockList"></div>
<div class="card" style="margin-top:8px">
  <h3><span class="stock-name">➕ 添加新股票</span></h3>
  <div style="font-size:12px;color:#666;margin-bottom:10px;line-height:1.8">
    <b>代码格式说明：</b><br>
    🇺🇸 美股：代码 + .US，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">AAPL.US</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">TSLA.US</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">HUT.US</code><br>
    🇭🇰 港股：代码 + .HK，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">0700.HK</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">03968.HK</code><br>
    🇨🇳 A股：代码 + .SS(沪) / .SZ(深)，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">600519.SS</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">000858.SZ</code><br>
    🪙 加密货币：代码 + .CRYPTO，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">BTC.CRYPTO</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">ETH.CRYPTO</code><br>
    🛢️ 大宗商品：代码 + .COMMODITY，如 <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">GOLD.COMMODITY</code> <code style="background:#f0f0f0;padding:1px 4px;border-radius:3px">OIL.COMMODITY</code><br>
    <span style="color:#999;font-size:11px">支持: GOLD(黄金) SILVER(白银) OIL(原油) NATURAL_GAS(天然气) COPPER(铜)</span><br>
    <span style="color:#999">名称可不填，系统会自动获取</span>
  </div>
  <div class="form-row">
    <div class="form-group" style="flex:1"><label>股票代码</label><input type="text" placeholder="输入代码，如 AAPL.US、0700.HK、600519.SS" id="newSymbolInput"></div>
    <div class="form-group" style="flex:0 0 auto;display:flex;align-items:flex-end">
      <button class="btn btn-primary" onclick="addStock()">添加</button>
    </div>
  </div>
  <div style="margin-top:12px;padding-top:12px;border-top:1px dashed #ddd">
    <div style="font-size:12px;color:#666;margin-bottom:8px">🔍 <b>按名称搜索添加</b>（输入中文名或拼音，如"腾讯"、"苹果"）</div>
    <div class="form-row">
      <div class="form-group" style="flex:3"><input type="text" placeholder="输入股票名称搜索，如 腾讯、苹果、特斯拉" id="searchInput" onkeydown="if(event.key==='Enter')searchStock()"></div>
      <div class="form-group" style="flex:0 0 auto;display:flex;align-items:flex-end">
        <button class="btn btn-primary" onclick="searchStock()">搜索</button>
      </div>
    </div>
    <div id="searchResults" style="margin-top:8px"></div>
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
  <h3><span class="stock-name">📱 消息推送设置</span></h3>
  <p style="font-size:12px;color:#666;margin-bottom:10px">配置飞书或钉钉机器人，股价告警和AI预测将推送到指定渠道</p>
  <div class="push-channels" style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:12px">
    <label class="push-channel-item" style="display:flex;align-items:center;gap:8px;cursor:pointer;padding:10px 16px;background:#f8f9fa;border-radius:8px;border:2px solid transparent;font-size:14px;min-width:120px">
      <input type="checkbox" id="pushFeishu" onchange="updatePushChannel()" style="width:20px;height:20px;cursor:pointer"> 
      <span style="font-weight:500">📱 飞书</span>
    </label>
    <label class="push-channel-item" style="display:flex;align-items:center;gap:8px;cursor:pointer;padding:10px 16px;background:#f8f9fa;border-radius:8px;border:2px solid transparent;font-size:14px;min-width:120px">
      <input type="checkbox" id="pushDingtalk" onchange="updatePushChannel()" style="width:20px;height:20px;cursor:pointer"> 
      <span style="font-weight:500">💬 钉钉</span>
    </label>
  </div>
  <div style="display:flex;gap:8px;flex-wrap:wrap">
    <button class="btn btn-primary" onclick="openFeishuModal()">配置飞书</button>
    <button class="btn" onclick="openFeishuGuide()">📖 飞书说明</button>
    <button class="btn" onclick="testFeishu()">测试飞书</button>
    <button class="btn btn-primary" onclick="openDingtalkModal()">配置钉钉</button>
    <button class="btn" onclick="openDingtalkGuide()">📖 钉钉说明</button>
    <button class="btn" onclick="testDingtalk()">测试钉钉</button>
  </div>
  <div class="msg" id="msg-push"></div>
</div>
<div class="modal" id="feishuModal">
  <div class="modal-content">
    <div class="modal-header"><h3>配置飞书推送</h3><span class="modal-close" onclick="closeFeishuModal()">&times;</span></div>
    <div class="form-group"><label>App ID</label><input type="password" id="feishuModalAppId" placeholder="飞书应用 App ID"></div>
    <div class="form-group" style="margin-bottom:20px"><label>App Secret</label><input type="password" id="feishuModalAppSecret" placeholder="飞书应用 App Secret"></div>
    <button class="btn btn-primary" onclick="saveFeishuConfig()">保存配置</button>
  </div>
</div>
<div class="modal" id="feishuGuideModal">
  <div class="modal-content" style="max-width:500px;max-height:80vh;overflow-y:auto">
    <div class="modal-header"><h3>飞书机器人配置指南</h3><span class="modal-close" onclick="closeFeishuGuide()">&times;</span></div>
    <div class="feishu-help">
      <p><b>第一步：创建应用</b><br>1. 打开飞书开放平台 <a href="https://open.feishu.cn/app" target="_blank">https://open.feishu.cn/app</a><br>2. 点击「创建企业自建应用」<br>3. 填写应用名称（如：Stock Monitor）</p>
      <p><b>第二步：获取凭证</b><br>1. 进入应用 → 左侧菜单「凭证与基础信息」<br>2. 复制 App ID 和 App Secret</p>
      <p><b>第三步：开通机器人能力</b><br>1. 左侧菜单「应用能力」→「机器人」<br>2. 点击「开通」</p>
      <p><b>第四步：添加权限</b><br>1. 左侧菜单「权限管理」<br>2. 搜索并开通：<br>&nbsp;&nbsp;• 获取与发送单聊、群组消息 (im:message)<br>&nbsp;&nbsp;• 读取用户发给机器人的单聊消息 (im:message.receive_v1)<br>&nbsp;&nbsp;• 获取用户基本信息 (contact:user.base)</p>
      <p><b>第五步：发布应用</b><br>1. 左侧菜单「版本管理与发布」<br>2. 创建版本 → 提交审核<br>3. 审核通过后即可使用</p>
      <p><b>第六步：激活机器人</b><br>⚠️ 在飞书客户端中搜索机器人名称，发送任意一条消息<br>（这是让机器人能找到你的聊天会话ID）</p>
      <p><b>第七步：配置推送</b><br>回到 Stock Monitor，点击「配置飞书」，输入 App ID 和 App Secret</p>
    </div>
  </div>
</div>
<div class="modal" id="dingtalkModal">
  <div class="modal-content">
    <div class="modal-header"><h3>配置钉钉推送</h3><span class="modal-close" onclick="closeDingtalkModal()">&times;</span></div>
    <div class="form-group"><label>Webhook 地址</label><input type="password" id="dingtalkWebhook" placeholder="https://oapi.dingtalk.com/robot/send?access_token=xxx"></div>
    <div class="form-group" style="margin-bottom:20px"><label>加签密钥（可选）</label><input type="password" id="dingtalkSecret" placeholder="如配置了加签，请输入密钥"></div>
    <button class="btn btn-primary" onclick="saveDingtalkConfig()">保存配置</button>
  </div>
</div>
<div class="modal" id="dingtalkGuideModal">
  <div class="modal-content" style="max-width:500px;max-height:80vh;overflow-y:auto">
    <div class="modal-header"><h3>钉钉机器人配置指南</h3><span class="modal-close" onclick="closeDingtalkGuide()">&times;</span></div>
    <div class="feishu-help">
      <p><b>第一步：创建群机器人</b><br>1. 打开钉钉，进入要接收消息的群<br>2. 点击群设置 → 智能群助手 → 添加机器人<br>3. 选择「自定义」机器人，点击「添加」</p>
      <p><b>第二步：获取 Webhook</b><br>1. 填写机器人名字（如：Stock Monitor）<br>2. 安全设置选择「加签」或「IP地址（段）」<br>3. 点击「完成」，复制 Webhook 地址</p>
      <p><b>第三步：配置推送</b><br>回到 Stock Monitor，点击「配置钉钉」，粘贴 Webhook 地址<br>如果选择了「加签」，还需填写加签密钥</p>
      <p><b>注意事项</b><br>• 机器人需要在群里才能发送消息<br>• 建议创建专门的「股票监控」群<br>• 加签密钥用于验证请求来源，提高安全性</p>
    </div>
  </div>
</div>
<div class="card" style="margin-top:8px">
  <h3><span class="stock-name">🔌 数据源设置</span></h3>
  <p style="font-size:12px;color:#666;margin-bottom:10px">按市场选择数据源优先级，勾选启用，▲▼ 调整顺序（排在前面的优先使用）</p>
  <div id="sourcePanel"></div>
  <button class="btn btn-primary" onclick="updateAllSources()" style="margin-top:8px">保存所有数据源</button>
  <div class="msg" id="msg-source"></div>
</div>
<div class="card" style="margin-top:8px;display:none" id="proxyCard">
  <h3><span class="stock-name">🌐 代理设置</span></h3>
  <p style="font-size:12px;color:#666;margin-bottom:10px">让 Python 走翻墙代理，解决 Yahoo/yfinance/OKX 等无法访问的问题</p>
  <div class="form-group">
    <label>代理地址</label>
    <input type="text" id="proxyInput" placeholder="http://127.0.0.1:7890" style="width:300px">
  </div>
  <button class="btn btn-primary" onclick="updateProxy()">保存代理</button>
  <div class="msg" id="msg-proxy"></div>
</div>
<div class="refresh-info">每 30 秒自动刷新 | 手动刷新请下拉</div>
<script>
let stocks = [];
let isAdmin = false;
var SQ = String.fromCharCode(39);

async function load() {
  try {
    const [cfgRes, statusRes] = await Promise.all([
      fetch('/api/config'), fetch('/api/status')
    ]);
    const config = await cfgRes.json();
    const status = await statusRes.json();
    
    // 检查API返回是否有效
    if (!config || typeof config !== 'object') {
      throw new Error('配置数据无效');
    }
    if (!status || typeof status !== 'object') {
      throw new Error('状态数据无效');
    }
    
    isAdmin = config.is_admin || false;
    
    // 安全地更新UI元素
    const updateTimeEl = document.getElementById('updateTime');
    if (updateTimeEl && status.time) updateTimeEl.textContent = '最后更新: ' + status.time;
    
    const intervalInput = document.getElementById('intervalInput');
    if (intervalInput) intervalInput.value = Math.round((config.interval_minutes || 15) * 60);
    
    // 加载数据源配置（所有市场）- 无条件渲染，新用户显示默认数据源
    renderAllSourcePanels(config);
    
    // 加载代理配置
    const proxyInput = document.getElementById('proxyInput');
    if (proxyInput) proxyInput.value = config.proxy || '';
    
    // 管理员显示代理设置卡片，非管理员隐藏
    const proxyCard = document.getElementById('proxyCard');
    if (proxyCard) proxyCard.style.display = isAdmin ? '' : 'none';
    
    // 加载飞书配置到弹窗
    const feishuModalAppId = document.getElementById('feishuModalAppId');
    const feishuModalAppSecret = document.getElementById('feishuModalAppSecret');
    if (feishuModalAppId && config.feishu_app_id) feishuModalAppId.value = config.feishu_app_id;
    if (feishuModalAppSecret && config.feishu_app_secret) feishuModalAppSecret.value = config.feishu_app_secret;
    
    // 加载钉钉配置到弹窗
    const dingtalkWebhook = document.getElementById('dingtalkWebhook');
    const dingtalkSecret = document.getElementById('dingtalkSecret');
    if (dingtalkWebhook && config.dingtalk_webhook) dingtalkWebhook.value = config.dingtalk_webhook;
    if (dingtalkSecret && config.dingtalk_secret) dingtalkSecret.value = config.dingtalk_secret;
    
    // 加载推送渠道设置
    const pushFeishu = document.getElementById('pushFeishu');
    const pushDingtalk = document.getElementById('pushDingtalk');
    const channels = config.push_channels || ['feishu'];
    if (pushFeishu) pushFeishu.checked = channels.includes('feishu');
    if (pushDingtalk) pushDingtalk.checked = channels.includes('dingtalk');
    
    // 渲染股票列表
    if (config.stocks && status.stocks) {
      // 检查是否有价格数据，如果没有则触发后端刷新
      const hasPrices = Object.keys(status.stocks).length > 0;
      if (!hasPrices && config.stocks.length > 0) {
        // 显示加载提示，先渲染卡片（无价格）
        render(config.stocks, status.stocks);
        const stockList = document.getElementById('stockList');
        if (stockList) {
          const tip = document.createElement('div');
          tip.id = 'refreshTip';
          tip.className = 'card';
          tip.innerHTML = '<p>🔄 正在获取股票价格，请稍候...</p>';
          stockList.prepend(tip);
        }
        // 触发后端异步刷新
        fetch('/api/refresh').catch(e => console.error('刷新请求失败:', e));
        // 轮询等待价格数据（每3秒检查一次，最多等60秒）
        let pollCount = 0;
        const pollTimer = setInterval(async () => {
          pollCount++;
          try {
            const res = await fetch('/api/status');
            const data = await res.json();
            if (data.stocks && Object.keys(data.stocks).length > 0) {
              clearInterval(pollTimer);
              const tip = document.getElementById('refreshTip');
              if (tip) tip.remove();
              render(config.stocks, data.stocks);
            } else if (pollCount >= 20) {
              clearInterval(pollTimer);
              const tip = document.getElementById('refreshTip');
              if (tip) tip.innerHTML = '<p>⚠️ 价格获取超时，将在下次自动刷新时更新</p>';
            }
          } catch(e) {
            console.error('轮询失败:', e);
          }
        }, 3000);
      } else {
        render(config.stocks, status.stocks);
        // 有缓存但可能在后台刷新（确保数据新鲜）
        fetch('/api/refresh').catch(e => console.error('刷新请求失败:', e));
      }
    }
  } catch(e) {
    console.error('加载失败:', e);
    const stockList = document.getElementById('stockList');
    if (stockList) {
      stockList.innerHTML = '<div class="card"><p>加载失败: ' + e.message + '</p></div>';
    }
    // 加载失败时，默认隐藏代理卡片（安全起见）
    if (!isAdmin) {
      const proxyCard = document.getElementById('proxyCard');
      if (proxyCard) proxyCard.style.display = 'none';
    }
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
      ' onchange="toggleStock(' + SQ + s.symbol + SQ + ', this.checked)"><span class="slider"></span></label>' +
      '<button class="btn btn-danger" onclick="removeStock(' + SQ + s.symbol + SQ + ')" style="margin-left:8px">删除</button>' +
      '<button class="btn" style="font-size:12px;padding:2px 8px;margin-left:6px" onclick="aiPredict(' + SQ + s.symbol + SQ + ')" id="predictBtn-' + s.symbol + '">🤖 AI预测</button>' +
      '</h3>' +
      '<div class="stock-price ' + (isAlert ? 'alert-active' : 'alert-normal') + '">$' + price + '</div>' +
      '<div class="stock-meta">来源: ' + source + ' | 更新: ' + time + '</div>' +
      '<div class="range-bar"><div class="range-fill" style="width:' + pct + '%"></div></div>' +
      '<div class="range-labels"><span>下限 $' + (s.price_lower || '--') + '</span><span>上限 $' + (s.price_upper || '--') + '</span></div>' +
      '<div class="form-row">' +
        '<div class="form-group"><label>价格下限</label><input type="number" step="0.01" value="' + s.price_lower + '" id="lower-' + s.symbol + '"></div>' +
        '<div class="form-group"><label>价格上限</label><input type="number" step="0.01" value="' + s.price_upper + '" id="upper-' + s.symbol + '"></div>' +
        '<div class="form-group" style="flex:0 0 auto;display:flex;align-items:flex-end"><button class="btn btn-primary" onclick="updateStock(' + SQ + s.symbol + SQ + ')">保存</button></div>' +
      '</div>' +
      '<div style="margin-top:8px;display:flex;align-items:center;gap:6px">' +
        '<label style="font-size:12px;color:#666"><input type="checkbox" id="predict-' + s.symbol + '" ' + (s.predict ? 'checked' : '') +
        ' onchange="togglePredict(' + SQ + s.symbol + SQ + ', this.checked)"> 📋 加入每日简报预测</label>' +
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
    if (!res.ok) {
      alert('❌ ' + (data.error || '预测失败'));
      btn.textContent = '🤖 AI走势预测';
      btn.disabled = false;
      return;
    }
    const taskId = data.task_id;
    for (let i = 0; i < 120; i++) {
      await new Promise(r => setTimeout(r, 2000));
      try {
        const sr = await fetch('/api/predict_status?task_id=' + taskId);
        const sd = await sr.json();
        if (sd.status === 'completed') {
          resultEl.textContent = sd.result.prediction;
          resultEl.style.display = 'block';
          btn.textContent = '🤖 重新预测';
          btn.disabled = false;
          return;
        } else if (sd.status === 'error') {
          alert('❌ ' + (sd.error || '预测失败'));
          btn.textContent = '🤖 AI走势预测';
          btn.disabled = false;
          return;
        }
      } catch(e) {}
    }
    alert('❌ 预测超时，请稍后重试');
    btn.textContent = '🤖 AI走势预测';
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
    if (!res.ok) {
      msgEl.className = 'msg msg-err';
      msgEl.textContent = '❌ ' + (data.error || '失败');
      btn.disabled = false;
      btn.textContent = '生成AI预测汇总';
      setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 5000);
      return;
    }
    const taskId = data.task_id;
    msgEl.textContent = '⏳ 正在生成简报，已开始分析...';
    msgEl.className = 'msg';
    for (let i = 0; i < 180; i++) {
      await new Promise(r => setTimeout(r, 3000));
      try {
        const sr = await fetch('/api/predict_status?task_id=' + taskId);
        const sd = await sr.json();
        if (sd.status === 'completed') {
          msgEl.className = 'msg msg-ok';
          msgEl.textContent = '✅ ' + (sd.result.message || '简报已生成');
          btn.disabled = false;
          btn.textContent = '生成AI预测汇总';
          setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 5000);
          return;
        } else if (sd.status === 'error') {
          msgEl.className = 'msg msg-err';
          msgEl.textContent = '❌ ' + (sd.error || '生成失败');
          btn.disabled = false;
          btn.textContent = '生成AI预测汇总';
          setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 5000);
          return;
        } else if (sd.status === 'running') {
          const p = sd.result;
          if (p && p.progress !== undefined && p.total) {
            msgEl.textContent = '⏳ 分析进度: ' + p.progress + '/' + p.total + ' 只股票...';
          }
        }
      } catch(e) {}
    }
    msgEl.className = 'msg msg-err';
    msgEl.textContent = '❌ 简报生成超时，请稍后重试';
  } catch(e) {
    msgEl.className = 'msg msg-err';
    msgEl.textContent = '❌ 网络错误';
  }
  btn.disabled = false;
  btn.textContent = '生成AI预测汇总';
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 5000);
}

async function addStock() {
  let symbol = document.getElementById('newSymbolInput').value.trim().toUpperCase();
  const msgEl = document.getElementById('msg-add');
  if (!symbol) { msgEl.className = 'msg msg-err'; msgEl.textContent = '请输入股票代码'; return; }
  try {
    const res = await fetch('/api/add', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol})
    });
    const data = await res.json();
    if (res.ok) {
      msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message;
      document.getElementById('newSymbolInput').value = '';
      setTimeout(load, 500);
    } else {
      msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '失败');
    }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 4000);
}

let searchTimer = null;
async function searchStock() {
  const keyword = document.getElementById('searchInput').value.trim();
  const container = document.getElementById('searchResults');
  if (!keyword) { container.innerHTML = ''; return; }
  container.innerHTML = '<div class="search-empty">搜索中...</div>';
  try {
    const res = await fetch('/api/search_stock?q=' + encodeURIComponent(keyword));
    const data = await res.json();
    if (data.results && data.results.length > 0) {
      const marketLabels = {CN: '🇨🇳 A股', HK: '🇭🇰 港股', US: '🇺🇸 美股'};
      let html = '<div class="search-list">';
      data.results.forEach(r => {
        const safeName = r.name.replace(/"/g, '&quot;').replace(/'/g, "&#39;");
        html += '<div class="search-item" onclick="addFromSearch(' + SQ + r.symbol + SQ + ',' + SQ + safeName + SQ + ')">';
        html += '<div><div class="search-item-name">' + r.name + '</div>';
        html += '<div class="search-item-code">' + r.symbol + '</div></div>';
        html += '<div style="display:flex;align-items:center;gap:8px">';
        html += '<span class="search-item-market">' + (marketLabels[r.market] || r.market) + '</span>';
        html += '<span class="search-item-add">+ 添加</span></div></div>';
      });
      html += '</div>';
      container.innerHTML = html;
    } else {
      container.innerHTML = '<div class="search-empty">未找到匹配的股票</div>';
    }
  } catch(e) { container.innerHTML = '<div class="search-empty">搜索失败</div>'; }
}

async function addFromSearch(symbol, name) {
  const msgEl = document.getElementById('msg-add');
  try {
    const res = await fetch('/api/add', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol, name})
    });
    const data = await res.json();
    if (res.ok) {
      msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message;
      document.getElementById('searchResults').innerHTML = '';
      document.getElementById('searchInput').value = '';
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
      '<input type="checkbox" ' + checked + ' onchange="toggleMarketSource(' + SQ + marketId + SQ + ',' + SQ + s.key + SQ + ',this.checked)">' +
      '<span style="font-weight:500">' + s.label + '</span>' +
      '<span style="font-size:11px;color:#999">' + s.desc + '</span></label>' +
      '<span style="cursor:pointer;color:#1a73e8;' + upDisabled + '" onclick="moveMarketSource(' + SQ + marketId + SQ + ',' + SQ + s.key + SQ + ',-1)">▲</span>' +
      '<span style="cursor:pointer;color:#1a73e8;' + downDisabled + '" onclick="moveMarketSource(' + SQ + marketId + SQ + ',' + SQ + s.key + SQ + ',1)">▼</span>' +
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

async function openFeishuModal() {
  // 重新获取最新配置，确保弹窗显示的是当前保存的值
  try {
    const res = await fetch('/api/config');
    const config = await res.json();
    const feishuModalAppId = document.getElementById('feishuModalAppId');
    const feishuModalAppSecret = document.getElementById('feishuModalAppSecret');
    if (feishuModalAppId) feishuModalAppId.value = config.feishu_app_id || '';
    if (feishuModalAppSecret) feishuModalAppSecret.value = config.feishu_app_secret || '';
  } catch(e) {
    console.error('加载飞书配置失败:', e);
  }
  document.getElementById('feishuModal').classList.add('active');
}
function closeFeishuModal() {
  document.getElementById('feishuModal').classList.remove('active');
}
function openFeishuGuide() {
  document.getElementById('feishuGuideModal').classList.add('active');
}
function closeFeishuGuide() {
  document.getElementById('feishuGuideModal').classList.remove('active');
}
async function saveFeishuConfig() {
  const appId = document.getElementById('feishuModalAppId').value.trim();
  const appSecret = document.getElementById('feishuModalAppSecret').value.trim();
  const msgEl = document.getElementById('msg-push');
  try {
    const res = await fetch('/api/update', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({feishu_app_id: appId, feishu_app_secret: appSecret})
    });
    const data = await res.json();
    if (res.ok) {
      msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ 飞书配置已保存';
      setTimeout(() => { closeFeishuModal(); msgEl.className = 'msg'; }, 2000);
    } else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '保存失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}
async function testFeishu() {
  const msgEl = document.getElementById('msg-push');
  msgEl.className = 'msg'; msgEl.textContent = '测试中...';
  try {
    const res = await fetch('/api/test_feishu', { method: 'POST' });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message; }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '测试失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 5000);
}

async function openDingtalkModal() {
  // 重新获取最新配置，确保弹窗显示的是当前保存的值
  try {
    const res = await fetch('/api/config');
    const config = await res.json();
    const dingtalkWebhook = document.getElementById('dingtalkWebhook');
    const dingtalkSecret = document.getElementById('dingtalkSecret');
    if (dingtalkWebhook) dingtalkWebhook.value = config.dingtalk_webhook || '';
    if (dingtalkSecret) dingtalkSecret.value = config.dingtalk_secret || '';
  } catch(e) {
    console.error('加载钉钉配置失败:', e);
  }
  document.getElementById('dingtalkModal').classList.add('active');
}
function closeDingtalkModal() { document.getElementById('dingtalkModal').classList.remove('active'); }
function openDingtalkGuide() { document.getElementById('dingtalkGuideModal').classList.add('active'); }
function closeDingtalkGuide() { document.getElementById('dingtalkGuideModal').classList.remove('active'); }
async function saveDingtalkConfig() {
  const webhook = document.getElementById('dingtalkWebhook').value.trim();
  const secret = document.getElementById('dingtalkSecret').value.trim();
  const msgEl = document.getElementById('msg-push');
  try {
    const res = await fetch('/api/update', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({dingtalk_webhook: webhook, dingtalk_secret: secret})
    });
    const data = await res.json();
    if (res.ok) {
      msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ 钉钉配置已保存';
      setTimeout(() => { closeDingtalkModal(); msgEl.className = 'msg'; }, 2000);
    } else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '保存失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 3000);
}
async function testDingtalk() {
  const msgEl = document.getElementById('msg-push');
  msgEl.className = 'msg'; msgEl.textContent = '测试中...';
  try {
    const res = await fetch('/api/test_dingtalk', { method: 'POST' });
    const data = await res.json();
    if (res.ok) { msgEl.className = 'msg msg-ok'; msgEl.textContent = '✅ ' + data.message; }
    else { msgEl.className = 'msg msg-err'; msgEl.textContent = '❌ ' + (data.error || '测试失败'); }
  } catch(e) { msgEl.className = 'msg msg-err'; msgEl.textContent = '网络错误'; }
  setTimeout(() => { msgEl.className = 'msg'; msgEl.textContent = ''; }, 5000);
}
async function updatePushChannel() {
  const feishu = document.getElementById('pushFeishu').checked;
  const dingtalk = document.getElementById('pushDingtalk').checked;
  const channels = [];
  if (feishu) channels.push('feishu');
  if (dingtalk) channels.push('dingtalk');
  if (channels.length === 0) {
    // 至少保留一个渠道
    document.getElementById('pushFeishu').checked = true;
    channels.push('feishu');
  }
  try {
    await fetch('/api/update', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({push_channels: channels})
    });
  } catch(e) {}
}

load();
setInterval(load, 30000);
</script>
</body>
</html>"""


# ==================== 定时简报调度器 ====================

def _generate_global_briefing():
    """生成全局每日简报（包含未来事件提醒+所有选中股票分析）"""
    try:
        # 获取所有用户
        users = []
        for filename in os.listdir(USERS_DIR):
            if filename.endswith("_meta.json"):
                with open(os.path.join(USERS_DIR, filename), "r", encoding="utf-8") as f:
                    meta = json.load(f)
                    users.append(meta.get("username", ""))
        
        for username in users:
            if not username:
                continue
            try:
                monitor = monitors.get(username)
                if not monitor:
                    monitor = StockMonitor(username)
                    monitors[username] = monitor
                    t = threading.Thread(target=monitor.run, daemon=True)
                    t.start()
                
                config = monitor.config
                feishu_app_id = config.get("feishu_app_id", "")
                feishu_app_secret = config.get("feishu_app_secret", "")
                if not feishu_app_id or not feishu_app_secret:
                    continue
                
                stocks = monitor.get_stocks_config()
                for s in stocks:
                    sym = s["symbol"]
                    cached = shared_cache.get_price(sym)
                    if cached:
                        monitor.stock_status[sym] = cached.copy()
                status = monitor.stock_status
                
                # 筛选启用了简报的股票
                predict_stocks = [s for s in stocks if s.get("enabled", True) and s.get("predict", False)]
                if not predict_stocks:
                    continue
                
                print(f"  📋 生成 {username} 的每日简报，共 {len(predict_stocks)} 只股票...")
                
                # 1. 先生成未来事件提醒部分
                event_prompt = (
                    "请列出未来7天内可能影响以下股票的重要事件：\n"
                    + "\n".join([f"- {s.get('name', s['symbol'])} ({s['symbol']})" for s in predict_stocks])
                    + "\n\n请重点包括："
                    + "\n1. 即将召开的国际会议（美联储议息、G20、APEC等）"
                    + "\n2. 各公司即将发布的重要公告（财报、产品发布、股东大会等）"
                    + "\n3. 中美经贸关系最新动态"
                    + "\n4. 行业重大政策变化"
                    + "\n5. 重要宏观经济数据发布时间"
                    + "\n\n每项需说明：事件时间、预期内容、对科技股的潜在影响。"
                    + "\n字数不限，尽可能详细。"
                )
                
                event_text = "（事件提醒暂不可用）"
                event_driver = None
                try:
                    from selenium import webdriver
                    from selenium.webdriver.common.by import By
                    from selenium.webdriver.common.keys import Keys
                    from selenium.webdriver.chrome.options import Options
                    from selenium.webdriver.support.ui import WebDriverWait
                    from selenium.webdriver.support import expected_conditions as EC
                    
                    chrome_options = Options()
                    chrome_options.add_argument("--headless=new")
                    chrome_options.add_argument("--no-sandbox")
                    chrome_options.add_argument("--disable-dev-shm-usage")
                    chrome_options.add_argument("--disable-gpu")
                    chrome_options.add_argument("--window-size=1920,1080")
                    chrome_options.add_argument(f"--user-data-dir={_get_doubao_profile_dir(username)}")
                    chrome_options.add_argument("--proxy-server=direct://")
                    chrome_options.page_load_strategy = 'eager'
                    
                    event_driver = webdriver.Chrome(options=chrome_options)
                    event_driver.set_page_load_timeout(30)
                    event_driver.get("https://www.doubao.com/chat/")
                    time.sleep(3)
                    
                    wait = WebDriverWait(event_driver, 10)
                    input_el = None
                    for selector in ["div[contenteditable='true']", "textarea", "[placeholder*='发消息']"]:
                        try:
                            els = event_driver.find_elements(By.CSS_SELECTOR, selector)
                            for el in els:
                                if el.is_displayed():
                                    input_el = el
                                    break
                        except Exception:
                            continue
                        if input_el:
                            break
                    
                    if input_el:
                        input_el.click()
                        time.sleep(0.3)
                        input_el.send_keys(event_prompt)
                        time.sleep(0.5)
                        input_el.send_keys(Keys.ENTER)
                        
                        for attempt in range(12):
                            time.sleep(5)
                            try:
                                current_text = event_driver.find_element(By.TAG_NAME, "body").text
                                if len(current_text) > 500 and any(kw in current_text for kw in ["影响", "事件", "会议", "发布"]):
                                    event_text = current_text
                                    print(f"  📅 事件提醒获取完成（第{attempt*5}秒）")
                                    break
                            except Exception:
                                continue
                except Exception as e:
                    print(f"  ⚠️ 获取事件提醒失败: {e}")
                    event_text = "（事件提醒获取失败）"
                finally:
                    if event_driver:
                        try:
                            event_driver.quit()
                        except Exception:
                            pass
                
                # 2. 逐只分析股票
                results = []
                for stock_cfg in predict_stocks:
                    symbol = stock_cfg["symbol"]
                    name = stock_cfg.get("name", symbol)
                    market = stock_cfg.get("market", "US")
                    price = status.get(symbol, {}).get("price", 0)
                    price_lower = stock_cfg.get("price_lower", 0)
                    price_upper = stock_cfg.get("price_upper", 0)
                    
                    success, text = predict_stock_trend(symbol, name, market, price, price_lower, price_upper, username=username)
                    if success:
                        results.append({"name": name, "symbol": symbol, "price": price, "prediction": text})
                
                # 3. 汇总生成简报
                now = datetime.now().strftime("%Y-%m-%d %H:%M")
                date_str = datetime.now().strftime("%Y年%m月%d日")
                is_morning = datetime.now().hour < 12
                time_label = "早报" if is_morning else "晚报"
                
                html_parts = [
                    f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif;max-width:600px;margin:0 auto;padding:16px;background:#fff">',
                    f'<h2 style="color:#1a73e8;border-bottom:2px solid #1a73e8;padding-bottom:8px;margin:0 0 8px">📋 每日简报{time_label} - {date_str}</h2>',
                    f'<p style="color:#666;font-size:13px;margin:0 0 16px">生成时间: {now} | 共 {len(results)} 只股票</p>',
                ]
                
                # 添加未来事件提醒
                html_parts.append('<div style="margin:16px 0;padding:16px;background:#f0f7ff;border-radius:12px;border:1px solid #1a73e8">')
                html_parts.append('<h3 style="color:#1a73e8;margin:0 0 12px">📅 未来重要事件提醒</h3>')
                html_parts.append(f'<div style="font-size:14px;line-height:1.8;color:#333">{event_text.replace(chr(10), "<br>")}</div>')
                html_parts.append('</div>')
                
                # 添加个股分析
                html_parts.append('<h3 style="color:#333;margin:24px 0 16px;border-bottom:1px solid #eee;padding-bottom:8px">📈 个股走势分析</h3>')
                
                for i, r in enumerate(results):
                    prediction = r["prediction"]
                    prediction = prediction.replace("【新闻分析】", "<b>📰 新闻分析</b><br>")
                    prediction = prediction.replace("【未来事件影响】", "<b>🔮 未来事件影响</b><br>")
                    prediction = prediction.replace("【走势判断】", "<b>📈 走势判断</b><br>")
                    prediction = prediction.replace("【目标价位】", "<b>🎯 目标价位</b><br>")
                    prediction = prediction.replace("【支撑阻力】", "<b>⚖️ 支撑阻力</b><br>")
                    prediction = prediction.replace("【风险提示】", "<b>⚠️ 风险提示</b><br>")
                    prediction = prediction.replace("\n", "<br>")
                    
                    html_parts.append(
                        f'<div style="margin:16px 0;padding:16px;background:#fff;border-radius:12px;box-shadow:0 2px 8px rgba(0,0,0,0.1);border:1px solid #e0e0e0">'
                        f'<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;padding-bottom:12px;border-bottom:2px solid #1a73e8">'
                        f'<h4 style="margin:0;color:#1a73e8;font-size:16px">{r["name"]} <span style="font-size:13px;color:#666">{r["symbol"]}</span></h4>'
                        f'<span style="font-size:15px;font-weight:bold;color:#333">${r["price"]}</span>'
                        f'</div>'
                        f'<div style="font-size:13px;line-height:1.8;color:#333">{prediction}</div>'
                        f'</div>'
                    )
                
                html_parts.append(
                    f'<p style="color:#999;font-size:11px;text-align:center;margin-top:24px;padding-top:16px;border-top:1px solid #eee">'
                    f'⚠️ 以上分析由豆包AI生成，仅供参考，不构成投资建议</p></div>'
                )
                
                full_html = "\n".join(html_parts)
                send_notification(config, f"📋 每日简报{time_label} - {date_str}", full_html)
                print(f"  ✅ {username} 的简报已发送")
                
            except Exception as e:
                print(f"  ❌ 生成 {username} 简报失败: {e}")
                continue
                
    except Exception as e:
        print(f"  ❌ 生成全局简报失败: {e}")


def _start_briefing_scheduler():
    """启动定时简报调度器（早8点、晚8点）"""
    def scheduler_loop():
        while True:
            now = datetime.now()
            # 计算到下一个8:00或20:00的时间
            morning = now.replace(hour=8, minute=0, second=0, microsecond=0)
            evening = now.replace(hour=20, minute=0, second=0, microsecond=0)
            
            if now < morning:
                next_run = morning
            elif now < evening:
                next_run = evening
            else:
                # 今天已过，明天早8点
                next_run = morning + timedelta(days=1)
            
            wait_seconds = (next_run - now).total_seconds()
            print(f"  ⏰ 下次简报发送时间: {next_run.strftime('%Y-%m-%d %H:%M')} (等待 {int(wait_seconds/60)} 分钟)")
            time.sleep(wait_seconds)
            
            # 到达时间，生成简报
            print(f"  📋 开始生成每日简报 ({datetime.now().strftime('%H:%M')})")
            _generate_global_briefing()
            # 等待1分钟避免重复触发
            time.sleep(60)
    
    t = threading.Thread(target=scheduler_loop, daemon=True)
    t.start()

    # 定时清理过期任务
    def cleanup_loop():
        while True:
            time.sleep(300)
            _cleanup_old_tasks()
    ct = threading.Thread(target=cleanup_loop, daemon=True)
    ct.start()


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


def doubao_login(username=None):
    """打开非 headless 的 Chrome 浏览器供用户手动登录豆包，登录后 Cookie 保存到 DOUBAO_PROFILE_DIR"""
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
    except ImportError:
        print("  ❌ 请先安装 selenium: pip3 install selenium")
        return

    profile_dir = _get_doubao_profile_dir(username)

    print()
    print("=" * 55)
    print("  🤖 豆包登录工具")
    print("=" * 55)
    print()
    print(f"  📁 Cookie 保存目录: {profile_dir}")
    if username:
        print(f"  👤 用户: {username}")
    print(f"  🌐 即将打开豆包网页，请在浏览器中手动登录")
    print(f"  ⚠️  登录成功后请关闭浏览器窗口，Cookie 会自动保存")
    print()

    chrome_options = Options()
    chrome_options.add_argument(f"--user-data-dir={profile_dir}")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--window-size=1280,900")
    chrome_options.add_argument("--proxy-server=direct://")

    driver = None
    try:
        driver = webdriver.Chrome(options=chrome_options)
        driver.get("https://www.doubao.com/chat/")
        print("  ⏳ 等待浏览器关闭...")
        while True:
            try:
                _ = driver.current_url
                time.sleep(2)
            except Exception:
                break
        print("  ✅ 浏览器已关闭，Cookie 已保存到 " + profile_dir)
        print("  ✅ 下次 AI 预测将自动使用此登录状态")
    except Exception as e:
        print(f"  ❌ 启动浏览器失败: {e}")
        print(f"  💡 请确保已安装 Chrome 浏览器和对应版本的 ChromeDriver")
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass


def main():
    if "--doubao-login" in sys.argv:
        idx = sys.argv.index("--doubao-login")
        username = sys.argv[idx + 1] if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith("--") else None
        doubao_login(username)
        return

    print("=" * 55)
    print("  📊 Stock Monitor 多股票监控 v4 (多用户版)")
    print("=" * 55)
    print()

    # 确保admin用户存在
    if not user_manager.user_exists(ADMIN_USERNAME):
        user_manager.register(ADMIN_USERNAME, "admin123")
        print(f"  ✅ 已创建默认管理员账户: {ADMIN_USERNAME} / admin123")
        print(f"     请登录后立即修改密码！")
        print()

    config = load_config()

    # 设置代理
    setup_proxy(config)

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

    # 启动网页控制台
    port = config.get("web_port", 8088)
    server = None
    for try_port in [port, 8088, 8089, 8090, 8888, 9000]:
        try:
            server = HTTPServer(("0.0.0.0", try_port), WebHandler, bind_and_activate=False)
            server.allow_reuse_address = True
            server.server_bind()
            server.server_activate()
            port = try_port
            break
        except OSError:
            if server:
                try:
                    server.server_close()
                except:
                    pass
            server = None
            continue
    
    if not server:
        print("  ❌ 无法找到可用端口，请检查防火墙设置")
        return
    
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    local_ip = get_local_ip()
    print(f"  🌐 控制台地址: http://{local_ip}:{port}")
    print(f"     手机请确保与电脑在同一 WiFi 下")
    print(f"     首次使用请注册账户或使用 {ADMIN_USERNAME}/admin123")
    print()

    # 启动定时简报调度器
    _start_briefing_scheduler()
    print("  📋 每日简报已启用（早8点、晚8点自动发送）")

    # 启动共享价格缓存
    shared_cache.start()
    print()

    print("  按 Ctrl+C 停止监控")
    print("=" * 55)

    try:
        # 多用户模式下，主线程只负责运行Web服务器
        # 每个用户的监控线程在用户登录后按需启动
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n\n  👋 监控已停止")
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
