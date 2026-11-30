#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线自检：本地 mock WorkBuddy API + mock 飞书 webhook，零副作用验证全链路。

覆盖四个场景：
  1. already_in_trip  签到已领 / 猫猫旅行中 → 不重复签、不重派
  2. claim_then_depart 签到未领 + 猫猫已到家 → 领积分后再派新一趟
  3. buddy_failure    签到成功但猫猫接口 500 → 整体仍成功（签到为准）
  4. checkin_failure  签到接口 500 → 整体失败，卡片红色

token 为假值，仅用于确认不会泄漏到日志/卡片；不发任何真实网络请求。
"""
import contextlib
import io
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import wb_auto  # noqa: E402

MOCK_TOKEN = "SELFCHECK_FAKE_VALUE_NOT_A_REAL_TOKEN"
STATE = {"scenario": ""}
CARDS = []

STATUS_OK = lambda data: {"code": 0, "msg": "OK", "requestId": "mock-req-id", "data": data}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._route()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        self._route(body)

    def _route(self, body=b""):
        path = urlparse(self.path).path
        name = STATE["scenario"]
        now = int(time.time())

        if path == "/__feishu__":
            CARDS.append(json.loads(body or b"{}"))
            return self._send(200, {"code": 0, "StatusCode": 0, "msg": "ok"})

        if path == "/v2/billing/meter/checkin-activity-status":
            if name == "checkin_failure":
                return self._send(500, {"code": 5000, "msg": "mock boom"})
            checked = name != "claim_then_depart"
            return self._send(200, STATUS_OK({
                "active": True, "today_checked_in": checked,
                "streak_days": 10, "today_credit": 100, "total_credits": 1000,
                "theme_name": "Buddy加油站",
            }))

        if path == "/v2/billing/meter/daily-checkin":
            return self._send(200, STATUS_OK({"credit": 100}))

        travel = "/v2/activity/growth/buddy/travel"
        if path == travel + "/status":
            if name == "buddy_failure":
                return self._send(500, {"code": 5000, "msg": "mock boom"})
            if name == "claim_then_depart":
                return self._send(200, STATUS_OK({
                    "state": "arrived", "record_id": "rec_mock",
                    "reward_credit": 10, "daily_limit_reached": False,
                }))
            return self._send(200, STATUS_OK({
                "state": "traveling", "daily_limit_reached": True,
                "location": {"name": "异人之下"},
                "arrive_at": now + 5400, "server_now": now,
            }))

        if path == travel + "/claim":
            return self._send(200, STATUS_OK({"reward_credit": 10}))

        if path == travel + "/config":
            return self._send(200, STATUS_OK({
                "locations": [{"id": 5, "name": "异人之下", "duration_hours_max": 4}],
            }))

        if path == travel + "/depart":
            return self._send(200, STATUS_OK({
                "state": "traveling", "location": {"name": "异人之下"},
                "depart_at": now, "arrive_at": now + 14400,
                "server_now": now, "duration_hours": 4,
            }))

        return self._send(404, {"code": 404, "msg": "mock route not found: " + path})


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port

    os.environ["WB_ACCESS_TOKEN"] = MOCK_TOKEN
    os.environ["WB_ENDPOINT"] = base
    os.environ["FEISHU_WEBHOOK"] = base + "/__feishu__"
    os.environ.pop("WB_RESULT_FILE", None)

    cases = [
        ("already_in_trip", "ALREADY", "IN_TRIP", True, "green"),
        ("claim_then_depart", "CLAIMED", "DEPARTED", True, "green"),
        ("buddy_failure", "ALREADY", "ERROR", True, "green"),
        ("checkin_failure", "ERROR", "IN_TRIP", False, "red"),
    ]

    fails = []
    for name, ck_expect, buddy_expect, overall_expect, color in cases:
        STATE["scenario"] = name
        CARDS.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = wb_auto.main()
        out = buf.getvalue()

        def check(cond, label):
            if not cond:
                fails.append("%s: %s" % (name, label))

        check(("RESULT_JSON " in out), "缺少 RESULT_JSON")
        result = {}
        for line in out.splitlines():
            if line.startswith("RESULT_JSON "):
                result = json.loads(line[len("RESULT_JSON "):])
        check(result.get("checkin", {}).get("result") == ck_expect,
              "签到结论 %s != %s" % (result.get("checkin", {}).get("result"), ck_expect))
        check(result.get("buddy", {}).get("result") == buddy_expect,
              "猫猫结论 %s != %s" % (result.get("buddy", {}).get("result"), buddy_expect))
        check(result.get("overall_ok") is overall_expect, "整体结论不符")
        check(result.get("push", {}).get("ok") is True, "飞书推送未成功")
        check(len(CARDS) == 1, "飞书卡片数量 %d != 1" % len(CARDS))
        check(code == (0 if overall_expect else 1), "退出码 %d 不符" % code)
        check(MOCK_TOKEN not in out, "token 泄漏到日志")
        check(MOCK_TOKEN not in json.dumps(CARDS), "token 泄漏到飞书卡片")

        card = CARDS[0] if CARDS else {}
        check(card.get("msg_type") == "interactive", "飞书卡片类型错误")
        check(card.get("card", {}).get("header", {}).get("template") == color,
              "卡片颜色 %s != %s" % (
                  card.get("card", {}).get("header", {}).get("template"), color))
        content = card.get("card", {}).get("elements", [{}])[0].get("text", {}).get("content", "")
        check("**签到**" in content and "**猫猫旅行**" in content, "签到/猫猫未分区块")
        check(MOCK_TOKEN not in content, "token 泄漏到卡片正文")

        print("[%s] 签到=%s 猫猫=%s 整体=%s 推送=%s" % (
            name, ck_expect, buddy_expect,
            "成功" if overall_expect else "失败", "OK"))
        print("  卡片正文：\n    " + content.replace("\n", "\n    "))

    srv.shutdown()
    print("\n" + ("自检全部通过（4/4 场景，含飞书推送与失败降级）" if not fails
                  else "自检失败：\n  " + "\n  ".join(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
