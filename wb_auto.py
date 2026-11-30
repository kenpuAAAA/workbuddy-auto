#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_auto.py —— 云端 runner 执行：签到 + 派猫猫旅行 + 结果推飞书。

一次运行做两件事；先领已到家的旅行积分，再判断能否派新一趟（今日已派则不派）。
签到与猫猫状态分开汇报；猫猫模块任何异常都不影响签到结论——签到成功即整体成功。

凭证来自 GitHub Secret WB_ACCESS_TOKEN（由本机 refresh_token.py 注入）；
明文 token 只读环境变量，不落盘、不进命令行、不进日志。

接口（以实际客户端请求为准，非网传旧接口名）：
  POST /v2/billing/meter/checkin-activity-status   查签到状态
  POST /v2/billing/meter/daily-checkin             领取签到积分
  GET  /v2/activity/growth/buddy/travel/status     查旅行状态
  POST /v2/activity/growth/buddy/travel/claim      领已到家旅行积分
  GET  /v2/activity/growth/buddy/travel/config     取可派目的地
  POST /v2/activity/growth/buddy/travel/depart     派出一趟
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.request

DEFAULT_ENDPOINT = "https://copilot.tencent.com"   # 与 www.workbuddy.cn 同一服务
REQUEST_TIMEOUT = 20
MAX_RETRY = 3
CODE_NO_NETWORK = -1

# 需要脱敏的键名（命中即无论值多短都遮蔽）
SENSITIVE_KEYS = ("token", "authorization", "cookie", "secret", "password", "key", "ticket")


def log(msg):
    print(msg, flush=True)


def masked(text):
    """打印前脱敏：敏感键整值遮蔽；长字符串保留首尾。"""
    if isinstance(text, dict):
        out = {}
        for k, v in text.items():
            if any(s in k.lower() for s in SENSITIVE_KEYS):
                out[k] = "***MASKED***"
            elif isinstance(v, (dict, list)):
                out[k] = masked(v)
            elif isinstance(v, str) and len(v) > 24:
                out[k] = v[:6] + "***" + v[-4:]
            else:
                out[k] = v
        return out
    if isinstance(text, list):
        return [masked(x) for x in text]
    if isinstance(text, str) and len(text) > 200:
        return text[:200] + "..."
    return text


def jdump(obj):
    return json.dumps(masked(obj), ensure_ascii=False)


def dig(obj, *keys):
    for k in keys:
        if isinstance(obj, dict) and k in obj:
            obj = obj[k]
        else:
            return None
    return obj


def request(url, headers, method="GET", payload=None, retry=True):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    attempt = 0
    while True:
        attempt += 1
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT,
                                        context=ssl.create_default_context()) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(raw)
                except ValueError:
                    return resp.status, {"raw": raw[:300]}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"raw": raw[:300]}
            # 网关偶发 3xx 不是业务结论，退避重试
            if 300 <= e.code < 400 and attempt < MAX_RETRY:
                log("  · 收到 %d 跳转，%.1fs 后重试（%d/%d）" % (e.code, 2.0 * attempt, attempt, MAX_RETRY))
                import time
                time.sleep(2.0 * attempt)
                continue
            return e.code, parsed
        except Exception as e:
            if not retry or attempt >= MAX_RETRY:
                return CODE_NO_NETWORK, {"error": "%s: %s" % (type(e).__name__, e)}
            import time
            log("  · 请求异常，%.1fs 后重试（%d/%d）" % (2.0, attempt, MAX_RETRY))
            time.sleep(2.0)


def get(url, headers):
    return request(url, headers, method="GET")


def post(url, headers, payload=None):
    return request(url, headers, method="POST", payload=payload)


def api_ok(code, body):
    return 200 <= code < 300 and (not isinstance(body, dict) or body.get("code", 0) == 0)


def unwrap(body):
    """统一响应信封 {code,msg,data}；业务字段在 data 内。"""
    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        return body["data"]
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------- 签到

