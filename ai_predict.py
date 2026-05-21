#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AI股票分析预测模块
基于大模型API + 实时网络搜索

用法：
    success, text = qianfan_predict_stock(symbol, name, market, price, price_lower, price_upper)
    success, text = qianfan_generate_briefing(predict_stocks, status)
"""

import requests
import json
import time
import os
from datetime import datetime

# ==================== AI分析配置 ====================
API_KEY = "bce-v3/ALTAKSP-xuZmZcSx2MVliMxd0Jzz7/f7dd9747349a06d1eec670c8790aea67980054fc"

# Coding Plan 专属端点
CODING_API_URL = "https://qianfan.baidubce.com/v2/coding/chat/completions"

# 支持的模型（按优先级排序）
MODELS = ["qianfan-code-latest", "deepseek-v3.2"]


def setup_proxy():
    """从config.json读取代理配置"""
    config_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if os.path.exists(config_file):
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                config = json.load(f)
            proxy = config.get("proxy", "")
            if proxy:
                os.environ["HTTP_PROXY"] = proxy
                os.environ["HTTPS_PROXY"] = proxy
                os.environ["http_proxy"] = proxy
                os.environ["https_proxy"] = proxy
        except Exception:
            pass


def call_ai(messages, temperature=0.8, model=None):
    """调用AI大模型，启用网络搜索能力

    Args:
        messages: 对话消息列表 [{"role": "user", "content": "..."}, ...]
        temperature: 创造性 (0-1)
        model: 模型名称，默认使用第一个可用模型

    Returns:
        (success: bool, result_text: str)
    """
    if model is None:
        model = MODELS[0]

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json"
    }

    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "top_p": 0.9,
        "web_search": {"enable": True, "enable_trace": False},
    }

    try:
        resp = requests.post(CODING_API_URL, headers=headers, json=payload, timeout=120)
        data = resp.json()

        # OpenAI兼容格式
        if "choices" in data and len(data["choices"]) > 0:
            content = data["choices"][0].get("message", {}).get("content", "")
            if content:
                return True, content

        # 旧格式兼容
        if "result" in data:
            return True, data["result"]

        # 错误处理
        if "error" in data:
            err = data["error"]
            err_msg = err.get("message", str(err))
            err_code = err.get("code", "")
            if "rate_limit" in err_code.lower() or "rate limit" in err_msg.lower():
                return False, "LIMIT_EXCEEDED"
            if "does not support" in err_msg.lower() or "not allowed" in err_msg.lower():
                return False, "MODEL_NOT_SUPPORTED"
            return False, f"API错误: {err_msg}"

        if "error_msg" in data:
            err = data["error_msg"]
            if "daily request limit" in err.lower() or "rate limit" in err.lower():
                return False, "LIMIT_EXCEEDED"
            return False, f"API错误: {err}"

        return False, f"未知响应: {json.dumps(data, ensure_ascii=False)[:300]}"

    except requests.exceptions.Timeout:
        return False, "API请求超时(120s)"
    except requests.exceptions.ConnectionError as e:
        return False, f"网络连接错误: {e}"
    except Exception as e:
        return False, f"请求异常: {e}"


def _call_with_fallback(messages, temperature=0.8, max_retries=3):
    """依次尝试可用模型，自动降级，速率限制时自动重试"""
    for attempt in range(max_retries):
        for model in MODELS:
            success, result = call_ai(messages, temperature=temperature, model=model)
            if success:
                return True, result
            if result == "MODEL_NOT_SUPPORTED":
                continue
            if result == "LIMIT_EXCEEDED":
                continue
            # 其他错误直接返回
            return False, result

        # 所有模型都限流了，等待后重试
        if attempt < max_retries - 1:
            wait_time = 60 * (attempt + 1)
            print(f"  速率限制，等待{wait_time}秒后重试...")
            time.sleep(wait_time)

    return False, "AI分析失败: 请求过于频繁，请稍后再试"


# ==================== 单只股票分析 ====================

def qianfan_predict_stock(symbol, name, market, price, price_lower, price_upper, username=None):
    """通过AI分析 + 网络搜索，获取股票走势预测

    Args:
        symbol: 股票代码
        name: 股票名称
        market: 市场类型 (US/HK/CN)
        price: 当前价格
        price_lower: 监控下限
        price_upper: 监控上限
        username: 用户名（保留参数，兼容接口）

    Returns:
        (success: bool, prediction_text: str)
    """
    market_map = {"US": "美股", "HK": "港股", "CN": "A股"}
    market_label = market_map.get(market, market)

    currency_map = {"US": "美元", "HK": "港元", "CN": "人民币"}
    currency = currency_map.get(market, "")

    price_info = ""
    if price and price > 0:
        price_info = f"\n当前价格：{price} {currency}"
        if price_lower and price_lower > 0:
            price_info += f"\n监控下限：{price_lower} {currency}"
        if price_upper and price_upper > 0:
            price_info += f"\n监控上限：{price_upper} {currency}"

    prompt = (
        f"你是一个顶级的股票投资分析专家。请对{name}({symbol})，属于{market_label}市场，进行深度分析。"
        f"{price_info}\n\n"
        f"请先搜索最新网络信息，然后从以下维度进行分析：\n\n"
        f"【全球宏观环境扫描】\n"
        f"1. 美联储政策动向：当前利率预期（加息/降息）、最新CPI/PPI数据\n"
        f"2. 美债走势：10年期和30年期美债收益率变化\n"
        f"3. 美元指数走势及对新兴市场资金流向的影响\n"
        f"4. 国际原油走势（布伦特/WTI）及对通胀的传导\n"
        f"5. 比特币等风险资产走势及市场风险偏好变化\n"
        f"6. 各主要央行（欧央行、日央行、英央行）最新政策动向\n\n"
        f"【中美关系对中国AI大模型行业的影响】\n"
        f"1. 美国对华AI芯片出口管制最新动态\n"
        f"2. 中美科技脱钩对中国大模型企业的影响\n"
        f"3. 中国国产替代进展\n"
        f"4. 中美AI竞争格局对中国AI企业的长期影响\n\n"
        f"【{name}公司基本面分析】\n"
        f"1. 最新技术突破和产品进展\n"
        f"2. 商业模式分析（客户群、收费策略、客户保留率）\n"
        f"3. 财务数据分析（营收增长、亏损状况、毛利率、现金流）\n"
        f"4. 竞争格局（与同行业对手对比）\n"
        f"5. 近期重大新闻（股价异动、指数纳入、机构评级等）\n\n"
        f"【技术分析与走势判断】\n"
        f"1. 短期（1-2周）走势判断及关键价位\n"
        f"2. 中期（1-3个月）走势判断，重点关注重大事件影响\n"
        f"3. 长期（3-6个月）投资价值评估\n\n"
        f"【操作建议】\n"
        f"1. 已持有者如何操作（减仓/持有/加仓）\n"
        f"2. 未持有者应该什么时机介入\n"
        f"3. 止损位和目标位建议\n"
        f"4. 未来1-3个月的关键观察节点\n\n"
        f"要求：\n"
        f"- 必须基于最新的网络搜索结果进行分析\n"
        f"- 数据要具体，不要模糊表述\n"
        f"- 操作建议要可执行\n"
        f"- 风险提示要全面\n"
        f"- 使用中文回答，排版清晰"
    )

    messages = [{"role": "user", "content": prompt}]
    return _call_with_fallback(messages)


# ==================== 每日简报生成 ====================

def qianfan_generate_briefing(predict_stocks, status, username=None):
    """生成每日简报（含宏观环境分析 + 各股分析 + 操作建议）

    Args:
        predict_stocks: 需要分析的股票列表 [{symbol, name, market, price_lower, price_upper}, ...]
        status: 股票状态字典 {symbol: {price, ...}}
        username: 用户名

    Returns:
        (success: bool, html_text: str)
    """
    if not predict_stocks:
        return False, "没有需要分析的股票"

    # 构建股票列表描述
    stock_desc = "\n".join([
        f"- {s.get('name', s['symbol'])} ({s['symbol']}) 当前价: {status.get(s['symbol'], {}).get('price', '未知')}"
        for s in predict_stocks
    ])

    prompt = (
        f"你是一个顶级的股票投资分析专家。请生成一份每日投资简报，涵盖以下分析的股票：\n{stock_desc}\n\n"
        f"请先搜索最新网络信息，然后从以下维度生成完整简报：\n\n"
        f"【一、全球宏观环境概览】\n"
        f"1. 美联储最新动态（加息/降息预期、CPI数据）\n"
        f"2. 美债收益率变化及影响\n"
        f"3. 美元指数走势\n"
        f"4. 原油价格动态\n"
        f"5. 市场风险偏好（比特币等）\n\n"
        f"【二、中美关系与行业影响】\n"
        f"1. 中美科技竞争最新动态\n"
        f"2. 对中国科技/大模型企业的影响\n"
        f"3. 行业政策变化\n\n"
        f"【三、各股分析】\n"
        f"针对每只股票，请分别给出：\n"
        f"1. 最新新闻分析\n"
        f"2. 短期走势判断（1-2周）\n"
        f"3. 中期走势判断（1-3个月）\n"
        f"4. 关键支撑/阻力位\n"
        f"5. 操作建议\n\n"
        f"【四、重大事件提醒】\n"
        f"请列出未来7天内可能影响上述股票的重大事件，包括：\n"
        f"- 即将召开的国际会议（美联储议息、G20等）\n"
        f"- 即将发布的财报/重要公告\n"
        f"- 行业重大政策变化\n"
        f"- 重要宏观经济数据发布时间\n\n"
        f"【五、综合建议】\n"
        f"1. 总体仓位建议\n"
        f"2. 重点关注的风险因素\n"
        f"3. 未来1-3个月关键观察节点\n\n"
        f"要求：\n"
        f"- 数据要具体，基于最新搜索结果\n"
        f"- 操作建议要可执行\n"
        f"- 使用中文回答，排版清晰"
    )

    messages = [{"role": "user", "content": prompt}]
    success, result = _call_with_fallback(messages)

    if not success:
        return False, result

    # 将纯文本转换为 HTML 格式
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    date_str = datetime.now().strftime("%Y年%m月%d日")
    is_morning = datetime.now().hour < 12
    time_label = "早报" if is_morning else "晚报"

    html_text = result.replace("\n", "<br>")
    html_text = html_text.replace("【", "<b>【").replace("】", "】</b>")

    full_html = (
        f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif;max-width:600px;margin:0 auto;padding:16px;background:#fff">'
        f'<h2 style="color:#1a73e8;border-bottom:2px solid #1a73e8;padding-bottom:8px;margin:0 0 8px">📋 每日简报{time_label} - {date_str}</h2>'
        f'<p style="color:#666;font-size:13px;margin:0 0 16px">生成时间: {now} | 数据来源: AI分析</p>'
        f'<div style="font-size:14px;line-height:1.8;color:#333">{html_text}</div>'
        f'<p style="color:#999;font-size:11px;text-align:center;margin-top:24px;padding-top:16px;border-top:1px solid #eee">'
        f'⚠️ 以上分析由AI生成，仅供参考，不构成投资建议</p></div>'
    )

    return True, full_html


if __name__ == "__main__":
    # 测试模块
    print("=" * 60)
    print("  AI股票分析模块测试")
    print("=" * 60)
    print()

    setup_proxy()

    success, text = qianfan_predict_stock("301102", "智谱", "CN", 0, 0, 0)
    if success:
        print("分析成功！")
        print(text[:500])
    else:
        print(f"分析失败: {text}")
