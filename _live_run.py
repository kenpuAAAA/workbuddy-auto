#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地一次性验收驱动：内存解密 token → 直接调用 wb_auto.main()。

token 不进 argv、不进环境变量、不落盘、不进日志；wb_auto 内部对返回脱敏。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import refresh_token
import wb_auto

# 本地验收没有飞书 webhook secret，跳过推送；只验证签到+猫猫的真实接口调用
os.environ.pop("FEISHU_WEBHOOK", None)

token = refresh_token.export_token()          # 明文只在内存
os.environ["WB_ACCESS_TOKEN"] = token
code = wb_auto.main()
token = None                                  # 用后即弃
sys.exit(code)
