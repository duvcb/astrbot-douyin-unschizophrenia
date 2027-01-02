"""抖音桥常驻服务（收编版）：本地 HTTP 接口，供插件调用。

从 E:\\douyin_bridge\\service.py 收编而来（本地补丁(bridgebundle_20261203)）：
- 工作目录从环境变量 BRIDGE_WORKDIR 读，默认落在插件目录旁的 bridge_workdir/
  （profile、日志、status.json 都在那里）；不再写死 E 盘。
- 端口从 BRIDGE_PORT 读（默认 9003）；插件拉起时按面板 bridge_url 的端口传。
- 单实例锁和原版一致：先绑端口，绑不上说明已有一份在跑，直接退出。

启动（通常由插件自动拉起，手动调试）：
  python bridgepkg/service.py

接口与原版一致（GET /health /reload /back_feed /feed /video_file /resolve_link
/post_detail /video_id /comments_by_id /dm/*，POST /dm/send /dm/send_image
/like /comments /share_comment /share）。
本地补丁(login_own_window_20261229)：新增 POST /login/start —— 让后台桥自己的
浏览器窗口显示抖音登录页（不再另开 login.py）；/health 顺带把扫码结果写入
status.json（scanned / timeout）。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# 本地补丁(bridge_proto_20270102)：桥接口协议版本。
# 2 = /health 报告 api_version，且带整轮任务占用牌接口（POST /task/acquire、/task/release）。
BRIDGE_API_VERSION = 2
BRIDGE_SERVICE_ID = "douyin-bridge"

# 工作目录：profile/日志/status 都在这；显式传入优先，缺省落到包旁边的 bridge_workdir
BASE = os.environ.get("BRIDGE_WORKDIR") or os.path.join(
    os.path.dirname(HERE), "bridge_workdir"
)
try:
    os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
    os.makedirs(os.path.join(BASE, "profile"), exist_ok=True)
except Exception:
    pass

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

LOG = os.path.join(BASE, "logs", "service.log")


def log(*a):
    line = datetime.now().strftime("[%H:%M:%S] ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _write_login_status(ok: bool, reason: str, started_epoch: float, bridge=None) -> None:
    """把扫码结果写成与 login.py 同格式的 status.json（临时文件 + os.replace）。

    本地补丁(login_own_window_20261229)：登录窗口现在就是后台桥自己的窗口，
    由 /health 发现已登录或超时后调用；任何异常只记日志不抛，不能拖垮健康检查。
    """
    tmp = None
    try:
        try:
            cookies = len(bridge.ctx.cookies()) if bridge is not None else -1
        except Exception:
            cookies = -1
        result = {
            "ok": bool(ok),
            "time": datetime.fromtimestamp(started_epoch).isoformat(),
            "reason": reason,
            "cookies": cookies,
        }
        tmp = os.path.join(
            BASE, "status.json.%s.%s.tmp" % (os.getpid(), time.time_ns())
        )
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(BASE, "status.json"))
        tmp = None
        log("[login] 登录记录:", json.dumps(result, ensure_ascii=False))
    except Exception as e:
        log("写登录记录失败:", type(e).__name__, e)
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def clean_profile_locks():
    """清理上次异常退出留下的 Chromium 锁文件。"""
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "lockfile"):
        p = os.path.join(BASE, "profile", name)
        try:
            if os.path.islink(p) or os.path.isfile(p):
                os.remove(p)
                log("清理锁文件:", name)
        except OSError:
            pass


class State:
    bridge = None
    login_started_at = None
    login_wait = 600


class Handler(BaseHTTPRequestHandler):
    server_version = "DouyinBridge/1.1"

    def log_message(self, fmt, *args):
        line = fmt % args
        # 健康检查和私信轮询太吵，不写日志
        if "/health" in line or "/dm/read" in line or "/dm/list" in line:
            return
        try:
            who = "%s:%s" % (self.client_address[0], self.client_address[1])
        except Exception:
            who = "?"
        try:
            ua = (self.headers.get("User-Agent") or "-")[:48]
        except Exception:
            ua = "-"
        try:
            xc = (self.headers.get("X-Client") or "-")[:24]
        except Exception:
            xc = "-"
        log("[http]", "[%s] [%s] [x=%s] %s" % (who, ua, xc, line))

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _query(self):
        return parse_qs(urlparse(self.path).query)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_GET(self):
        q = self._query()
        path = urlparse(self.path).path
        try:
            # 浏览器被关掉时自动重开，否则会一直返回空事件
            if State.bridge is not None and not path.startswith("/health"):
                State.bridge.ensure_alive()
            if path == "/health":
                b = State.bridge
                logged = b.logged_in() if b else False
                # 本地补丁(login_own_window_20261229)：扫码用的是桥自己的窗口，
                # 这里只顺带记账，不在 /health 里等待、也不新开线程碰 Playwright。
                started = State.login_started_at
                if started is not None:
                    if logged:
                        _write_login_status(True, "scanned", started, b)
                        State.login_started_at = None
                    elif time.time() - started > State.login_wait:
                        _write_login_status(False, "timeout", started, b)
                        State.login_started_at = None
                return self._json({
                    "ok": True,
                    "logged_in": logged,
                    "api_version": BRIDGE_API_VERSION,
                    "service": BRIDGE_SERVICE_ID,
                })

            if path == "/reload":
                return self._json({"ok": True, "url": State.bridge.reload_home()})

            if path == "/back_feed":
                return self._json(State.bridge.back_to_feed())

            if path == "/feed":
                n = int(q.get("n", ["5"])[0])
                items = State.bridge.feed(n)
                return self._json({"items": items})

            if path == "/video_file":
                mid = q.get("modal_id", [""])[0]
                out = q.get("out", [""])[0]
                return self._json(State.bridge.video_file_by_id(mid, out))

            if path == "/resolve_link":
                u = q.get("url", [""])[0]
                return self._json(State.bridge.resolve_link(u))

            if path == "/post_detail":
                mid = q.get("modal_id", [""])[0]
                return self._json(State.bridge.post_detail(mid))

            if path == "/page_dump":
                sel = q.get("sel", [""])[0]
                return self._json(State.bridge.page_dump(sel))

            if path == "/dom_probe":
                sel = q.get("sel", ['[class*="comment-input"]'])[0]
                return self._json(State.bridge.dom_probe(sel))

            if path == "/ui_probe":
                action = q.get("action", ["snapshot"])[0]
                return self._json(State.bridge.ui_probe(action))

            if path == "/notice_probe":
                return self._json(State.bridge.notice_probe())

            if path == "/notice_open_test":
                return self._json(State.bridge.notice_open_test())

            if path == "/self_uid_probe":
                return self._json(State.bridge.self_uid_probe())

            if path == "/at_probe":
                mid = q.get("modal_id", ["7698682598307220187"])[0]
                return self._json(State.bridge.at_probe(mid, q.get("q", ["克"])[0]))

            if path == "/notice_list":
                return self._json(State.bridge.notice_list())

            if path == "/floor":
                return self._json(State.bridge.read_floor())

            if path == "/busy":
                _lease = getattr(State.bridge, "_task_lease", None) or {}
                return self._json({"busy": bool(State.bridge._is_busy()), "owner": _lease.get("owner", "")})

            if path == "/close_detail":
                return self._json(State.bridge.close_detail())

            if path == "/video_id":
                title = q.get("title", [""])[0]
                return self._json({"modal_id": State.bridge.video_id_for_title(title)})

            if path == "/comments_by_id":
                mid = q.get("modal_id", [""])[0]
                n = int(q.get("n", ["6"])[0] or 6)
                return self._json({"items": State.bridge.comments_for(mid, n)})

            # 刷视频/转发期间，只读私信接口一律不碰页面：
            # 它们会打开私信面板、甚至 goto_home，把正在进行的转发打断。
            if path.startswith("/dm/") and State.bridge is not None \
                    and getattr(State.bridge, "_is_busy", None) and State.bridge._is_busy() \
                    and not State.bridge._dm_allowed_while_lease():
                # 本地补丁(tasklease_20270101)：仅 recv 自己持牌时放行 /dm/ 读接口。
                return self._json({"ok": True, "busy": True, "items": []})

            if path == "/dm/classes":
                name = q.get("name", [""])[0]
                return self._json(State.bridge.dm_classes(name))

            if path == "/dm/last_card":
                name = q.get("name", [""])[0]
                return self._json(State.bridge.dm_last_card(name))

            if path == "/dm/inspect":
                name = q.get("name", [""])[0]
                return self._json({"items": State.bridge.dm_inspect(name, 12)})

            if path == "/dm/quote_title":
                name = q.get("name", [""])[0]
                qimg = q.get("qimg", [""])[0]
                return self._json(State.bridge.dm_quote_title(name, qimg))

            if path == "/dm/comment_id":
                name = q.get("name", [""])[0]
                title = q.get("title", [""])[0]
                return self._json(State.bridge.dm_comment_video_id(name, title) or {})
            if path == "/dm/debug":
                name = q.get("name", [""])[0]
                return self._json(State.bridge.dm_watch_state(name))

            if path == "/dm/events":
                name = q.get("name", [""])[0]
                items = State.bridge.dm_events(name)
                if items:
                    try:
                        _port = self.client_address[1]
                    except Exception:
                        _port = 0
                    _brief = " | ".join(
                        ("[我]" if (it or {}).get("isMine") else "[他]")
                        + str((it or {}).get("text", ""))[:38]
                        for it in items[:5]
                    )
                    log("[dm/events]", "port=%s 返回 %d 条：%s" % (_port, len(items), _brief))
                return self._json({"items": items})

            if path == "/dm/card_id":
                author = q.get("author", [""])[0]
                name = q.get("name", [""])[0]
                return self._json({"modal_id": State.bridge.dm_card_video_id(name, author)})

            if path == "/dm/latest":
                name = q.get("name", [""])[0]
                return self._json(State.bridge.dm_latest(name))

            if path == "/dm/list":
                return self._json({"items": State.bridge.dm_list()})

            if path == "/dm/read":
                name = q.get("name", [""])[0]
                limit = int(q.get("limit", ["20"])[0])
                fresh = q.get("fresh", ["1"])[0] != "0"
                if name and fresh:
                    return self._json({"items": State.bridge.dm_fresh_read(name, limit)})
                if name:
                    State.bridge.dm_open(name)
                return self._json({"items": State.bridge.dm_read(limit)})

            self._json({"error": "not found"}, 404)
        except Exception as e:
            log("GET 失败:", type(e).__name__, e)
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            payload = self._body()
            if path == "/login/start":
                # 本地补丁(login_own_window_20261229)：让桥在自己的窗口里打开
                # 登录页，由桥自己轮询/读取 cookie；不再另开 login.py 抢锁。
                b = State.bridge
                if b is None:
                    return self._json(
                        {"ok": False, "reason": "bridge_not_ready", "error": "桥还没起来"}
                    )
                if getattr(b, "_is_busy", None) and b._is_busy():
                    return self._json(
                        {"ok": False, "reason": "busy", "error": "桥正忙"}
                    )
                if not b.ensure_alive():
                    return self._json(
                        {
                            "ok": False,
                            "reason": "browser_dead",
                            "error": "桥的浏览器没能重新打开，无法显示扫码窗口",
                        }
                    )
                wait = int(payload.get("wait") or 600)
                res = b.begin_login(wait=wait)
                if res.get("ok") and not res.get("already"):
                    State.login_started_at = time.time()
                    State.login_wait = max(30, wait)
                return self._json(res)
            if path == "/reload":
                return self._json({"ok": True, "url": State.bridge.reload_home()})
            if path == "/dm/send":
                name = payload.get("name") or ""
                text = payload.get("text") or ""
                if not text:
                    return self._json({"error": "text required"}, 400)
                if name:
                    if not State.bridge.dm_open(name):
                        return self._json({"error": f"找不到会话：{name}"}, 400)
                ok = State.bridge.dm_send(text)
                return self._json({"ok": bool(ok)})

            if path == "/dm/send_image":
                name = payload.get("name") or ""
                source = payload.get("source") or ""
                if not source:
                    return self._json({"error": "source required"}, 400)
                ok = State.bridge.send_image(name, source)
                return self._json({"ok": bool(ok)})

            if path == "/like":
                title = payload.get("title") or ""
                index = int(payload.get("index") or 0)
                return self._json(State.bridge.like(title=title, index=index))

            if path == "/video_id":
                title = payload.get("title") or ""
                return self._json({"modal_id": State.bridge.video_id_for_title(title)})

            if path == "/comments":
                mid = str(payload.get("modal_id") or "")
                title = payload.get("title") or ""
                if not mid and title:
                    cards = getattr(State.bridge, "_cards", {}) or {}
                    card = cards.get(title)
                    if not card:
                        # 她常把展示用的「（xx赞）」一起复制过来，剥掉再按前缀找
                        import re

                        clean = re.sub(r"（[^）]*赞）\s*$", "", title).strip()
                        card = cards.get(clean)
                        if not card and clean:
                            card = next(
                                (v for k, v in cards.items() if k.startswith(clean[:15])), None
                            )
                    mid = (card or {}).get("modal_id", "")
                if not mid:
                    return self._json({"error": "缺少 modal_id，且没法从标题解析"}, 400)
                n = int(payload.get("n") or 8)
                return self._json({"items": State.bridge.comments(mid, n)})

            if path == "/share_comment":
                mid = str(payload.get("modal_id") or "")
                title = payload.get("title") or ""
                if not mid and title:
                    cards = getattr(State.bridge, "_cards", {}) or {}
                    card = cards.get(title)
                    if not card:
                        import re

                        clean = re.sub(r"（[^）]*赞）\s*$", "", title).strip()
                        card = cards.get(clean) or next(
                            (v for k, v in cards.items() if k.startswith(clean[:15])), None
                        )
                    mid = (card or {}).get("modal_id", "")
                if not mid:
                    return self._json({"error": "找不到这条视频"}, 400)
                target = payload.get("target") or ""
                if not target:
                    return self._json({"error": "target required"}, 400)
                return self._json(State.bridge.share_comment(
                    mid, target, payload.get("author") or "", payload.get("text") or ""
                ))

            if path == "/comment_video":
                return self._json(State.bridge.post_comment(
                    payload.get("modal_id") or "", payload.get("text") or ""
                ))

            if path == "/comment_reply":
                # 本地补丁(mentionreply_20270102)：楼中楼回复可带真实@昵称，由 post_reply 在同一回复输入框内完成。
                return self._json(State.bridge.post_reply(
                    payload.get("modal_id") or "", payload.get("text") or "",
                    mention_name=payload.get("mention_name") or "",
                ))

            # 本地补丁(replydiag_20261231)：楼中楼“回复”干跑诊断——只点“回复”读输入框，不打字、不发布。
            if path == "/reply_diag_probe":
                return self._json(State.bridge.reply_diag_probe(
                    nid_str=payload.get("nid_str") or "",
                    modal_id=payload.get("modal_id") or "",
                ))

            if path == "/reply_probe":
                return self._json(State.bridge.reply_button_probe(
                    modal_id=payload.get("modal_id") or "",
                    nid_str=payload.get("nid_str") or "",
                    draft=payload.get("draft") or "探针草稿",
                    tag=payload.get("tag") or "probe",
                ))

            if path == "/notice_open":
                return self._json(State.bridge.notice_open(payload.get("nid_str") or ""))

            if path == "/comment_task/begin":
                return self._json(State.bridge.begin_comment_task())

            if path == "/comment_task/end":
                return self._json(State.bridge.end_comment_task())

            # 本地补丁(tasklease_20270101)：整轮占用牌接口。
            if path == "/task/acquire":
                return self._json(State.bridge.task_lease_acquire(
                    payload.get("owner") or "", payload.get("token") or ""
                ))

            if path == "/task/release":
                return self._json(State.bridge.task_lease_release(payload.get("token") or ""))

            if path == "/share":
                target = payload.get("target") or ""
                title = payload.get("title") or ""
                mid = str(payload.get("modal_id") or "")
                if not target:
                    return self._json({"error": "target required"}, 400)
                return self._json(
                    State.bridge.share(
                        target=target,
                        title=title,
                        modal_id=mid,
                        like=bool(payload.get("like", True)),
                    )
                )

            self._json({"error": "not found"}, 404)
        except Exception as e:
            log("POST 失败:", type(e).__name__, e)
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)


def already_running(port: int) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


class _BridgeServer(HTTPServer):
    """不允许端口复用：Windows 上 allow_reuse_address=1 会让第二份也能绑上。"""

    allow_reuse_address = False


def main():
    port = int(os.environ.get("BRIDGE_PORT", "9003"))
    headless = os.environ.get("BRIDGE_HEADLESS", "") in ("1", "true", "True")

    # 先把端口占住：占不到说明已经有一份在跑，直接退出。
    # 顺序很重要——以前是"先开浏览器再绑端口"，绑失败时浏览器已经开出去了，
    # 变成孤儿进程去抢同一份 profile。
    try:
        srv = _BridgeServer(("127.0.0.1", port), Handler)
    except OSError as e:
        log("端口 %d 已被占用，退出（不启动浏览器）：%s" % (port, e))
        return 3
    log("端口 %d 已占住，准备启动浏览器…（工作目录 %s）" % (port, BASE))

    clean_profile_locks()

    from bridge import DouyinBridge

    log("启动浏览器…")
    try:
        b = DouyinBridge(headless=headless).start()
    except Exception as e:
        log("浏览器启动失败，释放端口退出：%s" % e)
        try:
            srv.server_close()
        except Exception:
            pass
        return 4
    State.bridge = b
    log("登录态:", b.logged_in())
    b.goto_home()
    log("首页就绪")

    log(f"服务已启动 http://127.0.0.1:{port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("收到中断")
    finally:
        try:
            b.stop()
        except Exception:
            pass
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
