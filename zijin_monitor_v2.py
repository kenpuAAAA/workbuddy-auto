#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""zijin_monitor.py —— 紫金矿业 A股(601899.SH) 实时买卖信号监控。

零第三方依赖，仅用标准库。数据源：东方财富公开行情接口（GitHub Actions 内可用）。
每个交易日按规则扫描行情与日 K 线，计算技术指标，命中买/卖/异动信号时推送到微信。

用法：
    python zijin_monitor.py                 # 自动按北京时间判断时段，非交易时段跳过
    python zijin_monitor.py --force         # 强制跑一次（手动验证用，忽略时段限制）
    python zijin_monitor.py --mode review   # 收盘复盘模式
    python zijin_monitor.py --dry-run       # 只打印结论与卡片，不推送

微信推送（三选一配置即可，均未配置则只打印日志）：
    WECHAT_PUSHPLUS_TOKEN   PushPlus token（推荐，个人微信，免费）
    WECHAT_SERVERCHAN_KEY   Server酱 Turbo 的 sendkey
    WECHAT_WECOM_WEBHOOK    企业微信群机器人 webhook（含 key=...）

其他环境变量（均可省略，有默认值）：
    ZIJIN_COST            你的持仓成本价（元），配了才启用成本止盈/止损/动态止盈
    ZIJIN_STATE_FILE      状态文件路径，默认 .zijin_state.json
    ZIJIN_DEDUP_MIN       同一信号去重分钟数，默认 30
    ZIJIN_TP_TRIGGER      动态止盈启动盈利%，默认 5
    ZIJIN_TP_DRAWDOWN     动态止盈回撤%，默认 10
    ZIJIN_TAKE_PROFIT     成本止盈%，默认 15
    ZIJIN_STOP_LOSS       成本止损%，默认 -8

技术指标说明：用「前复权」日 K 线计算，避免除权跳空污染均线；实时现价用不复权价，
成本价比较用实时价。两者在没有除权的当下是一致的。