def run_checkin(headers, endpoint):
    """查状态 → 未签才领。返回 (ok, 汇报 dict)。"""
    scode, sbody = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
    log("  [签到-状态] HTTP %s %s" % (scode, jdump(sbody)))

    if scode == CODE_NO_NETWORK:
        return False, {"result": "NETWORK", "report": "网络不可达，签到未完成"}
    if scode in (401, 403):
        return False, {"result": "AUTH", "report": "认证被拒（HTTP %s），请重新运行 refresh_token.py 注入新 token" % scode}
    if not (200 <= scode < 300):
        return False, {"result": "ERROR", "report": "状态接口异常（HTTP %s）" % scode}

    status = unwrap(sbody)
    if status.get("active") is False:
        name = status.get("activity_name")
        return True, {"result": "INACTIVE", "report": "签到活动未开启" + ("（%s）" % name if name else "")}
    if status.get("today_checked_in") in (True, 1):
        return True, {"result": "ALREADY", "report": _fmt_already(status)}

    ccode, cbody = post(endpoint + "/v2/billing/meter/daily-checkin", headers)
    log("  [签到-领取] HTTP %s %s" % (ccode, jdump(cbody)))

    if ccode == CODE_NO_NETWORK:
        return False, {"result": "NETWORK", "report": "领取请求未送达，签到未完成"}
    if ccode in (401, 403):
        return False, {"result": "AUTH", "report": "认证被拒（HTTP %s）" % ccode}

    if _already_checked_in(ccode, cbody):
        _, fresh = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
        return True, {"result": "ALREADY",
                      "report": _fmt_already(unwrap(fresh), via="今日已签过（服务端判定已领取）")}

    credit = dig(unwrap(cbody), "credit")
    if credit is not None:
        _, fresh = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
        s = unwrap(fresh)
        tail = ""
        if s.get("streak_days") is not None:
            tail = "（连续 %s 天%s）" % (s.get("streak_days"),
                                      "，累计 %s 积分" % s.get("total_credits") if s.get("total_credits") is not None else "")
        return True, {"result": "CLAIMED", "credit": credit,
                      "report": "成功领取 %s 积分%s" % (credit, tail)}

    if isinstance(cbody, dict) and ("code" in cbody or "msg" in cbody):
        return False, {"result": "ERROR",
                       "report": "领取失败：%s（HTTP %s）" % (cbody.get("msg") or cbody.get("code"), ccode)}
    return False, {"result": "UNKNOWN", "report": "未识别的领取返回"}


def _already_checked_in(code, body):
    if isinstance(body, dict):
        msg = body.get("msg") or ""
        if body.get("code") in (10001, 1001) or "已签" in msg:
            return True
    return False


def _fmt_already(status, via="今日已签过"):
    parts = []
    for key, label in (("today_credit", "今日 +%s"), ("streak_days", "连续 %s 天"),
                       ("total_credits", "累计 %s 积分")):
        if status.get(key) is not None:
            parts.append(label % status[key])
    return "%s（%s）" % (via, "，".join(parts)) if parts else via


# ---------------------------------------------------------------- 猫猫

