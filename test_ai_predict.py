#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AI股票分析预测测试 - 百度千帆ERNIE大模型 + 网络新闻搜索
测试智谱(301102)的走势分析
"""

import requests
import json
import time
import os

# ==================== 百度千帆配置 ====================
API_CREDENTIAL = "bce-v3/ALTAKSP-xuZmZcSx2MVliMxd0Jzz7/f7dd9747349a06d1eec670c8790aea67980054fc"


# ERNIE模型API端点
ERNIE_4_URL = "https://aip.baidubce.com/rpc/2.0/ai_custom/v1/wenxinworkshop/chat/completions_pro"
ERNIE_3_5_URL = "https://aip.baidubce.com/rpc/2.0/ai_custom/v1/wenxinworkshop/chat/completions"


def setup_proxy():
    config_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if os.path.exists(config_file):
        with open(config_file, "r", encoding="utf-8") as f:
            config = json.load(f)
        proxy = config.get("proxy", "")
        if proxy:
            os.environ["HTTP_PROXY"] = proxy
            os.environ["HTTPS_PROXY"] = proxy
            os.environ["http_proxy"] = proxy
            os.environ["https_proxy"] = proxy
            print(f"  \U0001f310 代理已设置: {proxy}")
        else:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                os.environ.pop(k, None)
            print("  \U0001f310 无代理设置")


def try_auth_methods():
    """尝试多种认证方式"""
    results = []
    
    # 方法1: IAM Token认证 (bce auth endpoint)
    print("  \U0001f511 方法1: IAM Token认证...")
    try:
        parts = API_CREDENTIAL.split("/", 2)
        ak = parts[0] + "/" + parts[1]
        sk = parts[2]
        iam_url = "https://iam.bce.baidu.com/v1/token"
        payload = {"grant_type": "client_credentials"}
        resp = requests.post(iam_url, auth=(ak, sk), json=payload, timeout=30)
        data = resp.json()
        if "access_token" in data:
            print(f"    \u2705 IAM认证成功!")
            results.append(("iam", data["access_token"]))
        else:
            print(f"    \u274c IAM失败: {data}")
    except Exception as e:
        print(f"    \u274c IAM异常: {e}")
    
    # 方法2: 直接作为Bearer Token使用
    print("  \U0001f511 方法2: Bearer Token直接调用ERNIE...")
    try:
        url = f"{ERNIE_4_URL}"
        headers = {"Authorization": f"Bearer {API_CREDENTIAL}", "Content-Type": "application/json"}
        payload = {"messages": [{"role": "user", "content": "你好，请回复'测试通过'"}], "temperature": 0.1}
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        print(f"    \U0001f4ac 状态码: {resp.status_code}, 响应: {resp.text[:200]}")
        if resp.status_code == 200:
            results.append(("bearer", API_CREDENTIAL))
    except Exception as e:
        print(f"    \u274c Bearer异常: {e}")
    
    # 方法3: OAuth标准流程 (API Key + Secret Key)
    print("  \U0001f511 方法3: OAuth标准流程...")
    try:
        parts = API_CREDENTIAL.split("/", 1)
        api_key = parts[0]
        secret_key = parts[1] if len(parts) > 1 else ""
        token_url = f"https://aip.baidubce.com/oauth/2.0/token?grant_type=client_credentials&client_id={api_key}&client_secret={secret_key}"
        resp = requests.post(token_url, timeout=30)
        data = resp.json()
        if "access_token" in data:
            print(f"    \u2705 OAuth成功!")
            results.append(("oauth", data["access_token"]))
        else:
            print(f"    \u274c OAuth失败: {data.get('error_description', data)}")
    except Exception as e:
        print(f"    \u274c OAuth异常: {e}")
    
    # 方法4: Bearer Token方式 - 直接用完整字符串access_token
    print("  \U0001f511 方法4: 完整字符串作为access_token...")
    try:
        # 尝试把完整字符串作为access_token（不带Bearer前缀）
        url = f"{ERNIE_3_5_URL}?access_token={API_CREDENTIAL}"
        payload = {"messages": [{"role": "user", "content": "你好，请回复'测试通过'"}], "temperature": 0.1}
        resp = requests.post(url, json=payload, timeout=30)
        print(f"    \U0001f4ac 状态码: {resp.status_code}, 响应: {resp.text[:200]}")
        if resp.status_code == 200 and "result" in resp.json():
            results.append(("direct_token", API_CREDENTIAL))
    except Exception as e:
        print(f"    \u274c direct_token异常: {e}")
    
    # 方法5: 使用Qianfan专用API域名
    print("  \U0001f511 方法5: Qianfan API域名 + Bearer...")
    try:
        qianfan_url = "https://qianfan.baidubce.com/v2/chat/completions"
        headers = {"Authorization": f"Bearer {API_CREDENTIAL}", "Content-Type": "application/json"}
        payload = {
            "model": "ernie-4.0-8k",
            "messages": [{"role": "user", "content": "你好，请回复'测试通过'"}]
        }
        resp = requests.post(qianfan_url, headers=headers, json=payload, timeout=30)
        print(f"    \U0001f4ac 状态码: {resp.status_code}, 响应: {resp.text[:200]}")
        if resp.status_code == 200:
            results.append(("qianfan_bearer", API_CREDENTIAL))
    except Exception as e:
        print(f"    \u274c Qianfan异常: {e}")
    
    # 方法6: 拆分为3段
    print("  \U0001f511 方法6: 三段拆分...")
    try:
        parts = API_CREDENTIAL.split("/")
        if len(parts) == 3:
            full_key = f"{parts[0]}/{parts[1]}"
            secret = parts[2]
            token_url = f"https://aip.baidubce.com/oauth/2.0/token?grant_type=client_credentials&client_id={full_key}&client_secret={secret}"
            resp = requests.post(token_url, timeout=30)
            data = resp.json()
            if "access_token" in data:
                print(f"    \u2705 三段拆分成功!")
                results.append(("oauth3", data["access_token"]))
            else:
                print(f"    \u274c 失败: {data.get('error_description', data)}")
    except Exception as e:
        print(f"    \u274c 异常: {e}")
    
    return results


def call_ernie(auth_method, auth_value, messages, temperature=0.8):
    """调用ERNIE模型"""
    if auth_method == "iam" or auth_method == "oauth" or auth_method == "oauth3" or auth_method == "direct_token":
        url = f"{ERNIE_4_URL}?access_token={auth_value}"
        payload = {
            "messages": messages,
            "temperature": temperature,
            "top_p": 0.9,
            "disable_search": False,
            "enable_citation": True,
        }
        try:
            resp = requests.post(url, json=payload, timeout=120)
            data = resp.json()
            if "result" in data:
                return True, data["result"]
            else:
                return False, f"API错误: {json.dumps(data, ensure_ascii=False)[:500]}"
        except Exception as e:
            return False, f"请求异常: {e}"
    elif auth_method == "bearer" or auth_method == "qianfan_bearer":
        if auth_method == "bearer":
            url = f"{ERNIE_4_URL}"
        else:
            url = "https://qianfan.baidubce.com/v2/chat/completions"
        headers = {"Authorization": f"Bearer {auth_value}", "Content-Type": "application/json"}
        payload = {
            "messages": messages,
            "temperature": temperature,
            "top_p": 0.9,
            "disable_search": False,
            "enable_citation": True,
        }
        if auth_method == "qianfan_bearer":
            payload["model"] = "ernie-4.0-8k"
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=120)
            data = resp.json()
            if "result" in data or "choices" in data:
                if "choices" in data:
                    return True, data["choices"][0]["message"]["content"]
                return True, data["result"]
            else:
                return False, f"API错误: {json.dumps(data, ensure_ascii=False)[:500]}"
        except Exception as e:
            return False, f"请求异常: {e}"
    return False, "未知认证方式"


def analyze_stock():
    """分析智谱股票"""
    print()
    print("=" * 60)
    print("  \U0001f4ca AI股票深度分析 - 智谱(02513.HK)")
    print("=" * 60)
    print()
    
    print("  \U0001f511 正在尝试多种认证方式...")
    print()
    results = try_auth_methods()
    
    if not results:
        print()
        print("  \u274c 所有认证方式均失败！")
        print()
        print("  \U0001f4ac 请确认你的百度千帆账号中：")
        print("  1. 已创建'应用'（在千帆控制台 -> 应用接入）")
        print("  2. 应用有ERNIE模型的调用权限")
        print("  3. 账号内有足够余额/免费额度")
        print()
        print("  \U0001f4ce 应用接入地址: https://console.bce.baidu.com/qianfan/ais/console/application")
        return
    
    print()
    print(f"  \u2705 找到 {len(results)} 种可用认证方式，使用第一种...")
    auth_method, auth_value = results[0]
    
    # 构建分析提示词
    messages = [
        {
            "role": "user",
            "content": (
                "你是一个顶级的股票投资分析专家。请对智谱(02513.HK, A股对应301102)进行深度分析。\n\n"
                "请先搜索最新的网络信息，然后从以下维度进行全面分析：\n\n"
                "【第一部分：全球宏观环境扫描】\n"
                "1. 美联储政策动向：当前利率预期（加息/降息）、最新CPI/PPI数据\n"
                "2. 美债走势：10年期和30年期美债收益率变化及对全球资产定价的影响\n"
                "3. 美元指数走势及对新兴市场资金流向的影响\n"
                "4. 国际原油走势：布伦特/WTI原油价格及对通胀的传导\n"
                "5. 比特币等风险资产走势及市场风险偏好变化\n"
                "6. 各主要央行（欧央行、日央行、英央行）最新政策动向\n\n"
                "【第二部分：中美关系对中国AI大模型行业的影响】\n"
                "1. 美国对华AI芯片出口管制最新动态（英伟达H100/B200等）\n"
                "2. 美国对华科技投资限制政策进展\n"
                "3. 中美科技脱钩对中国大模型企业的影响（算力获取、开源生态等）\n"
                "4. 中国国产替代进展（华为昇腾、寒武纪等）\n"
                "5. 中美AI竞争格局对中国AI企业的长期影响\n\n"
                "【第三部分：智谱公司基本面分析】\n"
                "1. 最新技术突破（如GLM-5.1模型表现、开源排名等）\n"
                "2. 商业模式分析（B端/API定价策略、客户留存率、智能体业务）\n"
                "3. 财务数据分析（营收增长、亏损状况、毛利率、现金流）\n"
                "4. 竞争格局（与MiniMax、DeepSeek、月之暗面等对比）\n"
                "5. 近期重大新闻（股价异动、指数纳入、机构评级等）\n\n"
                "【第四部分：关键技术位与走势判断】\n"
                "1. 短期（1-2周）走势判断及关键价位\n"
                "2. 中期（1-3个月）走势判断，重点关注7月解禁影响\n"
                "3. 长期（3-6个月）投资价值评估\n\n"
                "【第五部分：操作建议】\n"
                "1. 已持有者应该如何操作（减仓/持有/加仓）\n"
                "2. 未持有者应该什么时机介入\n"
                "3. 针对7月8日解禁的具体应对策略（何时减仓、减仓比例）\n"
                "4. 止损位和目标位建议\n"
                "5. 未来1-3个月的关键观察节点\n\n"
                "要求：\n"
                "- 必须基于最新的网络搜索结果进行分析\n"
                "- 数据要具体，不要模糊表述\n"
                "- 操作建议要可执行\n"
                "- 风险提示要全面\n"
                "- 使用中文回答，排版清晰"
            )
        }
    ]
    
    print("  \U0001f50d 正在搜索网络最新信息并生成分析...")
    print("  \u23f3 这可能需要30-60秒，请耐心等待")
    print()
    
    start_time = time.time()
    success, result = call_ernie(auth_method, auth_value, messages)
    elapsed = time.time() - start_time
    
    if success:
        print(f"  \u2705 分析完成！耗时 {elapsed:.1f}秒")
        print()
        print("=" * 60)
        print("  \U0001f4ca 智谱(02513.HK) AI深度分析报告")
        print("=" * 60)
        print()
        print(result)
    else:
        print(f"  \u274c 分析失败: {result}")


if __name__ == "__main__":
    print("=" * 60)
    print("  \U0001f916 AI股票分析预测系统 - 测试程序")
    print("  基于百度千帆ERNIE大模型 + 实时网络搜索")
    print("=" * 60)
    
    setup_proxy()
    analyze_stock()
    
    print()
    print("=" * 60)
    print("  \u2705 测试完成")
    print("=" * 60)
    print()