⚠️ 免责声明：本程序输出的是量化「信号」，不是买卖指令，不构成投资建议。
市场有风险，投资需谨慎，最终决策由人做出。
"""

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CODE = "601899"
SECID = "1.601899"          # 1=上交所，0=深交所
NAME = "紫金矿业"

QUOTE_URL = ("https://push2.eastmoney.com/api/qt/stock/get"
             "?secid=%s&fields=f43,f44,f45,f46,f47,f48,f50,f57,f58,f60,f168,f169,f170" % SECID)
KLINE_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
             "?secid=%s&fields1=f1,f2,f3,f4,f5,f6"
             "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
             "&klt=101&fqt=1&beg=0&end=20500101&lmt=160" % SECID)

CST = timezone(timedelta(hours=8))   # 北京时间
REQUEST_TIMEOUT = 20
MAX_RETRY = 3
SCALE = 100.0                        # 东方财富价格字段放大 100 倍


# ---------------------------------------------------------------- 工具

def log(msg):
    print(msg, flush=True)


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False)


def _fetch_urllib(url):
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; zijin-monitor/1.0)",
    })
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT,
                                context=ssl.create_default_context()) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _fetch_curl(url):
    """兜底通道：某些本机代理环境下 urllib 的 HTTPS 会被断连，curl 正常。"""
    import subprocess
    out = subprocess.check_output(
        ["curl", "-s", "--max-time", str(REQUEST_TIMEOUT), url],
        stderr=subprocess.STDOUT,
    )
    return json.loads(out.decode("utf-8", "replace"))


def fetch_json(url):
    """带重试的 GET；urllib 优先，失败切 curl；返回 dict，全失败抛异常。"""
    last = None
    for attempt in range(1, MAX_RETRY + 1):
        for name, fn in (("urllib", _fetch_urllib), ("curl", _fetch_curl)):
            try:
                return fn(url)
            except Exception as e:
                last = e
        if attempt < MAX_RETRY:
            log("  · 取数失败，%.1fs 后重试（%d/%d）：%s" % (2.0 * attempt, attempt, MAX_RETRY, type(last).__name__))
            time.sleep(2.0 * attempt)
    raise last


# ---------------------------------------------------------------- 行情

def get_quote():
    """实时行情：现价/涨跌幅/量额/换手/量比等。"""
    raw = fetch_json(QUOTE_URL)
    d = raw.get("data") or {}
    if d.get("f57") != CODE:
        raise RuntimeError("行情返回代码不符：%s" % d.get("f57"))
    def num(k, scale=1.0):
        v = d.get(k)
        return None if v in (None, "-") else float(v) / scale
    return {
        "code": CODE,
        "name": d.get("f58") or NAME,
        "price": num("f43", SCALE),
        "high": num("f44", SCALE),
        "low": num("f45", SCALE),
        "open": num("f46", SCALE),
        "prev_close": num("f60", SCALE),
        "volume": num("f47"),          # 手
        "amount": num("f48"),          # 元
        "change": num("f169", SCALE),  # 元
        "change_pct": num("f170", SCALE),  # %
        "turnover": num("f168", SCALE),    # 换手率 %
        "vol_ratio": num("f50", SCALE),    # 量比
        "asof": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S") + " 北京时间",
    }


def get_kline():
    """前复权日 K，返回按日期升序的 list[dict]。"""
    raw = fetch_json(KLINE_URL)
    d = raw.get("data") or {}
    rows = d.get("klines") or []
    out = []
    for line in rows:
        p = line.split(",")
        if len(p) < 11:
            continue
        try:
            out.append({
                "date": p[0],
                "open": float(p[1]), "close": float(p[2]),
                "high": float(p[3]), "low": float(p[4]),
                "volume": float(p[5]), "amount": float(p[6]),
                "amplitude": float(p[7]), "change_pct": float(p[8]),
                "change": float(p[9]), "turnover": float(p[10]),
            })
        except ValueError:
            continue
    if len(out) < 130:
        raise RuntimeError("K 线数据不足（仅 %d 条），无法计算长均线" % len(out))
    return out


# ---------------------------------------------------------------- 指标

def calc_ma(vals, n):
    out = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def calc_ema(vals, n):
    out = []
    k = 2.0 / (n + 1)
    prev = None
    for v in vals:
        prev = v if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def calc_rsi(closes, period=14):
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = [0.0] * len(closes)
    losses = [0.0] * len(closes)
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains[i] = max(d, 0.0)
        losses[i] = max(-d, 0.0)
    ag = sum(gains[1:period + 1]) / period
    al = sum(losses[1:period + 1]) / period
    out[period] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(period + 1, len(closes)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def calc_macd(closes):
    dif = [a - b for a, b in zip(calc_ema(closes, 12), calc_ema(closes, 26))]
    dea = calc_ema(dif, 9)
    hist = [2 * (a - b) for a, b in zip(dif, dea)]
    return dif, dea, hist


def calc_kdj(highs, lows, closes, n=9):
    k = [None] * len(closes)
    d = [None] * len(closes)
    j = [None] * len(closes)
    pk, pd = 50.0, 50.0
    for i in range(len(closes)):
        if i < n - 1:
            continue
        hh = max(highs[i - n + 1:i + 1])
        ll = min(lows[i - n + 1:i + 1])
        rsv = 50.0 if hh == ll else (closes[i] - ll) / (hh - ll) * 100.0
        pk = (2 * pk + rsv) / 3.0
        pd = (2 * pd + pk) / 3.0
        k[i], d[i], j[i] = pk, pd, 3 * pk - 2 * pd
    return k, d, j


def calc_boll(closes, n=20, width=2.0):
    mid = [None] * len(closes)
    up = [None] * len(closes)
    low = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        win = closes[i - n + 1:i + 1]
        m = sum(win) / n
        sd = (sum((x - m) ** 2 for x in win) / n) ** 0.5
        mid[i], up[i], low[i] = m, m + width * sd, m - width * sd
    return mid, up, low


def enrich(klines):
    """给每根 K 线附加指标；返回同一 list（原地）。"""
    closes = [x["close"] for x in klines]
    highs = [x["high"] for x in klines]
    lows = [x["low"] for x in klines]
    vols = [x["volume"] for x in klines]
    ma5, ma10, ma20, ma60, ma120 = (calc_ma(closes, n) for n in (5, 10, 20, 60, 120))
    rsi = calc_rsi(closes, 14)
    dif, dea, hist = calc_macd(closes)
    k, d, j = calc_kdj(highs, lows, closes, 9)
    mid, up, low = calc_boll(closes, 20, 2.0)
    vma5 = calc_ma(vols, 5)

    for i, x in enumerate(klines):
        x.update({
            "ma5": ma5[i], "ma10": ma10[i], "ma20": ma20[i],
            "ma60": ma60[i], "ma120": ma120[i],
            "rsi": rsi[i], "dif": dif[i], "dea": dea[i], "macd": hist[i],
            "k": k[i], "d": d[i], "j": j[i],
            "boll_mid": mid[i], "boll_up": up[i], "boll_low": low[i],
            "vma5": vma5[i],
        })
    return klines


# ---------------------------------------------------------------- 状态

def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            s = json.load(f)
        if isinstance(s, dict):
            s.setdefault("last_signals", {})
            s.setdefault("trailing", {"active": False, "peak": None})
            return s
    except Exception:
        pass
    return {"last_signals": {}, "trailing": {"active": False, "peak": None}}


def save_state(path, state):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        return True
    except OSError as e:
        log("状态写入失败：%s" % e)
        return False


# ---------------------------------------------------------------- 信号

def cross(prev_a, prev_b, a, b):
    """判断 a 是否上穿/下穿 b。返回 1(金叉) / -1(死叉) / 0。"""
    if None in (prev_a, prev_b, a, b):
        return 0
    if prev_a <= prev_b and a > b:
        return 1
    if prev_a >= prev_b and a < b:
        return -1
    return 0


def sig(key, side, name, detail):
    return {"key": key, "side": side, "name": name, "detail": detail}


def detect_signals(quote, kl, state, cfg):
    """返回信号列表。kl 为 enrich 后的 K 线；最后一根用实时价刷新。"""
    out = []
    cur = kl[-1]
    prev = kl[-2]
    price = quote["price"]
    cost = cfg["cost"]

    # 用实时价刷新当日收盘，让盘中指标跟随最新价
    cur_close = cur["close"]
    if price and quote["asof"][:10] == cur["date"]:
        ratio = price / cur_close if cur_close else 1.0
        for f in ("high", "low", "close"):
            cur[f] = cur[f] * ratio
        cur["close"] = price
        cur["change_pct"] = quote.get("change_pct")
        cur["volume"] = quote.get("volume") or cur["volume"]
    # 重算受影响的指标（简化：对最后一根按新价重算关键值）
    closes = [x["close"] for x in kl]
    highs = [x["high"] for x in kl]
    lows = [x["low"] for x in kl]
    rsi_all = calc_rsi(closes, 14)
    dif_all, dea_all, _ = calc_macd(closes)
    k_all, d_all, j_all = calc_kdj(highs, lows, closes, 9)
    ma5_all, ma10_all = calc_ma(closes, 5), calc_ma(closes, 10)
    ma20_all, ma60_all, ma120_all = (calc_ma(closes, n) for n in (20, 60, 120))
    b_mid, b_up, b_low = calc_boll(closes, 20, 2.0)
    vma5_all = calc_ma([x["volume"] for x in kl], 5)
    p = len(kl) - 1
    rsi, dif, dea = rsi_all[p], dif_all[p], dea_all[p]
    kk, dd, jj = k_all[p], d_all[p], j_all[p]
    ma5, ma10, ma20 = ma5_all[p], ma10_all[p], ma20_all[p]
    ma60, ma120, vma5 = ma60_all[p], ma120_all[p], vma5_all[p]

    # ---- 买入信号 ----
    if rsi is not None and rsi < cfg["rsi_low"]:
        out.append(sig("rsi_oversold", "buy", "RSI 超卖",
                       "RSI(14)=%.1f < %d，短线超卖" % (rsi, cfg["rsi_low"])))
    if cross(k_all[p - 1], d_all[p - 1], kk, dd) == 1 and kk is not None and kk < 40:
        out.append(sig("kdj_golden", "buy", "KDJ 低位金叉",
                       "K=%.1f 上穿 D=%.1f（K<40 低位）" % (kk, dd)))
    if cross(dif_all[p - 1], dea_all[p - 1], dif, dea) == 1:
        out.append(sig("macd_golden", "buy", "MACD 金叉",
                       "DIF=%.3f 上穿 DEA=%.3f" % (dif, dea)))
    if cross(ma5_all[p - 1], ma10_all[p - 1], ma5, ma10) == 1:
        out.append(sig("ma_golden", "buy", "均线金叉",
                       "MA5=%.2f 上穿 MA10=%.2f" % (ma5, ma10)))
    # 回踩中长期均线获支撑
    for label, m in (("MA60", ma60), ("MA120", ma120)):
        if m and cur["low"] <= m * 1.015 and price >= m * 0.995 and vma5 and cur["volume"] < vma5 * 1.2:
            out.append(sig("pullback_" + label, "buy", "回踩 %s 缩量获支撑" % label,
                           "最低 %.2f 触及 %s=%.2f，收盘站上且缩量" % (cur["low"], label, m)))
    # 布林下轨支撑
    if b_low[p] and cur["low"] <= b_low[p] * 1.01 and price >= b_low[p]:
        out.append(sig("boll_lower", "buy", "布林下轨支撑",
                       "下轨=%.2f，最低 %.2f 触及后收回" % (b_low[p], cur["low"])))
    # 放量突破 20 日新高
    prev_high = max(x["close"] for x in kl[-21:-1])
    if price > prev_high and vma5 and cur["volume"] >= vma5 * 1.5:
        out.append(sig("volume_breakout", "buy", "放量突破前高",
                       "现价 %.2f 破 20 日高 %.2f，量能≥1.5×5日均量" % (price, prev_high)))

    # ---- 卖出信号 ----
    if rsi is not None and rsi > cfg["rsi_high"]:
        out.append(sig("rsi_overbought", "sell", "RSI 超买",
                       "RSI(14)=%.1f > %d，短线超买" % (rsi, cfg["rsi_high"])))
    if cross(k_all[p - 1], d_all[p - 1], kk, dd) == -1 and kk is not None and kk > 60:
        out.append(sig("kdj_death", "sell", "KDJ 高位死叉",
                       "K=%.1f 下穿 D=%.1f（K>60 高位）" % (kk, dd)))
    if cross(dif_all[p - 1], dea_all[p - 1], dif, dea) == -1:
        out.append(sig("macd_death", "sell", "MACD 死叉",
                       "DIF=%.3f 下穿 DEA=%.3f" % (dif, dea)))
    if cross(ma5_all[p - 1], ma10_all[p - 1], ma5, ma10) == -1:
        out.append(sig("ma_death", "sell", "均线死叉",
                       "MA5=%.2f 下穿 MA10=%.2f" % (ma5, ma10)))
    # 放量滞涨 / 跌破 MA20
    if vma5 and cur["volume"] >= vma5 * 2 and abs(quote.get("change_pct") or 0) < 1:
        out.append(sig("volume_stall", "sell", "放量滞涨",
                       "量能≥2×5日均量但涨幅仅 %.2f%%，警惕派发" % (quote.get("change_pct") or 0)))
    if ma20 and price < ma20 and vma5 and cur["volume"] >= vma5 * 1.5:
        out.append(sig("break_ma20", "sell", "放量跌破 MA20",
                       "现价 %.2f < MA20=%.2f 且放量" % (price, ma20)))

    # ---- 成本相关（需配置成本价）----
    if cost:
        gain = (price / cost - 1) * 100.0
        if gain >= cfg["take_profit"]:
            out.append(sig("cost_take_profit", "sell", "成本止盈",
                           "现价 %.2f 较成本 %.2f 盈利 %.1f%% ≥ %d%%" %
                           (price, cost, gain, cfg["take_profit"])))
        if gain <= cfg["stop_loss"]:
            out.append(sig("cost_stop_loss", "sell", "成本止损",
                           "现价 %.2f 较成本 %.2f 亏损 %.1f%% ≤ %d%%" %
                           (price, cost, gain, cfg["stop_loss"])))
        # 动态止盈：盈利达 trigger 后启动追踪，从峰值回撤 drawdown 触发
        tr = state.get("trailing", {})
        peak = tr.get("peak")
        if gain >= cfg["tp_trigger"]:
            if not tr.get("active") or peak is None or price > peak:
                tr["active"] = True
                tr["peak"] = price
                peak = price
        if tr.get("active") and peak:
            dd_pct = (price / peak - 1) * 100.0
            if dd_pct <= -cfg["tp_drawdown"]:
                out.append(sig("trailing_stop", "sell", "动态止盈触发",
                               "自峰值 %.2f 回撤 %.1f%% ≥ %d%%（盈利 protect）" %
                               (peak, dd_pct, cfg["tp_drawdown"])))
                tr["active"] = False      # 触发后重置，避免连续推送
        state["trailing"] = tr

    # ---- 通用异动 ----
    if abs(quote.get("change_pct") or 0) >= cfg["move_pct"]:
        out.append(sig("daily_move", "alert", "日内大幅波动",
                       "涨跌幅 %.2f%%（阈值 ±%d%%）" % (quote.get("change_pct") or 0, cfg["move_pct"])))
    if quote.get("vol_ratio") and quote["vol_ratio"] >= 2.0:
        out.append(sig("vol_ratio", "alert", "量比异动",
                       "量比 %.2f ≥ 2.0" % quote["vol_ratio"]))

    return out


def apply_dedup(signals, state, dedup_min, now):
    fresh = []
    for s in signals:
        last = state["last_signals"].get(s["key"])
        if last:
            try:
                t = datetime.fromisoformat(last)
                if now - t < timedelta(minutes=dedup_min):
                    continue
            except ValueError:
                pass
        fresh.append(s)
        state["last_signals"][s["key"]] = now.isoformat()
    return fresh


# ---------------------------------------------------------------- 微信推送

def _post(url, data, as_json=True):
    """POST 请求；data 为 dict（转 JSON）或 str（原样）。返回解析后的 dict。"""
    if as_json:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        ctype = "application/json"
    else:
        payload = data.encode("utf-8")
        ctype = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=payload, method="POST",
                                 headers={"Content-Type": ctype, "User-Agent": "zijin-monitor/2.0"})
    with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def push_pushplus(token, title, content):
    """PushPlus：关注公众号获取 token，POST /send 即推送到个人微信。"""
    body = _post("https://www.pushplus.plus/send", {
        "token": token, "title": title, "content": content,
        "template": "markdown", "channel": "wechat",
    })
    ok = body.get("code") == 200
    return ok, body


def push_serverchan(key, title, content):
    """Server酱 Turbo：用 sendkey 调用，desp 支持 Markdown。urllib 优先，SSL 失败切 curl。"""
    import urllib.parse
    url = "https://sctapi.ftqq.com/%s.send" % key
    payload = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    # 通道1：urllib
    try:
        req = urllib.request.Request(url, data=payload, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded",
                                              "User-Agent": "zijin-monitor/2.0"})
        with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        return body.get("code") == 0, body
    except Exception as e1:
        log("  · urllib 推送失败(%s)，切 curl 兜底" % type(e1).__name__)
    # 通道2：curl 兜底（绕过本机 SSL 证书问题）
    import subprocess
    out = subprocess.check_output([
        "curl", "-s", "--max-time", "15", "-X", "POST", url,
        "--data-urlencode", "title=" + title,
        "--data-urlencode", "desp=" + content,
    ], stderr=subprocess.STDOUT)
    body = json.loads(out.decode("utf-8", "replace"))
    return body.get("code") == 0, body


def push_wecom(webhook, title, content):
    """企业微信群机器人：msgtype=markdown。"""
    body = _post(webhook, {"msgtype": "markdown", "markdown": {"content": "**%s**\n\n%s" % (title, content)}})
    ok = body.get("errcode") == 0
    return ok, body


def push_wechat(title, content, cfg):
    """按配置顺序推送微信；返回 (是否推送, 成功与否, 通道说明)。"""
    if cfg.get("pushplus_token"):
        ok, body = push_pushplus(cfg["pushplus_token"], title, content)
        return True, ok, "PushPlus: %s" % jdump(body)
    if cfg.get("serverchan_key"):
        ok, body = push_serverchan(cfg["serverchan_key"], title, content)
        return True, ok, "Server酱: %s" % jdump(body)
    if cfg.get("wecom_webhook"):
        ok, body = push_wecom(cfg["wecom_webhook"], title, content)
        return True, ok, "企业微信: %s" % jdump(body)
    return False, False, "未配置任何微信推送通道"


def build_card(quote, signals, mode):
    side_cn = {"buy": "🟢 买入信号", "sell": "🔴 卖出信号", "alert": "⚠️ 异动提醒"}
    lines = [
        "**紫金矿业 A股 601899.SH · %s**" % ("收盘复盘" if mode == "review" else "盘中监控"),
        "现价 **%.2f** 元，涨跌 **%.2f%%**（%s）" %
        (quote["price"], quote.get("change_pct") or 0, quote["asof"]),
        "",
    ]
    for side in ("buy", "sell", "alert"):
        group = [s for s in signals if s["side"] == side]
        if not group:
            continue
        lines.append("**%s**" % side_cn[side])
        for s in group:
            lines.append("- %s：%s" % (s["name"], s["detail"]))
        lines.append("")
    if not signals:
        lines.append("今日未触发买卖信号，继续观察。")
        lines.append("")
    lines.append("> 量化信号仅供参考，不构成投资建议。市场有风险，投资需谨慎。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 时段

def in_trading_window(now):
    """北京时间：工作日 09:25–11:30、13:00–15:05 之间返回 True。"""
    if now.weekday() >= 5:
        return False, "周末休市"
    hm = now.hour * 60 + now.minute
    if 9 * 60 + 25 <= hm <= 11 * 60 + 30:
        return True, "早盘"
    if 13 * 60 <= hm <= 15 * 60 + 5:
        return True, "午盘"
    return False, "非交易时段"


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略时段限制强制运行")
    ap.add_argument("--mode", choices=["scan", "review"], default="scan")
    ap.add_argument("--dry-run", action="store_true", help="不推送，只打印")
    args = ap.parse_args()

    cfg = {
        "cost": float(os.environ["ZIJIN_COST"]) if os.environ.get("ZIJIN_COST") else None,
        "rsi_low": int(os.environ.get("ZIJIN_RSI_LOW", "30")),
        "rsi_high": int(os.environ.get("ZIJIN_RSI_HIGH", "70")),
        "take_profit": float(os.environ.get("ZIJIN_TAKE_PROFIT", "15")),
        "stop_loss": float(os.environ.get("ZIJIN_STOP_LOSS", "-8")),
        "tp_trigger": float(os.environ.get("ZIJIN_TP_TRIGGER", "5")),
        "tp_drawdown": float(os.environ.get("ZIJIN_TP_DRAWDOWN", "10")),
        "move_pct": float(os.environ.get("ZIJIN_MOVE_PCT", "4")),
        "dedup_min": int(os.environ.get("ZIJIN_DEDUP_MIN", "30")),
        "pushplus_token": os.environ.get("WECHAT_PUSHPLUS_TOKEN"),
        "serverchan_key": os.environ.get("WECHAT_SERVERCHAN_KEY"),
        "wecom_webhook": os.environ.get("WECHAT_WECOM_WEBHOOK"),
    }
    state_path = os.environ.get("ZIJIN_STATE_FILE", ".zijin_state.json")
    now = datetime.now(CST)
    if not args.force:
        ok, why = in_trading_window(now)
        if not ok and args.mode != "review":
            log("跳过：%s（%s）" % (why, now.strftime("%Y-%m-%d %H:%M:%S")))
            save_state(state_path, load_state(state_path))
            print("RESULT_JSON " + jdump({"skipped": True, "reason": why, "signals": []}))
            return 0

    log("=== 抓取行情 ===")
    try:
        quote = get_quote()
        kl = enrich(get_kline())
    except Exception as e:
        log("取数失败：%s: %s" % (type(e).__name__, e))
        print("RESULT_JSON " + jdump({"error": "%s: %s" % (type(e).__name__, e), "signals": []}))
        return 1
    log("现价 %.2f，涨跌 %.2f%%，K线 %d 条" % (quote["price"], quote.get("change_pct") or 0, len(kl)))

    state = load_state(state_path)
    signals = detect_signals(quote, kl, state, cfg)
    fresh = apply_dedup(signals, state, cfg["dedup_min"], now)
    save_state(state_path, state)
    log("命中信号 %d 条，去重后 %d 条" % (len(signals), len(fresh)))
    for s in fresh:
        log("  [%s] %s：%s" % (s["side"], s["name"], s["detail"]))

    result = {
        "skipped": False, "quote": quote,
        "signals": [{"side": s["side"], "name": s["name"]} for s in fresh],
        "pushed": False,
    }
    channel_cfg = (cfg["pushplus_token"] or cfg["serverchan_key"] or cfg["wecom_webhook"])
    # 推送条件：命中信号 → 推；收盘复盘模式 → 即使无信号也推一条状态播报
    should_push = bool(fresh) or (args.mode == "review")
    if should_push:
        content = build_card(quote, fresh, args.mode)
        if fresh:
            title = "紫金矿业 601899 · %s提醒" % ("买卖" if any(s["side"] != "alert" for s in fresh) else "异动")
        else:
            title = "紫金矿业 601899 · 收盘播报"
        if args.dry_run or not channel_cfg:
            log("--- 微信消息（%s）---" % ("dry-run" if args.dry_run else "未配置推送通道"))
            log(content)
        else:
            try:
                attempted, ok, detail = push_wechat(title, content, cfg)
                result["pushed"] = ok if attempted else False
                log("微信推送：%s %s" % ("成功" if ok else "失败/未配置", detail))
            except Exception as e:
                log("微信推送异常：%s: %s" % (type(e).__name__, e))
    print("RESULT_JSON " + jdump(result))
    result_file = os.environ.get("ZIJIN_RESULT_FILE")
    if result_file:
        try:
            with open(result_file, "w", encoding="utf-8") as f:
                f.write("```json\n" + jdump(result) + "\n```\n")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