def _fmt_eta(arrive_at, server_now):
    if arrive_at is None or server_now is None:
        return ""
    try:
        left = int(arrive_at) - int(server_now)   # 均为秒级，勿混用毫秒
    except (TypeError, ValueError):
        return ""
    if left <= 0:
        return "，已到家待领"
    if left < 3600:
        return "，约 %d 分钟后到家" % max(1, left // 60)
    return "，约 %.1f 小时后到家" % (left / 3600)


def _departed_today(body):
    """兜底判断：服务端 daily_limit_reached 偶发滞后时，用 depart_at 的日期兜底。"""
    depart_at, server_now = body.get("depart_at"), body.get("server_now")
    if not depart_at or not server_now:
        return False
    try:
        from datetime import datetime, timedelta, timezone
        tz = timezone(timedelta(hours=8))   # 服务端为北京时间
        return (datetime.fromtimestamp(int(depart_at), tz).date()
                == datetime.fromtimestamp(int(server_now), tz).date())
    except (TypeError, ValueError, OSError, OverflowError):
        return False


def run_buddy(headers, endpoint):
    """先领已到家的旅行积分，再判断能否派新一趟。任何异常只影响猫猫结论。"""
    base = endpoint + "/v2/activity/growth/buddy/travel"
    notes = []
    scode, sbody = get(base + "/status", headers)
    log("  [猫猫-状态] HTTP %s %s" % (scode, jdump(sbody)))

    if scode == CODE_NO_NETWORK:
        return {"result": "NETWORK", "report": "网络不可达，猫猫未处理", "notes": notes}
    if scode in (401, 403):
        return {"result": "AUTH", "report": "猫猫认证被拒（HTTP %s）" % scode, "notes": notes}
    if not (200 <= scode < 300):
        return {"result": "ERROR", "report": "旅行状态接口异常（HTTP %s）" % scode, "notes": notes}

    body = unwrap(sbody)
    travel = body.get("state")
    daily_limit = bool(body.get("daily_limit_reached"))

    # 1) 已到家 → 先领积分
    if travel == "arrived":
        ccode, cbody = post(base + "/claim", headers, {"record_id": body.get("record_id")})
        log("  [猫猫-领礼物] HTTP %s %s" % (ccode, jdump(cbody)))
        got = dig(unwrap(cbody), "reward_credit")
        if api_ok(ccode, cbody) and got is not None:
            notes.append("领旅行礼物 +%s 积分" % got)
            travel = "idle"      # 领完视为空闲，继续判断能否派出
        else:
            return {"result": "ERROR",
                    "report": "领旅行礼物失败：%s（HTTP %s）" % (dig(cbody, "msg") or "未知", ccode),
                    "notes": notes}

    # 2) 旅行中 → 汇报，不派出
    if travel == "traveling":
        loc = dig(body, "location", "name") or "?"
        notes.append("旅行中（%s%s）" % (loc, _fmt_eta(body.get("arrive_at"), body.get("server_now"))))
        return {"result": "IN_TRIP", "notes": notes, "report": "；".join(notes)}

    # 3) 空闲 → 今日已派则不派
    if travel == "idle":
        if daily_limit or _departed_today(body):
            return {"result": "LIMIT_REACHED", "notes": notes,
                    "report": "；".join(notes + ["今日已派过，不再派出"])}

        kcode, kbody = get(base + "/config", headers)
        log("  [猫猫-目的地] HTTP %s %s" % (kcode, jdump(kbody)))
        locs = dig(unwrap(kbody), "locations") if 200 <= kcode < 300 else None
        if not locs or not isinstance(locs[0], dict):
            return {"result": "ERROR", "report": "未取到可派目的地", "notes": notes}
        loc = locs[0]

        dcode, dbody = post(base + "/depart", headers, {"location_id": loc.get("id")})
        log("  [猫猫-派出] HTTP %s %s" % (dcode, jdump(dbody)))
        if 200 <= dcode < 300:
            depart = unwrap(dbody)
            name = dig(depart, "location", "name") or loc.get("name") or "?"
            dur = depart.get("duration_hours") or dig(depart, "location", "duration_hours")
            notes.append("已派猫猫去%s%s" % (name, "（约 %s 小时后回）" % dur if dur else ""))
            return {"result": "DEPARTED", "notes": notes, "report": "；".join(notes)}

        msg = dig(unwrap(dbody), "msg") or dig(dbody, "msg") or ""
        if "limit" in str(msg).lower() or dcode == 429:
            notes.append("今日旅行名额已用完，不再派出")
            return {"result": "LIMIT_REACHED", "notes": notes, "report": "；".join(notes)}
        return {"result": "ERROR", "notes": notes,
                "report": "派出失败：%s（HTTP %s）" % (msg or "未知", dcode)}

    return {"result": "UNKNOWN_STATE", "notes": notes,
            "report": "；".join(notes) if notes else "未识别的旅行状态：%s" % travel}


# ---------------------------------------------------------------- 飞书

def _feishu_sign(secret, timestamp):
    """飞书自定义机器人签名校验：HMAC-SHA256(timestamp + 换行 + secret)。"""
    import base64
    import hashlib
    import hmac
    string_to_sign = "%s\n%s" % (timestamp, secret)
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def push_feishu(webhook, title, checkin_line, buddy_line, overall_ok, sign_secret=None):
    """推送交互式卡片；签到与猫猫分区块。返回 (ok, reason)。

    sign_secret 非空则按飞书签名校验规则加签（timestamp + sign 写入 payload）；
    为空则走无校验机器人，两种模式兼容。
    """
    import time
    color = "green" if overall_ok else "red"
    lines = [
        "**%s**" % title,
        "",
        "**签到**",
        checkin_line,
        "",
        "**猫猫旅行**",
        buddy_line,
    ]
    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": color, "title": {"tag": "plain_text",
                       "content": "Buddy 加油站 · %s" % ("成功" if overall_ok else "签到未达成")}},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}],
        },
    }
    if sign_secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = _feishu_sign(sign_secret, ts)
        log("  [飞书] 已启用签名校验")
    data = json.dumps(payload).encode("utf-8")
    attempt = 0
    while True:
        attempt += 1
        try:
            req = urllib.request.Request(webhook, data=data, method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15,
                                        context=ssl.create_default_context()) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
                log("  [飞书] HTTP %s %s" % (resp.status, jdump(body)))
                if body.get("code") == 0 or body.get("StatusCode") == 0:
                    return True, ""
                return False, "飞书返回码 %s（19001 多为地址无效；机器人若开签名校验也会失败，建机器人时不要勾选）" % body.get("code", "未知")
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < MAX_RETRY:
                log("  [飞书] HTTP %s，退避后重试（%d/%d）" % (e.code, attempt, MAX_RETRY))
                time.sleep(2.0 * attempt)
                continue
            return False, ("重试 %d 次后仍 HTTP %s" % (MAX_RETRY, e.code) if e.code >= 500
                           else "HTTP %s" % e.code)
        except Exception as e:
            if attempt < MAX_RETRY:
                log("  [飞书] 请求异常，退避后重试（%d/%d）：%s" % (attempt, MAX_RETRY, type(e).__name__))
                time.sleep(2.0 * attempt)
                continue
            return False, "重试 %d 次后仍异常：%s" % (MAX_RETRY, type(e).__name__)


