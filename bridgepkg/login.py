"""抖音网页版扫码登录（收编版）：登录态落在 BRIDGE_WORKDIR/profile 里。

从 E:\\douyin_bridge\\login.py 收编而来（本地补丁(bridgebundle_20261203)）：
- profile / status.json / 日志全部从环境变量 BRIDGE_WORKDIR 推导，
  与 service.py、bridge.py 共用同一工作目录，登录一次全桥复用。

用法（通常由插件命令拉起，手动调试）：
  python bridgepkg/login.py [--wait 300]

行为：
  1. 用独立 profile 启动一个有头 Chromium（不会碰你日常浏览器）
  2. 打开 douyin.com，窗口里会出现登录二维码
  3. 手机抖音扫码确认
  4. 检测到登录 cookie 后写 status.json 并自动关闭窗口
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

BASE = os.environ.get("BRIDGE_WORKDIR") or os.path.join(
    os.path.dirname(HERE), "bridge_workdir"
)
try:
    os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
    os.makedirs(os.path.join(BASE, "profile"), exist_ok=True)
except Exception:
    pass

PROFILE = os.path.join(BASE, "profile")
STATUS = os.path.join(BASE, "status.json")
LOG = os.path.join(BASE, "logs", "login.log")

from playwright.sync_api import sync_playwright  # noqa: E402


def log(msg):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def logged_in(context) -> bool:
    try:
        for c in context.cookies():
            if c.get("name") in ("sessionid", "sessionid_ss") and c.get("value"):
                return True
    except Exception:
        pass
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=int, default=300, help="等待扫码的秒数")
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()

    os.makedirs(PROFILE, exist_ok=True)
    result = {"ok": False, "time": datetime.now().isoformat(), "reason": ""}

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            PROFILE,
            headless=args.headless,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
            locale="zh-CN",
        )
        page = context.pages[0] if context.pages else context.new_page()

        if logged_in(context):
            log("检测到已有登录态，不需要扫码")
            result.update(ok=True, reason="already_logged_in")
        else:
            log("打开 douyin.com，请在窗口里扫码登录（工作目录 %s）" % BASE)
            try:
                page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                log(f"打开页面出错：{e}")
            deadline = time.time() + args.wait
            while time.time() < deadline:
                if logged_in(context):
                    result.update(ok=True, reason="scanned")
                    log("登录成功")
                    break
                time.sleep(3)
            else:
                result.update(ok=False, reason="timeout")
                log("等待超时，未检测到登录")

            try:
                page.screenshot(path=os.path.join(BASE, "last_screen.png"))
            except Exception:
                pass

        try:
            result["cookies"] = len(context.cookies())
        except Exception:
            result["cookies"] = -1
        context.close()

    with open(STATUS, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    log("结果：" + json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