# ---------------------------------------------------------------- 主流程

def main():
    # 兼容两种输入：命令行参数（本地跑通验证）优先，其次环境变量（GitHub Secret）
    token = (os.environ.get("WB_ACCESS_TOKEN")
             or (sys.argv[1] if len(sys.argv) > 1 else None))
    webhook = os.environ.get("FEISHU_WEBHOOK")
    sign_secret = os.environ.get("FEISHU_SIGN_SECRET")
    endpoint = os.environ.get("WB_ENDPOINT") or DEFAULT_ENDPOINT

    if not token:
        log("缺少 WB_ACCESS_TOKEN（本机运行 refresh_token.py 注入 Secret，或作为第一个参数传入）")
        return 2
    if not webhook:
        log("缺少 FEISHU_WEBHOOK：本次只打印日志，不推送飞书")

    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer %s" % token,
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy",
        "X-Product-Code": "workbuddy",
    }

    log("=== 1/2 签到 ===")
    checkin_ok, checkin = run_checkin(headers, endpoint)
    log("  结论：%s" % checkin["report"])

    log("=== 2/2 猫猫旅行 ===")
    # 猫猫独立包裹：任何异常都不影响签到结论
    try:
        buddy = run_buddy(headers, endpoint)
    except Exception as e:
        buddy = {"result": "ERROR", "report": "猫猫模块异常（%s）" % type(e).__name__}
    log("  结论：%s" % buddy.get("report", ""))

    # 整体成败只看签到
    overall_ok = checkin_ok
    checkin_line = ("✅ " if checkin_ok else "❌ ") + checkin["report"]
    buddy_line = ("🐱 " + buddy["report"]) if buddy.get("report") else "🐱 无结论"

    push_ok, push_reason = None, "未配置 FEISHU_WEBHOOK，本次不推送"
    if webhook:
        push_ok, push_reason = push_feishu(webhook, "每日自动化", checkin_line, buddy_line,
                                           overall_ok, sign_secret)

    result = {
        "checkin": dict(ok=checkin_ok, **checkin),
        "buddy": {k: v for k, v in buddy.items() if k != "notes"},
        "push": {"ok": push_ok, "reason": push_reason},
        "overall_ok": overall_ok,
    }
    print("RESULT_JSON " + json.dumps(result, ensure_ascii=False))

    # 结果文件只含结论文案，供 Actions step summary 使用
    result_file = os.environ.get("WB_RESULT_FILE")
    if result_file:
        try:
            push_line = "✅ 已推送到飞书" if push_ok else "❌ 推送失败：%s" % push_reason
            with open(result_file, "w", encoding="utf-8") as f:
                f.write("| 项目 | 结论 |\n| --- | --- |\n")
                f.write("| 签到 | %s |\n" % checkin_line)
                f.write("| 猫猫旅行 | %s |\n" % buddy_line)
                f.write("| 飞书推送 | %s |\n" % push_line)
                f.write("| 整体 | %s |\n" % ("成功（签到已达成）" if overall_ok else "失败（签到未达成）"))
        except OSError as e:
            log("结果文件写入失败：%s" % e)

    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
